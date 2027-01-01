import asyncio
import gc
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import main
from app.api.routes import crawl
from app.api.schemas import CrawlRequest, CrawlStatus, ErrorResponse
from app.crawl.crawl_service import CrawlService
from app.crawl.crawlers.base_crawler import CrawlWindow
from app.crawl.source_name import CrawlSourceName


@pytest.fixture
def crawl_service():
    return AsyncMock(spec=CrawlService)


@pytest.fixture
async def unhandled_task_errors():
    """Errors asyncio reports to the event loop's exception handler, such as a background
    Task's exception that was never retrieved."""
    reports: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: reports.append(context)
    )
    return reports


def _make_request() -> CrawlRequest:
    return CrawlRequest.model_validate(
        {
            "execution_id": "exec-1",
            "source_name": "HKEX",
            "from": "2026-04-14T22:00:00+08:00",
            "to": "2026-04-15T09:00:00+08:00",
        }
    )


async def _hang_forever(*_args: object) -> None:
    await asyncio.Event().wait()


def _get_crawl_task() -> asyncio.Task:
    """The background crawl Task post_crawl scheduled."""
    (task,) = asyncio.all_tasks() - {asyncio.current_task()}
    return task


async def post_crawl_success(crawl_service, unhandled_task_errors):
    """The response comes back while the crawl is still running in the background."""
    release = asyncio.Event()

    async def _crawl(*_args: object) -> None:
        await release.wait()

    crawl_service.execute.side_effect = _crawl

    async with asyncio.timeout(1):
        response = await crawl.post_crawl(_make_request(), crawl_service)

    task = _get_crawl_task()
    await asyncio.sleep(0)
    assert not task.done()
    assert response.execution_id == "exec-1"
    assert response.status is CrawlStatus.ACCEPTED
    crawl_service.execute.assert_awaited_once_with(
        "exec-1",
        CrawlSourceName.HKEX,
        CrawlWindow(
            start=datetime(2026, 4, 14, 14, 0, tzinfo=UTC),
            end=datetime(2026, 4, 15, 1, 0, tzinfo=UTC),
        ),
    )
    release.set()
    await asyncio.wait({task})
    assert task.result() is None
    assert unhandled_task_errors == []


async def post_crawl_crawl_failed(crawl_service, unhandled_task_errors):
    """An error escaping the background crawl is not left unretrieved."""
    crawl_service.execute.side_effect = RuntimeError()

    await crawl.post_crawl(_make_request(), crawl_service)
    await asyncio.wait({_get_crawl_task()})
    gc.collect()

    assert unhandled_task_errors == []


async def post_crawl_crawl_cancelled(crawl_service, unhandled_task_errors):
    """Cancelling the background crawl reports no error."""
    crawl_service.execute.side_effect = _hang_forever

    async with asyncio.timeout(1):
        await crawl.post_crawl(_make_request(), crawl_service)
    task = _get_crawl_task()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.wait({task})
    await asyncio.sleep(0)

    assert task.cancelled()
    assert unhandled_task_errors == []


async def post_crawl_invalid_request(crawl_service):
    """An invalid request reaches the caller as an ErrorResponse with its HTTP status. Sent
    through the app, since the mapping happens in its registered error handler."""
    app = main.create_app()
    app.state.crawl_service = crawl_service

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/v1/crawl", json={"source_name": "HKEX"})

    assert response.status_code == 400
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-4001"
    assert isinstance(body.detail, dict)
    assert [error["field"] for error in body.detail["errors"]] == ["execution_id"]
    crawl_service.execute.assert_not_called()
