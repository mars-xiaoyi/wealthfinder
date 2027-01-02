import asyncio
from datetime import UTC, datetime, timedelta, timezone
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.config import CrawlConfig, CrawlSourceConfig
from app.crawl.crawlers import hkex_crawler
from app.crawl.crawlers.base_crawler import (
    CrawlFailItem,
    CrawlResult,
    CrawlSuccessItem,
    CrawlWindow,
)
from app.crawl.exceptions import (
    CrawlBlockedException,
    CrawlFatalException,
    CrawlRateLimitedException,
)
from app.crawl.parsers.pdf_parser import PdfEncryptedException, PdfParseException

HKT = timezone(timedelta(hours=8))
# 00:30 HKT on 2 April to 00:30 HKT on 3 April: both ends fall on an earlier UTC date.
WINDOW = CrawlWindow(
    start=datetime(2026, 4, 1, 16, 30, tzinfo=UTC),
    end=datetime(2026, 4, 2, 16, 30, tzinfo=UTC),
)
# Starts and ends part-way through a minute.
SECONDS_WINDOW = CrawlWindow(
    start=datetime(2026, 4, 14, 22, 5, 17, tzinfo=HKT),
    end=datetime(2026, 4, 15, 9, 0, 30, tzinfo=HKT),
)
SEARCH_URL = (
    "https://www1.hkexnews.hk/search/titlesearch.xhtml"
    "?lang=EN&category=0&market=SEHK&searchType=0&stockId="
    "&from=20260402&to=20260403&title="
)
COUNTER = ".component-loadmore-leftPart__container"
NO_MATCHES = ".result_norecords"
LOAD_MORE = "a.component-loadmore__link"
ROWS = "table tbody tr"
PDF_LINK = "td > div.doc-link > a[href$='.pdf']"
HEADLINE = "td > div.headline"
RELEASE_TIME = "td.release-time"
STOCK_CODE = "td.stock-short-code"
FIRST_URL = "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0402/first.pdf"
SECOND_URL = "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0402/second.pdf"
ERROR_LOG_SQL = "SELECT EXISTS(SELECT 1 FROM crawl_error_log WHERE url = $1) AS exists"
SECOND_SUCCESS = CrawlSuccessItem(
    title="董事會會議通告",
    body="董事會會議將於四月十日舉行。",
    source_url=SECOND_URL,
    published_at=datetime(2026, 4, 2, 2, 0, tzinfo=UTC),
    extra_metadata={"stock_code": ["00005"]},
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
    monkeypatch.setattr(hkex_crawler.random, "uniform", uniform)
    real_sleep = asyncio.sleep
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return uniform, sleeps


def _make_crawler(
    page_crawler, db, window=WINDOW, max_concurrent=3
) -> hkex_crawler.HKEXCrawler:
    return hkex_crawler.HKEXCrawler(
        CrawlSourceConfig(max_concurrent, 500, 1000), page_crawler, db, window
    )


def _element(text=None, href=None) -> MagicMock:
    element = MagicMock()
    element.text_content = AsyncMock(return_value=text)
    element.get_attribute = AsyncMock(return_value=href)
    return element


def _row(href, release=None, headline=None, stock=None) -> MagicMock:
    """A filings-table row; a cell given as None is missing from the row, and an
    href of None means the row has no PDF link."""
    cells = {
        PDF_LINK: None if href is None else _element(href=href),
        HEADLINE: None if headline is None else _element(headline),
        RELEASE_TIME: None if release is None else _element(release),
        STOCK_CODE: None if stock is None else _element(stock),
    }
    row = MagicMock()
    row.query_selector = AsyncMock(side_effect=cells.get)
    row.inner_html = AsyncMock(return_value="<td>row</td>")
    return row


def _make_page(counters, rows, no_matches=False, loaded=()) -> MagicMock:
    """A search page whose counter reads each of counters in turn; each LOAD MORE
    click appends the next batch in loaded to the visible rows."""
    page = MagicMock()
    page.goto = AsyncMock()
    page.wait_for_selector = AsyncMock()
    page.query_selector = AsyncMock(return_value=MagicMock() if no_matches else None)
    page.text_content = AsyncMock(side_effect=counters)
    page.click = AsyncMock()
    page.wait_for_function = AsyncMock()
    page.query_selector_all = AsyncMock(
        side_effect=lambda selector: (
            rows + [row for batch in loaded[: page.click.await_count] for row in batch]
        )
    )
    return page


def _patch_browser(monkeypatch, page) -> MagicMock:
    """hkex_crawler.BrowserManager builds a browser manager whose context opens
    page; the manager is returned."""
    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)
    browser = MagicMock()
    browser.start = AsyncMock()
    browser.stop = AsyncMock()
    browser.acquire_context = AsyncMock(return_value=context)
    browser.release_context = AsyncMock()
    monkeypatch.setattr(hkex_crawler, "BrowserManager", MagicMock(return_value=browser))
    return browser


