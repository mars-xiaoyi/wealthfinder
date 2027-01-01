from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config import CrawlConfig
from app.crawl.exceptions import CrawlBlockedException, CrawlRateLimitedException
from app.crawl.fetchers import page_crawler

URL = "https://news.example.com/a/1"


def _make_crawler() -> tuple[page_crawler.PageCrawler, MagicMock]:
    client = MagicMock()
    client.get = AsyncMock()
    config = CrawlConfig(
        max_retry=4,
        retry_base_wait_ms=50,
        request_timeout_s=20,
        browser_navigation_timeout_ms=15000,
        crawl_sources={},
    )
    return page_crawler.PageCrawler(client, config), client


def _make_response(status_code: int) -> httpx.Response:
    return httpx.Response(status_code, request=httpx.Request("GET", URL))


async def page_crawler_fetch_success():
    crawler, client = _make_crawler()
    response = _make_response(200)
    client.get.return_value = response

    result = await crawler.fetch(URL)

    assert result is response
    client.get.assert_awaited_once_with(URL, timeout=20)


async def page_crawler_fetch_retried():
    """A network error, a server error or a redirect loop is retried with
    exponential backoff."""
    crawler, client = _make_crawler()
    response = _make_response(200)
    client.get.side_effect = [
        httpx.ConnectError("connection refused"),
        _make_response(503),
        httpx.TooManyRedirects("exceeded maximum allowed redirects"),
        response,
    ]

    with mock.patch("asyncio.sleep", AsyncMock()) as sleep:
        result = await crawler.fetch(URL)

    assert result is response
    assert client.get.await_args_list == [mock.call(URL, timeout=20)] * 4
    assert sleep.await_args_list == [mock.call(0.05), mock.call(0.1), mock.call(0.2)]


@pytest.mark.parametrize(
    "outcome, expected_cls, expected_attempts, expected_sleeps",
    [
        pytest.param(
            _make_response(429), CrawlRateLimitedException, 1, [], id="rate_limited"
        ),
        pytest.param(_make_response(400), CrawlBlockedException, 1, [], id="http_400"),
        pytest.param(_make_response(403), CrawlBlockedException, 1, [], id="http_403"),
        pytest.param(_make_response(499), CrawlBlockedException, 1, [], id="http_499"),
        pytest.param(
            _make_response(304),
            CrawlBlockedException,
            4,
            [0.05, 0.1, 0.2],
            id="redirect_retries_exhausted",
        ),
        pytest.param(
            _make_response(500),
            CrawlBlockedException,
            4,
            [0.05, 0.1, 0.2],
            id="server_error_retries_exhausted",
        ),
        pytest.param(
            httpx.ConnectError("connection refused"),
            CrawlBlockedException,
            4,
            [0.05, 0.1, 0.2],
            id="network_error_retries_exhausted",
        ),
    ],
)
async def page_crawler_fetch_failure(
    outcome, expected_cls, expected_attempts, expected_sleeps
):
    crawler, client = _make_crawler()
    client.get.side_effect = [outcome] * 4

    with (
        mock.patch("asyncio.sleep", AsyncMock()) as sleep,
        pytest.raises(expected_cls) as excinfo,
    ):
        await crawler.fetch(URL)

    assert type(excinfo.value) is expected_cls
    assert (
        client.get.await_args_list == [mock.call(URL, timeout=20)] * expected_attempts
    )
    assert sleep.await_args_list == [mock.call(s) for s in expected_sleeps]
