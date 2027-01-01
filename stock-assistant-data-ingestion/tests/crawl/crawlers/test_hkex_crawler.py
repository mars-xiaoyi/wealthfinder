from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import CrawlConfig, CrawlSourceConfig
from app.common.error_codes import CrawlErrorCode, DocumentParseErrorCode
from app.crawl.crawlers.base_crawler import CrawlWindow
from app.crawl.exceptions import CrawlBlockedException, CrawlFatalException
from app.crawl.crawlers.hkex_crawler import (
    NO_MATCHES_SELECTOR,
    PAGINATION_SELECTOR,
    HKEXAnnouncement,
    HKEXCrawler,
)
from app.crawl.parsers.pdf_parser import PdfEncryptedException, PdfParseException


def make_source_config(max_concurrent: int = 5) -> CrawlSourceConfig:
    return CrawlSourceConfig(
        max_concurrent=max_concurrent,
        request_interval_min_ms=0,
        request_interval_max_ms=0,
    )


def make_page_crawler(max_retry: int = 3) -> MagicMock:
    pc = MagicMock()
    pc.config = CrawlConfig(
        max_retry=max_retry,
        retry_base_wait_ms=10,
        request_timeout_s=10,
        browser_navigation_timeout_ms=15000,
        crawl_sources={},
    )
    pc.fetch = AsyncMock()
    return pc


def make_db(in_error_log: bool = False) -> MagicMock:
    db = MagicMock()
    db.fetch_one = AsyncMock(return_value={"exists": in_error_log})
    return db


_HKT = timezone(timedelta(hours=8))
# The whole of 2 April 2026, HKT.
DAY_WINDOW = CrawlWindow(
    start=datetime(2026, 4, 2, tzinfo=_HKT),
    end=datetime(2026, 4, 3, tzinfo=_HKT),
)


