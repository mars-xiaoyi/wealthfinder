import asyncio
from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import CrawlConfig, CrawlSourceConfig
from app.crawl.crawlers import yahoo_hk_crawler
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
from app.crawl.fetchers.feed_fetcher import FeedEntry, FeedFetchException

RSS_URL = "https://hk.finance.yahoo.com/rss/"
FIRST_URL = "https://hk.finance.yahoo.com/news/tencent-results-013000123.html"
SECOND_URL = "https://hk.finance.yahoo.com/news/hkex-notice-020000456.html"
AD_URL = "https://hk.promotions.yahoo.com/special-deal"
ERROR_LOG_SQL = "SELECT EXISTS(SELECT 1 FROM crawl_error_log WHERE url = $1) AS exists"
PREVIOUS_CRAWL_SQL = (
    "SELECT MAX(created_at) AS max_created_at FROM raw_news WHERE source_name = $1"
)
FIRST_PUBLISHED = datetime(2026, 4, 6, 1, 30, tzinfo=UTC)
SECOND_PUBLISHED = datetime(2026, 4, 6, 2, 0, tzinfo=UTC)
FIRST_PAGE = "<article>騰訊全年盈利增長。</article>"
SECOND_PAGE = "<article>港交所今日公布季度業績。</article>"


@pytest.fixture
def db():
    """A db with no crawl_error_log entries and no earlier YAHOO_HK raw_news."""
    client = MagicMock()
    client.fetch_one = AsyncMock()
    _fill_db(client)
    return client


def _fill_db(db, previous_crawl=None, logged_urls=()) -> None:
    """db.fetch_one answers the previous-crawl query with previous_crawl and the
    crawl_error_log query with whether the URL is in logged_urls."""

    async def fetch_one(sql, value):
        if sql == PREVIOUS_CRAWL_SQL:
            return {"max_created_at": previous_crawl}
        return {"exists": value in logged_urls}

    db.fetch_one.side_effect = fetch_one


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
    monkeypatch.setattr(yahoo_hk_crawler.random, "uniform", uniform)
    real_sleep = asyncio.sleep
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return uniform, sleeps


@pytest.fixture
def extract_body(monkeypatch) -> MagicMock:
    """extract_body_auto returns the text inside the page's <article> element as
    the body, or None when it is empty."""
    extract = MagicMock(
        side_effect=lambda html: (
            html.removeprefix("<article>").removesuffix("</article>") or None
        )
    )
    monkeypatch.setattr(yahoo_hk_crawler, "extract_body_auto", extract)
    return extract


def _make_crawler(page_crawler, db, max_concurrent=3):
    return yahoo_hk_crawler.YahooHKCrawler(
        CrawlSourceConfig(max_concurrent, 500, 1000), page_crawler, db
    )


def _patch_fetch_rss(monkeypatch, entries=None, error=None) -> AsyncMock:
    fetch_rss = AsyncMock(return_value=entries, side_effect=error)
    monkeypatch.setattr(yahoo_hk_crawler, "fetch_rss", fetch_rss)
    return fetch_rss


def _make_entries() -> list[FeedEntry]:
    return [
        FeedEntry(title="騰訊公布業績", url=FIRST_URL, published_at=FIRST_PUBLISHED),
        FeedEntry(title="推廣優惠", url=AD_URL, published_at=None),
        FeedEntry(title="港交所公告", url=SECOND_URL, published_at=SECOND_PUBLISHED),
    ]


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


def _second_success() -> CrawlSuccessItem:
    return CrawlSuccessItem(
        title="港交所公告",
        body="港交所今日公布季度業績。",
        source_url=SECOND_URL,
        published_at=SECOND_PUBLISHED,
    )


@pytest.mark.parametrize(
    "previous_crawl",
    [
        pytest.param(None, id="no_previous_crawl"),
        pytest.param(datetime(2026, 4, 6, 0, 0, tzinfo=UTC), id="coverage_gap"),
        pytest.param(datetime(2026, 4, 6, 3, 0, tzinfo=UTC), id="no_coverage_gap"),
    ],
)
async def yahoo_hk_crawler_run_success(
    monkeypatch, page_crawler, db, jitter, extract_body, previous_crawl
):
    """Only hk.finance.yahoo.com/news/ entries are fetched, after a jittered
    pause, and kept with their RSS title and published time and the extracted
    body; the previous crawl time is looked up but never changes the
    result."""
    uniform, sleeps = jitter
    _fill_db(db, previous_crawl=previous_crawl)
    fetch_rss = _patch_fetch_rss(monkeypatch, entries=_make_entries())
    _serve(
        page_crawler,
        {FIRST_URL: FIRST_PAGE, SECOND_URL: SECOND_PAGE},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="騰訊公布業績",
                body="騰訊全年盈利增長。",
                source_url=FIRST_URL,
                published_at=FIRST_PUBLISHED,
            ),
            _second_success(),
        ]
    )
    fetch_rss.assert_awaited_once_with(RSS_URL)
    assert page_crawler.fetch.await_args_list == [
        mock.call(FIRST_URL),
        mock.call(SECOND_URL),
    ]
    assert extract_body.call_args_list == [
        mock.call(FIRST_PAGE),
        mock.call(SECOND_PAGE),
    ]
    assert db.fetch_one.await_args_list == [
        mock.call(PREVIOUS_CRAWL_SQL, "YAHOO_HK"),
        mock.call(ERROR_LOG_SQL, FIRST_URL),
        mock.call(ERROR_LOG_SQL, SECOND_URL),
    ]
    assert uniform.call_args_list == [mock.call(0.5, 1.0)] * 2
    assert sleeps == [0.75, 0.75]