def _serve(monkeypatch, page_crawler, pdfs) -> None:
    """Each URL in pdfs is fetched and parsed into its text; a crawl error is
    raised by the fetch, any other error by parse_pdf."""

    async def fetch(url):
        pdf = pdfs[url]
        if isinstance(pdf, (CrawlBlockedException, CrawlRateLimitedException)):
            raise pdf
        response = MagicMock()
        response.content = url.encode()
        return response

    async def parse_pdf(content):
        pdf = pdfs[content.decode()]
        if isinstance(pdf, BaseException):
            raise pdf
        return pdf

    page_crawler.fetch.side_effect = fetch
    monkeypatch.setattr(hkex_crawler, "parse_pdf", parse_pdf)


def _two_rows() -> list[MagicMock]:
    return [
        _row(
            "/listedco/listconews/sehk/2026/0402/first.pdf",
            release="02/04/2026 22:59",
            headline="業績公告",
            stock="00700",
        ),
        _row(
            SECOND_URL,
            release="02/04/2026 10:00",
            headline="董事會會議通告",
            stock="00005",
        ),
    ]


async def hkex_crawler_run_success(monkeypatch, page_crawler, db, jitter):
    """The filings listed for the window's HKT dates are fetched after a jittered
    pause; each keeps its trimmed headline, its HKT release time as UTC and its
    stock codes."""
    uniform, sleeps = jitter
    page = _make_page(
        ["Showing 2 of 2 records"],
        [
            _row(
                "/listedco/listconews/sehk/2026/0402/first.pdf",
                release=" Release Time: 02/04/2026 22:59",
                headline="  業績公告 ",
                stock="00700, 09988\n00005",
            ),
            _row(
                SECOND_URL,
                release="02/04/2026 10:00",
                headline="董事會會議通告",
                stock="00005",
            ),
        ],
    )
    browser = _patch_browser(monkeypatch, page)
    _serve(
        monkeypatch,
        page_crawler,
        {FIRST_URL: "騰訊全年盈利增長。", SECOND_URL: "董事會會議將於四月十日舉行。"},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="業績公告",
                body="騰訊全年盈利增長。",
                source_url=FIRST_URL,
                published_at=datetime(2026, 4, 2, 14, 59, tzinfo=UTC),
                extra_metadata={"stock_code": ["00700", "09988", "00005"]},
            ),
            SECOND_SUCCESS,
        ]
    )
    assert result.successes[0].published_at.tzinfo is UTC
    browser.start.assert_awaited_once_with()
    page.goto.assert_awaited_once_with(
        SEARCH_URL, wait_until="domcontentloaded", timeout=15000
    )
    page.wait_for_selector.assert_awaited_once_with(
        f"{COUNTER}, {NO_MATCHES}", timeout=15000
    )
    page.query_selector.assert_awaited_once_with(NO_MATCHES)
    page.text_content.assert_awaited_once_with(COUNTER, timeout=15000)
    page.click.assert_not_awaited()
    page.query_selector_all.assert_awaited_once_with(ROWS)
    browser.release_context.assert_awaited_once_with(
        browser.acquire_context.return_value
    )
    browser.stop.assert_awaited_once_with()
    assert page_crawler.fetch.await_args_list == [
        mock.call(FIRST_URL),
        mock.call(SECOND_URL),
    ]
    assert db.fetch_one.await_args_list == [
        mock.call(ERROR_LOG_SQL, FIRST_URL),
        mock.call(ERROR_LOG_SQL, SECOND_URL),
    ]
    assert uniform.call_args_list == [mock.call(0.5, 1.0)] * 2
    assert sleeps == [0.75, 0.75]


