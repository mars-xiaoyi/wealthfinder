import asyncio
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI

from app import main
from app.config import (
    AppConfig,
    CleanConfig,
    CrawlConfig,
    CrawlSourceConfig,
    DatabaseConfig,
)

CONFIG = AppConfig(
    db=DatabaseConfig(
        url="postgresql://localhost/sadi",
        pool_size=10,
        max_retry=3,
        retry_base_wait_ms=100,
    ),
    redis_url="redis://localhost/0",
    stream_max_len=10000,
    crawl=CrawlConfig(
        max_retry=3,
        retry_base_wait_ms=100,
        request_timeout_s=15,
        browser_navigation_timeout_ms=30000,
        crawl_sources={
            "HKEX": CrawlSourceConfig(
                max_concurrent=2,
                request_interval_min_ms=500,
                request_interval_max_ms=1500,
            )
        },
    ),
    clean=CleanConfig(
        worker_concurrency=4, body_min_length=50, stream_claim_timeout_ms=60000
    ),
)


@pytest.fixture
def infra(monkeypatch):
    """Patch every client and service main.py builds; a shared parent mock records
    call order."""
    calls = MagicMock()
    db, stream_client, http_client = AsyncMock(), AsyncMock(), MagicMock()
    http_client.aclose = AsyncMock()
    stream_handler = MagicMock()
    stream_handler.ensure_consumer_group = AsyncMock()

    async def _clean_until_cancelled() -> None:
        calls.cleaning_started()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            calls.cleaning_cancelled()
            raise

    calls.attach_mock(MagicMock(return_value=CONFIG), "load_config")
    calls.attach_mock(AsyncMock(return_value=db), "create_db_client")
    calls.attach_mock(AsyncMock(return_value=stream_client), "create_stream_client")
    calls.attach_mock(MagicMock(return_value=http_client), "AsyncClient")
    calls.attach_mock(MagicMock(), "PageCrawler")
    calls.attach_mock(MagicMock(), "CrawlService")
    calls.attach_mock(MagicMock(return_value=stream_handler), "StreamHandler")
    calls.attach_mock(stream_handler.ensure_consumer_group, "ensure_consumer_group")
    calls.attach_mock(
        MagicMock(return_value=MagicMock(start=_clean_until_cancelled)),
        "CleaningService",
    )
    calls.attach_mock(http_client.aclose, "http_client_aclose")
    calls.attach_mock(stream_client.close, "stream_client_close")
    calls.attach_mock(db.close, "db_close")
    monkeypatch.setattr(main, "load_config", calls.load_config)
    monkeypatch.setattr(main, "create_db_client", calls.create_db_client)
    monkeypatch.setattr(main, "create_stream_client", calls.create_stream_client)
    monkeypatch.setattr(main.httpx, "AsyncClient", calls.AsyncClient)
    monkeypatch.setattr(main, "PageCrawler", calls.PageCrawler)
    monkeypatch.setattr(main, "CrawlService", calls.CrawlService)
    monkeypatch.setattr(main, "StreamHandler", calls.StreamHandler)
    monkeypatch.setattr(main, "CleaningService", calls.CleaningService)
    return calls


async def lifespan_success(infra):
    """Startup builds the clients and services in order, stores them on app.state and
    starts cleaning; shutdown stops cleaning, then closes every client."""
    app = FastAPI()
    db = infra.create_db_client.return_value
    stream_client = infra.create_stream_client.return_value
    http_client = infra.AsyncClient.return_value
    page_crawler = infra.PageCrawler.return_value
    stream_handler = infra.StreamHandler.return_value
    startup_calls = [
        mock.call.load_config(),
        mock.call.create_db_client(CONFIG.db),
        mock.call.create_stream_client("redis://localhost/0", 10000),
        mock.call.AsyncClient(
            follow_redirects=True,
            timeout=15,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
            },
        ),
        mock.call.PageCrawler(http_client, CONFIG.crawl),
        mock.call.CrawlService(db, stream_client, page_crawler, CONFIG.crawl),
        mock.call.StreamHandler(stream_client),
        mock.call.ensure_consumer_group(),
        mock.call.CleaningService(db, stream_handler, CONFIG.clean),
        mock.call.cleaning_started(),
    ]
    shutdown_calls = [
        mock.call.cleaning_cancelled(),
        mock.call.http_client_aclose(),
        mock.call.stream_client_close(),
        mock.call.db_close(),
    ]

    lifespan = main.lifespan(app)
    await lifespan.__aenter__()
    await asyncio.sleep(0)  # let the cleaning Task start
    assert infra.mock_calls == startup_calls
    infra.ensure_consumer_group.assert_awaited_once_with()
    assert app.state.db is db
    assert app.state.stream_client is stream_client
    assert app.state.crawl_service is infra.CrawlService.return_value
    assert app.state.config is CONFIG

    # Shutdown must finish by itself, not because something else cancels it.
    shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
    await asyncio.wait({shutdown}, timeout=1)
    assert shutdown.done()
    assert shutdown.result() is False
    assert infra.mock_calls == startup_calls + shutdown_calls
    infra.http_client_aclose.assert_awaited_once_with()
    infra.stream_client_close.assert_awaited_once_with()
    infra.db_close.assert_awaited_once_with()
