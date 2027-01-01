import asyncio
from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import CrawlConfig, CrawlSourceConfig
from app.crawl.crawlers import aastocks_crawler
from app.crawl.crawlers.base_crawler import (
    CrawlFailItem,
    CrawlResult,
    CrawlSuccessItem,
)
from app.crawl.exceptions import (
    CrawlBlockedException,
    CrawlFatalException,
    CrawlRateLimitedException,
)

LIST_URL = "https://www.aastocks.com/tc/stocks/news/aafn/latest-news"
FIRST_URL = "https://www.aastocks.com/tc/stocks/news/aafn-con/NOW.1501/latest-news"
SECOND_URL = "https://www.aastocks.com/tc/stocks/news/aafn-con/NOW.1502/latest-news"
ERROR_LOG_SQL = "SELECT EXISTS(SELECT 1 FROM crawl_error_log WHERE url = $1) AS exists"
LIST_HTML = (
    "<a href='/tc/stocks/news/aafn-con/NOW.1501/latest-news'>騰訊公布業績</a>"
    "<a href='/tc/stocks/news/aafn/latest-news'>最新消息</a>"
    "<a href='https://www.aastocks.com/tc/stocks/news/aafn-con/NOW.1502/latest-news'>"
    "港交所公告</a>"
    "<a href='/tc/stocks/news/aafn-con/NOW.1501/latest-news'>騰訊公布業績</a>"
)
ARTICLE_HTML = (
    "<html><head><title> 騰訊公布業績 </title></head><body>"
    "<div class='sidebar'>相關新聞 2020/01/01 00:00</div>"
    "<div class='float_l newstime5 newshead-Source'>AASTOCKS 2021/02/02 00:00</div>"
    "<div class='float_l newstime5'>即時新聞</div>"
    "<div class='float_l newstime5'><script>"
    "document.write(ConvertToLocalTime({dt:'2026/04/06 01:27'}));</script></div>"
    "<div class='newscontent5 fLevel3'>  騰訊全年盈利增長。 </div>"
    "</body></html>"
)
PLAIN_ARTICLE_HTML = (
    "<html><body><div class='newscon'>港交所今日公布季度業績。</div></body></html>"
)


@pytest.fixture
def db():
    client = MagicMock()
    client.fetch_one = AsyncMock(return_value={"exists": False})
    return client


@pytest.fixture
def page_crawler():
    crawler = MagicMock()
    crawler.config = CrawlConfig(
        max_retry=4,
        retry_base_wait_ms=500,
        request_timeout_s=10,
        browser_navigation_timeout_ms=15000,
        crawl_sources={},
    )
    crawler.fetch = AsyncMock()
    return crawler


@pytest.fixture
def jitter(monkeypatch):
    """random.uniform always picks 0.75 s; asyncio.sleep records how long it was
    asked to wait and only yields to the event loop."""
    uniform = MagicMock(return_value=0.75)
    monkeypatch.setattr(aastocks_crawler.random, "uniform", uniform)
    real_sleep = asyncio.sleep
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return uniform, sleeps


def _make_crawler(
    page_crawler, db, max_concurrent=3
) -> aastocks_crawler.AAStocksCrawler:
    return aastocks_crawler.AAStocksCrawler(
        CrawlSourceConfig(max_concurrent, 500, 1000), page_crawler, db
    )


def _serve(page_crawler, pages) -> None:
    """page_crawler.fetch answers each URL in pages with a response carrying its
    HTML, or raises it when it is an error."""

    async def fetch(url):
        page = pages[url]
        if isinstance(page, BaseException):
            raise page
        response = MagicMock()
        response.text = page
        return response

    page_crawler.fetch.side_effect = fetch


async def aastocks_crawler_run_success(page_crawler, db, jitter):
    """Each distinct article link on the list page is fetched after a jittered
    pause; the title, the trimmed body and the HKT timestamp (as UTC) are kept."""
    uniform, sleeps = jitter
    _serve(
        page_crawler,
        {LIST_URL: LIST_HTML, FIRST_URL: ARTICLE_HTML, SECOND_URL: PLAIN_ARTICLE_HTML},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="騰訊公布業績",
                body="騰訊全年盈利增長。",
                source_url=FIRST_URL,
                published_at=datetime(2026, 4, 5, 17, 27, tzinfo=UTC),
            ),
            CrawlSuccessItem(
                title="",
                body="港交所今日公布季度業績。",
                source_url=SECOND_URL,
                published_at=None,
            ),
        ]
    )
    assert result.successes[0].published_at.tzinfo is UTC
    assert page_crawler.fetch.await_args_list == [
        mock.call(LIST_URL),
        mock.call(FIRST_URL),
        mock.call(SECOND_URL),
    ]
    assert db.fetch_one.await_args_list == [
        mock.call(ERROR_LOG_SQL, FIRST_URL),
        mock.call(ERROR_LOG_SQL, SECOND_URL),
    ]
    assert uniform.call_args_list == [mock.call(0.5, 1.0)] * 2
    assert sleeps == [0.75, 0.75]


async def aastocks_crawler_run_no_articles(page_crawler, db, jitter):
    _serve(page_crawler, {LIST_URL: "<a href='/tc/stocks/news/aafn/latest-news'>x</a>"})

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult()
    page_crawler.fetch.assert_awaited_once_with(LIST_URL)
    db.fetch_one.assert_not_awaited()