async def hkex_crawler_run_no_window(monkeypatch, page_crawler, db):
    """A crawl without a time window ends as fatal before the browser starts."""
    browser_manager = MagicMock()
    monkeypatch.setattr(hkex_crawler, "BrowserManager", browser_manager)

    with pytest.raises(CrawlFatalException):
        await _make_crawler(page_crawler, db, window=None).run()

    browser_manager.assert_not_called()


async def hkex_crawler_run_no_matches(monkeypatch, page_crawler, db):
    """A search that matches no filings gives an empty result."""
    page = _make_page([], [], no_matches=True)
    browser = _patch_browser(monkeypatch, page)

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult()
    page.text_content.assert_not_awaited()
    page.query_selector_all.assert_not_awaited()
    browser.release_context.assert_awaited_once_with(
        browser.acquire_context.return_value
    )
    browser.stop.assert_awaited_once_with()
    page_crawler.fetch.assert_not_awaited()


async def hkex_crawler_run_window_filtered(monkeypatch, page_crawler, db, jitter):
    """Only filings released inside the window, compared at minute precision, and
    those with an unreadable release time are kept."""
    urls = {
        name: f"https://www1.hkexnews.hk/listedco/{name}.pdf"
        for name in ("end", "last", "unreadable", "first", "before")
    }
    page = _make_page(
        ["Showing 5 of 5 records"],
        [
            _row(urls["end"], release="15/04/2026 09:00"),
            _row(urls["last"], release="15/04/2026 08:59"),
            _row(urls["unreadable"], release="即將公布"),
            _row(urls["first"], release="14/04/2026 22:05"),
            _row(urls["before"], release="14/04/2026 22:04"),
        ],
    )
    _patch_browser(monkeypatch, page)
    _serve(monkeypatch, page_crawler, dict.fromkeys(urls.values(), "公告內容。"))

    result = await _make_crawler(page_crawler, db, window=SECONDS_WINDOW).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="",
                body="公告內容。",
                source_url=url,
                published_at=published_at,
                extra_metadata={"stock_code": []},
            )
            for url, published_at in [
                (urls["last"], datetime(2026, 4, 15, 0, 59, tzinfo=UTC)),
                (urls["unreadable"], None),
                (urls["first"], datetime(2026, 4, 14, 14, 5, tzinfo=UTC)),
            ]
        ]
    )


@pytest.mark.parametrize(
    "counters, oldest, shown",
    [
        pytest.param(
            [
                "Showing 100 of 250 records",
                "Showing 200 of 250 records",
                "Showing 250 of 250 records",
            ],
            "14/04/2026 23:00",
            [100, 200],
            id="until_all_visible",
        ),
        pytest.param(
            ["Showing 100 of 900 records"], "14/04/2026 22:04", [], id="past_start"
        ),
        pytest.param(
            ["Showing 100 of 101 records", "Showing 101 of 101 records"],
            "14/04/2026 22:05",
            [100],
            id="start_minute",
        ),
        pytest.param(
            ["Showing 100 of 101 records", "Showing 101 of 101 records"],
            "即將公布",
            [100],
            id="unreadable",
        ),
        pytest.param(
            ["Showing 100 of 5000 records"] * 30,
            "14/04/2026 23:00",
            [100] * 30,
            id="click_limit",
        ),
    ],
)
async def hkex_crawler_run_load_more(
    monkeypatch, page_crawler, db, jitter, counters, oldest, shown
):
    """LOAD MORE is clicked, each time waiting for the counter to pass the rows
    shown, until every row is visible, the oldest (last) row is released before
    the window, or after 30 clicks."""
    newest = "https://www1.hkexnews.hk/listedco/newest.pdf"
    url = "https://www1.hkexnews.hk/listedco/oldest.pdf"
    page = _make_page(
        counters,
        [_row(newest, release="15/04/2026 08:00"), _row(url, release=oldest)],
    )
    _patch_browser(monkeypatch, page)
    _serve(monkeypatch, page_crawler, {newest: "公告內容。", url: "公告內容。"})

    await _make_crawler(page_crawler, db, window=SECONDS_WINDOW).run()

    assert page.click.await_args_list == [mock.call(LOAD_MORE, timeout=15000)] * len(
        shown
    )
    assert [
        (wait.kwargs["arg"], wait.kwargs["timeout"])
        for wait in page.wait_for_function.await_args_list
    ] == [({"selector": COUNTER, "prev": prev}, 15000) for prev in shown]