def make_crawler(
    page_crawler=None,
    db=None,
    window: CrawlWindow = DAY_WINDOW,
    max_concurrent: int = 5,
) -> HKEXCrawler:
    return HKEXCrawler(
        source_config=make_source_config(max_concurrent),
        page_crawler=page_crawler or make_page_crawler(),
        db=db or make_db(),
        window=window,
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class TestParseReleaseTime:
    def test_converts_hkt_to_utc(self):
        result = HKEXCrawler._parse_release_time("02/04/2026 22:59")
        # 22:59 HKT = 14:59 UTC same day
        assert result == datetime(2026, 4, 2, 14, 59, tzinfo=timezone.utc)

    def test_strips_release_time_label_prefix(self):
        # Live HKEX cells render as ' Release Time: 14/04/2026 22:52' — the
        # label must be tolerated, not rejected.
        result = HKEXCrawler._parse_release_time(" Release Time: 14/04/2026 22:52")
        assert result == datetime(2026, 4, 14, 14, 52, tzinfo=timezone.utc)

    def test_invalid_format_raises(self):
        with pytest.raises(ValueError):
            HKEXCrawler._parse_release_time("not a date")

    def test_no_timestamp_pattern_raises(self):
        with pytest.raises(ValueError, match="No timestamp pattern"):
            HKEXCrawler._parse_release_time("Release Time:")


class TestParsePaginationCounts:
    def test_equal_counts(self):
        assert HKEXCrawler._parse_pagination_counts("Showing 1471 of 1471 records") == (
            1471,
            1471,
        )

    def test_unequal_counts(self):
        assert HKEXCrawler._parse_pagination_counts("Showing 100 of 1471 records") == (
            100,
            1471,
        )

    def test_invalid_raises(self):
        with pytest.raises(ValueError):
            HKEXCrawler._parse_pagination_counts("nothing here")


class TestParseStockCodes:
    def test_single_code(self):
        assert HKEXCrawler._parse_stock_codes("00700") == ["00700"]

    def test_comma_separated(self):
        assert HKEXCrawler._parse_stock_codes("00700, 00388") == ["00700", "00388"]

    def test_whitespace_separated(self):
        assert HKEXCrawler._parse_stock_codes("00700\n00388") == ["00700", "00388"]

    def test_empty(self):
        assert HKEXCrawler._parse_stock_codes("") == []
        assert HKEXCrawler._parse_stock_codes("   ") == []


# ---------------------------------------------------------------------------
# Phase 2 — _fetch_one_pdf branches
# ---------------------------------------------------------------------------

def _announcement(
    pdf_url: str = "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0402/test.pdf",
) -> HKEXAnnouncement:
    return HKEXAnnouncement(
        pdf_url=pdf_url,
        title="Sample Title",
        published_at=datetime(2026, 4, 2, 14, 59, tzinfo=timezone.utc),
        stock_codes=["00700"],
    )


class TestFetchOnePdf:
    @pytest.mark.asyncio
    async def test_success(self):
        pc = make_page_crawler()
        response = MagicMock()
        response.content = b"%PDF-1.4 fake"
        pc.fetch.return_value = response
        crawler = make_crawler(page_crawler=pc)

        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        with patch(
            "app.crawl.crawlers.hkex_crawler.parse_pdf",
            new=AsyncMock(return_value="extracted body"),
        ):
            await crawler._fetch_one_pdf(_announcement(), result)

        assert len(result.successes) == 1
        assert len(result.failures) == 0
        s = result.successes[0]
        assert s.title == "Sample Title"
        assert s.body == "extracted body"
        assert s.extra_metadata == {"stock_code": ["00700"]}

    @pytest.mark.asyncio
    async def test_blocked_403(self):
        pc = make_page_crawler()
        pc.fetch.side_effect = CrawlBlockedException("HTTP 403 for x")
        crawler = make_crawler(page_crawler=pc)
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        await crawler._fetch_one_pdf(_announcement(), result)

        assert len(result.failures) == 1
        f = result.failures[0]
        assert f.error_type == CrawlErrorCode.URL_GET_FAILED.error_type
        assert f.error_code == CrawlErrorCode.URL_GET_FAILED.error_code

    @pytest.mark.asyncio
    async def test_network_error_uses_max_retry(self):
        pc = make_page_crawler(max_retry=4)
        pc.fetch.side_effect = CrawlBlockedException("retries exhausted")
        crawler = make_crawler(page_crawler=pc)
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        await crawler._fetch_one_pdf(_announcement(), result)

        assert result.failures[0].error_code == CrawlErrorCode.URL_GET_FAILED.error_code
        assert result.failures[0].attempt_count == 4

    @pytest.mark.asyncio
    async def test_pdf_encrypted(self):
        pc = make_page_crawler()
        response = MagicMock()
        response.content = b"%PDF"
        pc.fetch.return_value = response
        crawler = make_crawler(page_crawler=pc)
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        with patch(
            "app.crawl.crawlers.hkex_crawler.parse_pdf",
            new=AsyncMock(side_effect=PdfEncryptedException("encrypted")),
        ):
            await crawler._fetch_one_pdf(_announcement(), result)

        assert result.failures[0].error_code == DocumentParseErrorCode.PDF_ENCRYPTED.error_code
        assert result.failures[0].error_type == DocumentParseErrorCode.PDF_ENCRYPTED.error_type

    @pytest.mark.asyncio
    async def test_pdf_parse_error(self):
        pc = make_page_crawler()
        pc.fetch.return_value = MagicMock(content=b"%PDF")
        crawler = make_crawler(page_crawler=pc)
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        with patch(
            "app.crawl.crawlers.hkex_crawler.parse_pdf",
            new=AsyncMock(side_effect=PdfParseException("bad")),
        ):
            await crawler._fetch_one_pdf(_announcement(), result)

        assert result.failures[0].error_code == DocumentParseErrorCode.PDF_PARSE_ERROR.error_code

    @pytest.mark.asyncio
    async def test_unexpected_parse_exception(self, caplog):
        # An exception not caught by the two typed handlers above (neither
        # PdfEncryptedException nor PdfParseException) falls through to the
        # generic Exception catch, tagged DocumentParseErrorCode.PARSE_ERROR.
        pc = make_page_crawler()
        pc.fetch.return_value = MagicMock(content=b"%PDF")
        crawler = make_crawler(page_crawler=pc)
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        with patch(
            "app.crawl.crawlers.hkex_crawler.parse_pdf",
            new=AsyncMock(side_effect=RuntimeError("unexpected")),
        ):
            await crawler._fetch_one_pdf(_announcement(), result)

        assert result.failures[0].error_code == DocumentParseErrorCode.PARSE_ERROR.error_code
        # Severity comes from DocumentParseErrorCode.PARSE_ERROR.log_level
        # (WARNING by default), not a hardcoded logger.exception() (ERROR) —
        # but exc_info is still attached so the traceback isn't lost.
        records = [r for r in caplog.records if "Unexpected PDF parse failure" in r.message]
        assert len(records) == 1
        assert records[0].levelno == DocumentParseErrorCode.PARSE_ERROR.log_level
        assert records[0].exc_info is not None

    @pytest.mark.asyncio
    async def test_empty_body_skips_without_failure(self):
        pc = make_page_crawler()
        pc.fetch.return_value = MagicMock(content=b"%PDF")
        crawler = make_crawler(page_crawler=pc)
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        with patch(
            "app.crawl.crawlers.hkex_crawler.parse_pdf",
            new=AsyncMock(return_value="   "),
        ):
            await crawler._fetch_one_pdf(_announcement(), result)

        assert result.successes == []
        assert result.failures == []


# ---------------------------------------------------------------------------
# _fetch_pdfs — pre-check skip
# ---------------------------------------------------------------------------

class TestFetchPdfs:
    @pytest.mark.asyncio
    async def test_skips_url_in_error_log(self):
        pc = make_page_crawler()
        crawler = make_crawler(
            page_crawler=pc,
            db=make_db(in_error_log=True),
        )
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        await crawler._fetch_pdfs([_announcement()], result)

        pc.fetch.assert_not_called()
        assert result.successes == []
        assert result.failures == []

    @pytest.mark.asyncio
    async def test_processes_url_not_in_error_log(self):
        pc = make_page_crawler()
        pc.fetch.return_value = MagicMock(content=b"%PDF")
        crawler = make_crawler(
            page_crawler=pc,
            db=make_db(in_error_log=False),
        )
        from app.crawl.crawlers.base_crawler import CrawlResult

        result = CrawlResult()
        with patch(
            "app.crawl.crawlers.hkex_crawler.parse_pdf",
            new=AsyncMock(return_value="body"),
        ):
            await crawler._fetch_pdfs([_announcement()], result)

        assert len(result.successes) == 1


# ---------------------------------------------------------------------------
# _collect_announcements — Phase 1 pagination flow
# ---------------------------------------------------------------------------

def _make_fake_row(
    pdf_href: str | None,
    headline: str = "",
    release: str = "",
    stock: str = "",
    *,
    inner_html: str = "<td>stub</td>",
):
    """
    Build a playwright-row stub. Pass pdf_href=None to simulate a row with no
    `.doc-link` PDF anchor; pass pdf_href="" to simulate an anchor with an
    empty href attribute.
    """
    pdf_el: AsyncMock | None
    if pdf_href is None:
        pdf_el = None
    else:
        pdf_el = AsyncMock()
        pdf_el.get_attribute = AsyncMock(return_value=pdf_href)

    headline_el = AsyncMock()
    headline_el.text_content = AsyncMock(return_value=headline)

    release_el = AsyncMock()
    release_el.text_content = AsyncMock(return_value=release)

    stock_el = AsyncMock()
    stock_el.text_content = AsyncMock(return_value=stock)

    async def query_selector(sel):
        if "doc-link" in sel:
            return pdf_el
        if "headline" in sel:
            return headline_el
        if "release-time" in sel:
            return release_el
        if "stock-short-code" in sel:
            return stock_el
        return None

    row = MagicMock()
    row.query_selector = AsyncMock(side_effect=query_selector)
    row.inner_html = AsyncMock(return_value=inner_html)
    return row


def _make_fake_page(pagination_states: list[str], rows: list, no_matches: bool = False):
    page = MagicMock()
    page.goto = AsyncMock()
    page.wait_for_selector = AsyncMock()
    page.query_selector = AsyncMock(return_value=MagicMock() if no_matches else None)
    page.click = AsyncMock()
    page.wait_for_function = AsyncMock()
    page.text_content = AsyncMock(side_effect=pagination_states)
    page.query_selector_all = AsyncMock(return_value=rows)
    return page


def _make_fake_browser_manager(page) -> MagicMock:
    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)
    bm = MagicMock()
    bm.start = AsyncMock()
    bm.stop = AsyncMock()
    bm.acquire_context = AsyncMock(return_value=context)
    bm.release_context = AsyncMock()
    return bm