@pytest.mark.parametrize(
    "first_page, first_logged, fetched",
    [
        pytest.param(ARTICLE_HTML, True, [LIST_URL, SECOND_URL], id="in_error_log"),
        pytest.param(
            CrawlRateLimitedException("HTTP 429"),
            False,
            [LIST_URL, FIRST_URL, SECOND_URL],
            id="rate_limited",
        ),
        pytest.param(
            "<html><body><p>沒有內容</p></body></html>",
            False,
            [LIST_URL, FIRST_URL, SECOND_URL],
            id="no_body",
        ),
    ],
)
async def aastocks_crawler_run_article_skipped(
    page_crawler, db, jitter, first_page, first_logged, fetched
):
    """An article already in crawl_error_log, rate limited, or without a body is
    left out without being recorded as a failure; the other article is kept."""
    db.fetch_one.side_effect = [{"exists": first_logged}, {"exists": False}]
    _serve(
        page_crawler,
        {LIST_URL: LIST_HTML, FIRST_URL: first_page, SECOND_URL: PLAIN_ARTICLE_HTML},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="",
                body="港交所今日公布季度業績。",
                source_url=SECOND_URL,
                published_at=None,
            )
        ]
    )
    assert page_crawler.fetch.await_args_list == [mock.call(url) for url in fetched]


async def aastocks_crawler_run_article_blocked(page_crawler, db, jitter):
    """An article that cannot be fetched is recorded as a URL_GET_FAILED failure
    after the page crawler's full retry count."""
    _serve(
        page_crawler,
        {
            LIST_URL: LIST_HTML,
            FIRST_URL: CrawlBlockedException("HTTP 404"),
            SECOND_URL: PLAIN_ARTICLE_HTML,
        },
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="",
                body="港交所今日公布季度業績。",
                source_url=SECOND_URL,
                published_at=None,
            )
        ],
        failures=[
            CrawlFailItem(
                source_url=FIRST_URL,
                error_type="CRAWL",
                error_code="SADI-6101",
                attempt_count=4,
            )
        ],
    )


async def aastocks_crawler_run_parse_failed(monkeypatch, page_crawler, db, jitter):
    """An article whose body extraction raises is recorded as a PARSE_ERROR
    failure after one attempt."""
    monkeypatch.setattr(
        aastocks_crawler,
        "extract_body_css",
        MagicMock(
            side_effect=[ValueError("malformed markup"), "港交所今日公布季度業績。"]
        ),
    )
    _serve(
        page_crawler,
        {LIST_URL: LIST_HTML, FIRST_URL: ARTICLE_HTML, SECOND_URL: PLAIN_ARTICLE_HTML},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="",
                body="港交所今日公布季度業績。",
                source_url=SECOND_URL,
                published_at=None,
            )
        ],
        failures=[
            CrawlFailItem(
                source_url=FIRST_URL,
                error_type="PARSE",
                error_code="SADI-6201",
                attempt_count=1,
            )
        ],
    )


async def aastocks_crawler_run_concurrency_limited(page_crawler, db, jitter):
    """No more than max_concurrent articles are fetched at once."""
    release = asyncio.Event()
    in_flight = 0
    peak = 0
    urls = [
        f"https://www.aastocks.com/tc/stocks/news/aafn-con/NOW.{n}/latest-news"
        for n in range(1501, 1504)
    ]

    async def fetch(url):
        nonlocal in_flight, peak
        response = MagicMock()
        if url == LIST_URL:
            response.text = "".join(f"<a href='{u}'>新聞</a>" for u in urls)
            return response
        in_flight += 1
        peak = max(peak, in_flight)
        await release.wait()
        in_flight -= 1
        response.text = PLAIN_ARTICLE_HTML
        return response

    page_crawler.fetch.side_effect = fetch
    task = asyncio.create_task(_make_crawler(page_crawler, db, max_concurrent=2).run())
    for _ in range(20):
        await asyncio.sleep(0)

    assert in_flight == 2
    release.set()
    result = await asyncio.wait_for(task, 1)

    assert peak == 2
    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="",
                body="港交所今日公布季度業績。",
                source_url=url,
                published_at=None,
            )
            for url in urls
        ]
    )


async def aastocks_crawler_run_list_blocked(page_crawler, db, jitter):
    """A blocked list page ends the crawl as fatal."""
    error = CrawlBlockedException("HTTP 403")
    _serve(page_crawler, {LIST_URL: error})

    with pytest.raises(CrawlFatalException) as excinfo:
        await _make_crawler(page_crawler, db).run()

    assert excinfo.value.__cause__ is error
    db.fetch_one.assert_not_awaited()


async def aastocks_crawler_run_list_rate_limited(page_crawler, db, jitter):
    """A rate-limited list page is raised as it is."""
    error = CrawlRateLimitedException("HTTP 429")
    _serve(page_crawler, {LIST_URL: error})

    with pytest.raises(CrawlRateLimitedException) as excinfo:
        await _make_crawler(page_crawler, db).run()

    assert excinfo.value is error
    db.fetch_one.assert_not_awaited()