async def hkex_crawler_run_load_more_rows_collected(
    monkeypatch, page_crawler, db, jitter
):
    """Each LOAD MORE click is followed by a wait for the counter, and the rows
    are read once every click has loaded its rows."""
    urls = [f"https://www1.hkexnews.hk/listedco/{n}.pdf" for n in range(1, 4)]
    page = _make_page(
        ["Showing 1 of 3 records", "Showing 2 of 3 records", "Showing 3 of 3 records"],
        [_row(urls[0])],
        loaded=[[_row(urls[1])], [_row(urls[2])]],
    )
    _patch_browser(monkeypatch, page)
    _serve(monkeypatch, page_crawler, dict.fromkeys(urls, "公告內容。"))

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="",
                body="公告內容。",
                source_url=url,
                published_at=None,
                extra_metadata={"stock_code": []},
            )
            for url in urls
        ]
    )
    assert [name for name, _, _ in page.mock_calls] == [
        "goto",
        "wait_for_selector",
        "query_selector",
        "text_content",
        "query_selector_all",
        "click",
        "wait_for_function",
        "text_content",
        "query_selector_all",
        "click",
        "wait_for_function",
        "text_content",
        "query_selector_all",
    ]


async def hkex_crawler_run_load_more_no_rows(monkeypatch, page_crawler, db, jitter):
    """LOAD MORE is clicked while no row is visible yet."""
    page = _make_page(["Showing 0 of 1 records", "Showing 1 of 1 records"], [])
    _patch_browser(monkeypatch, page)

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult()
    page.click.assert_awaited_once_with(LOAD_MORE, timeout=15000)


async def hkex_crawler_run_rows_without_link(monkeypatch, page_crawler, db, jitter):
    """Rows without a PDF link are dropped; a row with a blank stock cell and no
    other cells is kept with an empty title, no release time and no stock
    codes."""
    page = _make_page(
        ["Showing 3 of 3 records"],
        [
            _row(None, release="02/04/2026 11:00"),
            _row(""),
            _row(SECOND_URL, stock=" \n "),
        ],
    )
    _patch_browser(monkeypatch, page)
    _serve(monkeypatch, page_crawler, {SECOND_URL: "董事會會議將於四月十日舉行。"})

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="",
                body="董事會會議將於四月十日舉行。",
                source_url=SECOND_URL,
                published_at=None,
                extra_metadata={"stock_code": []},
            )
        ]
    )


@pytest.mark.parametrize(
    "break_page, error, releases",
    [
        pytest.param(
            lambda browser, page, error: setattr(
                browser, "acquire_context", AsyncMock(side_effect=error)
            ),
            RuntimeError("Browser not started"),
            0,
            id="no_context",
        ),
        pytest.param(
            lambda browser, page, error: setattr(
                page, "wait_for_selector", AsyncMock(side_effect=error)
            ),
            PlaywrightTimeoutError("Timeout 15000ms exceeded"),
            1,
            id="search_not_loaded",
        ),
        pytest.param(
            lambda browser, page, error: setattr(
                page, "click", AsyncMock(side_effect=error)
            ),
            PlaywrightTimeoutError("Timeout 15000ms exceeded"),
            1,
            id="load_more_failed",
        ),
    ],
)
async def hkex_crawler_run_search_failed(
    monkeypatch, page_crawler, db, break_page, error, releases
):
    """A failure while reading the search results ends the crawl as fatal, after
    any acquired context is released and the browser is stopped."""
    page = _make_page(["Showing 100 of 101 records"], [])
    browser = _patch_browser(monkeypatch, page)
    context = browser.acquire_context.return_value
    break_page(browser, page, error)

    with pytest.raises(CrawlFatalException) as excinfo:
        await _make_crawler(page_crawler, db).run()

    assert excinfo.value.__cause__ is error
    assert browser.release_context.await_args_list == [mock.call(context)] * releases
    browser.stop.assert_awaited_once_with()
    page_crawler.fetch.assert_not_awaited()