class TestExtractRow:
    @pytest.mark.asyncio
    async def test_ok_row_returns_announcement(self):
        row = _make_fake_row(
            pdf_href="/listedco/test.pdf",
            headline="Title",
            release="02/04/2026 22:59",
            stock="00700",
        )
        crawler = make_crawler()

        parsed, reason = await crawler._extract_row(row)

        assert reason == "ok"
        assert parsed is not None
        assert parsed.pdf_url == "https://www1.hkexnews.hk/listedco/test.pdf"
        assert parsed.published_at == datetime(2026, 4, 2, 14, 59, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    async def test_drops_row_without_pdf_link(self):
        row = _make_fake_row(pdf_href=None)
        crawler = make_crawler()

        parsed, reason = await crawler._extract_row(row)

        assert parsed is None
        assert reason == "no_pdf_link"

    @pytest.mark.asyncio
    async def test_drops_row_with_empty_href(self):
        row = _make_fake_row(pdf_href="")
        crawler = make_crawler()

        parsed, reason = await crawler._extract_row(row)

        assert parsed is None
        assert reason == "no_href"

    @pytest.mark.asyncio
    async def test_ok_row_with_unparseable_release_time_keeps_announcement(self):
        row = _make_fake_row(
            pdf_href="/a.pdf",
            headline="Title",
            release="bogus date",
            stock="00700",
        )
        crawler = make_crawler()

        parsed, reason = await crawler._extract_row(row)

        assert reason == "ok"
        assert parsed is not None
        assert parsed.published_at is None


class TestCollectAnnouncements:
    @pytest.mark.asyncio
    async def test_terminates_on_equal_counts(self):
        row = _make_fake_row(
            pdf_href="/listedco/test.pdf",
            headline="Title",
            release="02/04/2026 22:59",
            stock="00700",
        )
        page = _make_fake_page(
            pagination_states=["Showing 2 of 2 records"], rows=[row]
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()

        announcements = await crawler._collect_announcements(bm, DAY_WINDOW)

        assert len(announcements) == 1
        assert announcements[0].pdf_url.startswith("https://www1.hkexnews.hk/")
        assert announcements[0].stock_codes == ["00700"]
        page.click.assert_not_called()

    @pytest.mark.asyncio
    async def test_logs_row_bucket_summary(self, caplog):
        import logging as _logging

        ok_row = _make_fake_row(
            pdf_href="/a.pdf",
            headline="T",
            release="02/04/2026 10:00",
            stock="00700",
        )
        no_link_row = _make_fake_row(pdf_href=None)
        no_href_row = _make_fake_row(pdf_href="")
        page = _make_fake_page(
            pagination_states=["Showing 3 of 3 records"],
            rows=[ok_row, no_link_row, no_href_row],
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()

        with caplog.at_level(_logging.INFO, logger="app.crawl.crawlers.hkex_crawler"):
            announcements = await crawler._collect_announcements(bm, DAY_WINDOW)

        assert len(announcements) == 1
        summary = next(
            r.getMessage() for r in caplog.records if "row buckets" in r.getMessage()
        )
        assert "total=3" in summary
        assert "parsed=1" in summary
        assert "'no_pdf_link': 1" in summary
        assert "'no_href': 1" in summary

    @pytest.mark.asyncio
    async def test_clicks_load_more_until_complete(self):
        row = _make_fake_row(
            pdf_href="https://www1.hkexnews.hk/abs.pdf",
            headline="t",
            release="02/04/2026 10:00",
            stock="00001",
        )
        page = _make_fake_page(
            pagination_states=[
                "Showing 1 of 3 records",
                "Showing 2 of 3 records",
                "Showing 3 of 3 records",
            ],
            rows=[row],
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()

        await crawler._collect_announcements(bm, DAY_WINDOW)

        assert page.click.call_count == 2  # clicked twice before reaching 3 of 3
        # Each click must be followed by wait_for_function polling the counter;
        # domcontentloaded is not a reliable signal for the LOAD MORE XHR.
        assert page.wait_for_function.call_count == 2

    @pytest.mark.asyncio
    async def test_pagination_read_uses_configured_nav_timeout(self):
        # Regression test: text_content() used to be called with no timeout
        # argument, silently falling back to Playwright's hardcoded 30000ms
        # default instead of CRAWL_BROWSER_NAV_TIMEOUT_MS — unlike goto/click
        # in this same method, which already passed timeout=nav_timeout_ms.
        # Caused two real full-day HKEX outages during the 2026-09 volume
        # test (see progress.md) before being caught and fixed here.
        row = _make_fake_row(
            pdf_href="/listedco/test.pdf",
            headline="Title",
            release="02/04/2026 22:59",
            stock="00700",
        )
        page = _make_fake_page(
            pagination_states=["Showing 2 of 2 records"], rows=[row]
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()  # nav timeout = 15000, per make_page_crawler()

        await crawler._collect_announcements(bm, DAY_WINDOW)

        page.text_content.assert_called_once_with(
            PAGINATION_SELECTOR, timeout=15000
        )

    @pytest.mark.asyncio
    async def test_waits_for_the_counter_or_the_no_matches_marker(self):
        page = _make_fake_page(pagination_states=["Showing 0 of 0 records"], rows=[])
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()  # nav timeout = 15000, per make_page_crawler()

        await crawler._collect_announcements(bm, DAY_WINDOW)

        page.wait_for_selector.assert_called_once_with(
            f"{PAGINATION_SELECTOR}, {NO_MATCHES_SELECTOR}", timeout=15000
        )
        page.query_selector.assert_called_once_with(NO_MATCHES_SELECTOR)

    @pytest.mark.asyncio
    async def test_returns_nothing_when_the_search_matches_no_filings(self):
        page = _make_fake_page(pagination_states=[], rows=[], no_matches=True)
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()

        announcements = await crawler._collect_announcements(bm, DAY_WINDOW)

        assert announcements == []
        page.text_content.assert_not_called()
        page.click.assert_not_called()
        page.query_selector_all.assert_not_called()
        bm.release_context.assert_called_once()

    @pytest.mark.asyncio
    async def test_searches_every_hkt_date_of_the_window(self):
        # 16:30 UTC on 14 April is 00:30 HKT on 15 April: the search uses HKT dates.
        window = CrawlWindow(
            start=datetime(2026, 4, 14, 16, 30, tzinfo=timezone.utc),
            end=datetime(2026, 4, 16, 1, 0, tzinfo=timezone.utc),
        )
        page = _make_fake_page(pagination_states=["Showing 0 of 0 records"], rows=[])
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler(window=window)

        announcements = await crawler._collect_announcements(bm, window)

        assert announcements == []
        url = page.goto.call_args.args[0]
        assert "&from=20260415&to=20260416&" in url

    @pytest.mark.asyncio
    async def test_keeps_only_rows_released_inside_the_window(self):
        window = CrawlWindow(
            start=datetime(2026, 4, 14, 22, 30, tzinfo=_HKT),
            end=datetime(2026, 4, 15, 9, 0, tzinfo=_HKT),
        )
        rows = [
            _make_fake_row(pdf_href="/at_end.pdf", release="15/04/2026 09:00"),
            _make_fake_row(pdf_href="/next_morning.pdf", release="15/04/2026 08:59"),
            _make_fake_row(pdf_href="/unreadable.pdf", release="bogus"),
            _make_fake_row(pdf_href="/at_start.pdf", release="14/04/2026 22:30"),
            _make_fake_row(pdf_href="/before_start.pdf", release="14/04/2026 22:29"),
        ]
        page = _make_fake_page(pagination_states=["Showing 5 of 5 records"], rows=rows)
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler(window=window)

        announcements = await crawler._collect_announcements(bm, window)

        assert [a.pdf_url for a in announcements] == [
            "https://www1.hkexnews.hk/next_morning.pdf",
            "https://www1.hkexnews.hk/unreadable.pdf",
            "https://www1.hkexnews.hk/at_start.pdf",
        ]
        assert [a.published_at for a in announcements] == [
            datetime(2026, 4, 15, 0, 59, tzinfo=timezone.utc),
            None,
            datetime(2026, 4, 14, 14, 30, tzinfo=timezone.utc),
        ]

    @pytest.mark.asyncio
    async def test_compares_the_window_at_minute_precision(self):
        window = CrawlWindow(
            start=datetime(2026, 4, 14, 22, 5, 17, tzinfo=_HKT),
            end=datetime(2026, 4, 15, 9, 0, 30, tzinfo=_HKT),
        )
        rows = [
            _make_fake_row(pdf_href="/end_minute.pdf", release="15/04/2026 09:00"),
            _make_fake_row(pdf_href="/start_minute.pdf", release="14/04/2026 22:05"),
            _make_fake_row(pdf_href="/before.pdf", release="14/04/2026 22:04"),
        ]
        page = _make_fake_page(pagination_states=["Showing 3 of 3 records"], rows=rows)
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler(window=window)

        announcements = await crawler._collect_announcements(bm, window)

        assert [a.pdf_url for a in announcements] == [
            "https://www1.hkexnews.hk/start_minute.pdf"
        ]

    @pytest.mark.asyncio
    async def test_keeps_loading_when_the_oldest_row_is_in_the_start_minute(self):
        window = CrawlWindow(
            start=datetime(2026, 4, 14, 22, 5, 17, tzinfo=_HKT),
            end=datetime(2026, 4, 15, 9, 0, tzinfo=_HKT),
        )
        rows = [_make_fake_row(pdf_href="/start_minute.pdf", release="14/04/2026 22:05")]
        page = _make_fake_page(
            pagination_states=["Showing 100 of 101 records", "Showing 101 of 101 records"],
            rows=rows,
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler(window=window)

        announcements = await crawler._collect_announcements(bm, window)

        assert page.click.call_count == 1
        assert [a.pdf_url for a in announcements] == [
            "https://www1.hkexnews.hk/start_minute.pdf"
        ]

    @pytest.mark.asyncio
    async def test_stops_loading_once_rows_reach_before_the_window(self):
        window = CrawlWindow(
            start=datetime(2026, 4, 14, 22, 0, tzinfo=_HKT),
            end=datetime(2026, 4, 15, 9, 0, tzinfo=_HKT),
        )
        rows = [
            _make_fake_row(pdf_href="/in_window.pdf", release="14/04/2026 22:10"),
            _make_fake_row(pdf_href="/earlier.pdf", release="14/04/2026 21:59"),
        ]
        page = _make_fake_page(
            pagination_states=["Showing 100 of 900 records"], rows=rows
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler(window=window)

        announcements = await crawler._collect_announcements(bm, window)

        page.click.assert_not_called()
        assert [a.pdf_url for a in announcements] == [
            "https://www1.hkexnews.hk/in_window.pdf"
        ]

    @pytest.mark.asyncio
    async def test_keeps_loading_when_the_oldest_row_is_at_the_window_start(self):
        window = CrawlWindow(
            start=datetime(2026, 4, 14, 22, 0, tzinfo=_HKT),
            end=datetime(2026, 4, 15, 9, 0, tzinfo=_HKT),
        )
        rows = [_make_fake_row(pdf_href="/at_start.pdf", release="14/04/2026 22:00")]
        page = _make_fake_page(
            pagination_states=["Showing 100 of 101 records", "Showing 101 of 101 records"],
            rows=rows,
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler(window=window)

        announcements = await crawler._collect_announcements(bm, window)

        assert page.click.call_count == 1
        assert [a.pdf_url for a in announcements] == [
            "https://www1.hkexnews.hk/at_start.pdf"
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first_page_rows",
        [
            pytest.param([], id="no_rows"),
            pytest.param([_make_fake_row(pdf_href="/a.pdf", release="bogus")], id="unreadable"),
        ],
    )
    async def test_keeps_loading_when_the_oldest_release_time_is_unknown(
        self, first_page_rows
    ):
        page = _make_fake_page(
            pagination_states=["Showing 100 of 101 records", "Showing 101 of 101 records"],
            rows=first_page_rows,
        )
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()

        await crawler._collect_announcements(bm, DAY_WINDOW)

        assert page.click.call_count == 1


# ---------------------------------------------------------------------------
# run() — top-level
# ---------------------------------------------------------------------------

class TestRun:
    @pytest.mark.asyncio
    async def test_no_window_raises_fatal(self):
        crawler = HKEXCrawler(
            source_config=make_source_config(),
            page_crawler=make_page_crawler(),
            db=make_db(),
        )

        with patch("app.crawl.crawlers.hkex_crawler.BrowserManager") as browser_manager:
            with pytest.raises(CrawlFatalException):
                await crawler.run()

        browser_manager.assert_not_called()

    @pytest.mark.asyncio
    async def test_phase1_failure_raises_fatal(self):
        crawler = make_crawler()
        bm = MagicMock()
        bm.start = AsyncMock()
        bm.stop = AsyncMock()
        bm.acquire_context = AsyncMock(side_effect=RuntimeError("playwright kaboom"))

        with patch("app.crawl.crawlers.hkex_crawler.BrowserManager", return_value=bm):
            with pytest.raises(CrawlFatalException, match="Phase 1"):
                await crawler.run()

        bm.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_search_without_counter_or_no_matches_marker_raises_fatal(self):
        page = _make_fake_page(pagination_states=[], rows=[])
        page.wait_for_selector = AsyncMock(side_effect=TimeoutError("Timeout 15000ms exceeded"))
        bm = _make_fake_browser_manager(page)
        crawler = make_crawler()

        with patch("app.crawl.crawlers.hkex_crawler.BrowserManager", return_value=bm):
            with pytest.raises(CrawlFatalException):
                await crawler.run()

        bm.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_search_with_no_matches_returns_empty_result(self):
        page = _make_fake_page(pagination_states=[], rows=[], no_matches=True)
        bm = _make_fake_browser_manager(page)
        pc = make_page_crawler()
        crawler = make_crawler(page_crawler=pc)

        with patch("app.crawl.crawlers.hkex_crawler.BrowserManager", return_value=bm):
            result = await crawler.run()

        assert result.successes == []
        assert result.failures == []
        pc.fetch.assert_not_called()
        bm.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_full_run_happy_path(self):
        row = _make_fake_row(
            pdf_href="/listedco/test.pdf",
            headline="Title",
            release="02/04/2026 22:59",
            stock="00700",
        )
        page = _make_fake_page(
            pagination_states=["Showing 1 of 1 records"], rows=[row]
        )
        bm = _make_fake_browser_manager(page)

        pc = make_page_crawler()
        pc.fetch.return_value = MagicMock(content=b"%PDF")
        crawler = make_crawler(page_crawler=pc)

        with (
            patch("app.crawl.crawlers.hkex_crawler.BrowserManager", return_value=bm),
            patch(
                "app.crawl.crawlers.hkex_crawler.parse_pdf",
                new=AsyncMock(return_value="body content"),
            ),
        ):
            result = await crawler.run()

        assert len(result.successes) == 1
        assert result.successes[0].body == "body content"
        bm.start.assert_called_once()
        bm.stop.assert_called_once()