async def yahoo_hk_crawler_run_no_news(monkeypatch, page_crawler, db, jitter):
    """A feed with no hk.finance.yahoo.com/news/ entries crawls nothing."""
    _patch_fetch_rss(
        monkeypatch,
        entries=[FeedEntry(title="推廣優惠", url=AD_URL, published_at=None)],
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult()
    page_crawler.fetch.assert_not_awaited()
    db.fetch_one.assert_not_awaited()


async def yahoo_hk_crawler_run_no_published_times(
    monkeypatch, page_crawler, db, jitter, extract_body
):
    """Without any published time there is nothing to compare with the previous
    crawl, so it is not looked up."""
    _patch_fetch_rss(
        monkeypatch,
        entries=[FeedEntry(title="港交所公告", url=SECOND_URL, published_at=None)],
    )
    _serve(page_crawler, {SECOND_URL: SECOND_PAGE})

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="港交所公告",
                body="港交所今日公布季度業績。",
                source_url=SECOND_URL,
                published_at=None,
            )
        ]
    )
    db.fetch_one.assert_awaited_once_with(ERROR_LOG_SQL, SECOND_URL)


@pytest.mark.parametrize(
    "first_page, logged_urls, fetched",
    [
        pytest.param(FIRST_PAGE, [FIRST_URL], [SECOND_URL], id="in_error_log"),
        pytest.param(
            CrawlRateLimitedException("HTTP 429"),
            [],
            [FIRST_URL, SECOND_URL],
            id="rate_limited",
        ),
        pytest.param("<article></article>", [], [FIRST_URL, SECOND_URL], id="no_body"),
    ],
)
async def yahoo_hk_crawler_run_article_skipped(
    monkeypatch,
    page_crawler,
    db,
    jitter,
    extract_body,
    first_page,
    logged_urls,
    fetched,
):
    """An article already in crawl_error_log, rate limited, or without a body is
    left out without being recorded as a failure; the other article is kept."""
    _fill_db(db, logged_urls=logged_urls)
    _patch_fetch_rss(monkeypatch, entries=_make_entries())
    _serve(
        page_crawler,
        {FIRST_URL: first_page, SECOND_URL: SECOND_PAGE},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(successes=[_second_success()])
    assert page_crawler.fetch.await_args_list == [mock.call(url) for url in fetched]


async def yahoo_hk_crawler_run_article_blocked(
    monkeypatch, page_crawler, db, jitter, extract_body
):
    """An article that cannot be fetched is recorded as a URL_GET_FAILED failure
    after the page crawler's full retry count."""
    _patch_fetch_rss(monkeypatch, entries=_make_entries())
    _serve(
        page_crawler,
        {
            FIRST_URL: CrawlBlockedException("HTTP 403"),
            SECOND_URL: SECOND_PAGE,
        },
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[_second_success()],
        failures=[
            CrawlFailItem(
                source_url=FIRST_URL,
                error_type="CRAWL",
                error_code="SADI-6101",
                attempt_count=4,
            )
        ],
    )


async def yahoo_hk_crawler_run_parse_failed(monkeypatch, page_crawler, db, jitter):
    """An article whose body extraction raises is recorded as a PARSE_ERROR
    failure after one attempt."""
    monkeypatch.setattr(
        yahoo_hk_crawler,
        "extract_body_auto",
        MagicMock(
            side_effect=[ValueError("malformed markup"), "港交所今日公布季度業績。"]
        ),
    )
    _patch_fetch_rss(monkeypatch, entries=_make_entries())
    _serve(
        page_crawler,
        {FIRST_URL: "<html>", SECOND_URL: SECOND_PAGE},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[_second_success()],
        failures=[
            CrawlFailItem(
                source_url=FIRST_URL,
                error_type="PARSE",
                error_code="SADI-6201",
                attempt_count=1,
            )
        ],
    )


async def yahoo_hk_crawler_run_concurrency_limited(
    monkeypatch, page_crawler, db, jitter, extract_body
):
    """No more than max_concurrent articles are fetched at once."""
    release = asyncio.Event()
    in_flight = 0
    peak = 0
    urls = [f"https://hk.finance.yahoo.com/news/article-{n}.html" for n in range(3)]
    _patch_fetch_rss(
        monkeypatch,
        entries=[FeedEntry(title="新聞", url=url, published_at=None) for url in urls],
    )

    async def fetch(url):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await release.wait()
        in_flight -= 1
        response = MagicMock()
        response.text = SECOND_PAGE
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
                title="新聞",
                body="港交所今日公布季度業績。",
                source_url=url,
                published_at=None,
            )
            for url in urls
        ]
    )


async def yahoo_hk_crawler_run_rss_failed(monkeypatch, page_crawler, db, jitter):
    """A failed RSS fetch ends the crawl as fatal, before any article is fetched
    or the db is queried."""
    error = FeedFetchException("RSS feed returned no entries")
    _patch_fetch_rss(monkeypatch, error=error)

    with pytest.raises(CrawlFatalException) as excinfo:
        await _make_crawler(page_crawler, db).run()

    assert excinfo.value.__cause__ is error
    page_crawler.fetch.assert_not_awaited()
    db.fetch_one.assert_not_awaited()