async def hkex_crawler_run_counter_unreadable(monkeypatch, page_crawler, db):
    """A results counter without numbers ends the crawl as fatal."""
    page = _make_page([None], [])
    browser = _patch_browser(monkeypatch, page)

    with pytest.raises(CrawlFatalException) as excinfo:
        await _make_crawler(page_crawler, db).run()

    assert isinstance(excinfo.value.__cause__, ValueError)
    browser.stop.assert_awaited_once_with()


@pytest.mark.parametrize(
    "first_pdf, first_logged, fetched",
    [
        pytest.param("業績公告內容。", True, [SECOND_URL], id="in_error_log"),
        pytest.param(
            CrawlRateLimitedException("HTTP 429"),
            False,
            [FIRST_URL, SECOND_URL],
            id="rate_limited",
        ),
    ],
)
async def hkex_crawler_run_filing_skipped(
    monkeypatch, page_crawler, db, jitter, first_pdf, first_logged, fetched
):
    """A filing already in crawl_error_log or rate limited is left out without
    being recorded as a failure; the other filing is kept."""
    db.fetch_one.side_effect = [{"exists": first_logged}, {"exists": False}]
    _patch_browser(monkeypatch, _make_page(["Showing 2 of 2 records"], _two_rows()))
    _serve(
        monkeypatch,
        page_crawler,
        {FIRST_URL: first_pdf, SECOND_URL: "董事會會議將於四月十日舉行。"},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(successes=[SECOND_SUCCESS])
    assert page_crawler.fetch.await_args_list == [mock.call(url) for url in fetched]


@pytest.mark.parametrize(
    "first_pdf, error_type, error_code, attempt_count",
    [
        pytest.param(
            CrawlBlockedException("HTTP 404"), "CRAWL", "SADI-6101", 4, id="blocked"
        ),
        pytest.param(
            PdfEncryptedException("PDF is encrypted"),
            "PARSE",
            "SADI-6202",
            1,
            id="encrypted",
        ),
        pytest.param(
            PdfParseException("Both parsers returned empty text"),
            "PARSE",
            "SADI-6203",
            1,
            id="unparseable",
        ),
        pytest.param(
            RuntimeError("malformed xref table"),
            "PARSE",
            "SADI-6201",
            1,
            id="unexpected_error",
        ),
    ],
)
async def hkex_crawler_run_filing_failed(
    monkeypatch,
    page_crawler,
    db,
    jitter,
    first_pdf,
    error_type,
    error_code,
    attempt_count,
):
    """A filing that cannot be fetched is recorded as a failure after the page
    crawler's full retry count; one that cannot be parsed after one attempt."""
    _patch_browser(monkeypatch, _make_page(["Showing 2 of 2 records"], _two_rows()))
    _serve(
        monkeypatch,
        page_crawler,
        {FIRST_URL: first_pdf, SECOND_URL: "董事會會議將於四月十日舉行。"},
    )

    result = await _make_crawler(page_crawler, db).run()

    assert result == CrawlResult(
        successes=[SECOND_SUCCESS],
        failures=[
            CrawlFailItem(
                source_url=FIRST_URL,
                error_type=error_type,
                error_code=error_code,
                attempt_count=attempt_count,
            )
        ],
    )


async def hkex_crawler_run_concurrency_limited(monkeypatch, page_crawler, db, jitter):
    """No more than max_concurrent filings are fetched at once."""
    release = asyncio.Event()
    in_flight = 0
    peak = 0
    urls = [f"https://www1.hkexnews.hk/listedco/{n}.pdf" for n in range(1, 4)]
    _patch_browser(
        monkeypatch,
        _make_page(["Showing 3 of 3 records"], [_row(url) for url in urls]),
    )
    _serve(monkeypatch, page_crawler, dict.fromkeys(urls, "公告內容。"))
    serve = page_crawler.fetch.side_effect

    async def fetch(url):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await release.wait()
        in_flight -= 1
        return await serve(url)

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
                body="公告內容。",
                source_url=url,
                published_at=None,
                extra_metadata={"stock_code": []},
            )
            for url in urls
        ]
    )
