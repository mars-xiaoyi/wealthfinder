import asyncio
import logging
import random
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from app.common.time_utils import HKT
from app.config import CrawlSourceConfig
from app.crawl.crawlers.base_crawler import (
    BaseCrawler,
    CrawlFailItem,
    CrawlResult,
    CrawlSuccessItem,
    CrawlWindow,
)
from app.crawl.fetchers.browser_manager import BrowserManager
from app.common.error_codes import CrawlErrorCode, DocumentParseErrorCode
from app.crawl.exceptions import CrawlBlockedException, CrawlFatalException, CrawlRateLimitedException
from app.crawl.fetchers.page_crawler import PageCrawler
from app.crawl.parsers.pdf_parser import PdfEncryptedException, PdfParseException, parse_pdf
from app.db.connection import DatabaseClient

logger = logging.getLogger(__name__)


HKEX_BASE_URL = "https://www1.hkexnews.hk"
HKEX_SEARCH_URL_TEMPLATE = (
    "https://www1.hkexnews.hk/search/titlesearch.xhtml"
    "?lang=EN&category=0&market=SEHK&searchType=0&stockId="
    "&from={from_date}&to={to_date}&title="
)

PAGINATION_SELECTOR = ".component-loadmore-leftPart__container"
# Shown in the counter's place when the search matches nothing.
NO_MATCHES_SELECTOR = ".result_norecords"
LOAD_MORE_SELECTOR = "a.component-loadmore__link"
ROW_SELECTOR = "table tbody tr"
PDF_LINK_SELECTOR = "td > div.doc-link > a[href$='.pdf']"
HEADLINE_SELECTOR = "td > div.headline"
RELEASE_TIME_SELECTOR = "td.release-time"
STOCK_CODE_SELECTOR = "td.stock-short-code"

MAX_LOAD_MORE_CLICKS = 30  # safety upper bound, ~3,000 rows; a full day needs ~14, a window between crawls 1-2


@dataclass
class HKEXAnnouncement:
    """One HKEXnews disclosure entry parsed from the filings table."""

    pdf_url: str
    title: str
    published_at: Optional[datetime]
    stock_codes: list[str]


class HKEXCrawler(BaseCrawler):
    """
    HKEX crawler — two phases:
    Phase 1: Sequential playwright LOAD MORE pagination on titlesearch.xhtml.
    Phase 2: Parallel PDF fetch via httpx + parsing.
    """

    def __init__(
        self,
        source_config: CrawlSourceConfig,
        page_crawler: PageCrawler,
        db: DatabaseClient,
        window: Optional[CrawlWindow] = None,
    ) -> None:
        super().__init__(source_config, page_crawler, db, window)

    # ------------------------------------------------------------------ run

    async def run(self) -> CrawlResult:
        if self.window is None:
            raise CrawlFatalException("HKEX crawl has no time window")
        window = self.window
        logger.info(
            "[hkex_crawler] Starting crawl for %s to %s",
            window.start.isoformat(),
            window.end.isoformat(),
        )

        result = CrawlResult()
        browser_manager = BrowserManager()
        await browser_manager.start()
        try:
            try:
                announcements = await self._collect_announcements(browser_manager, window)
            except CrawlFatalException:
                raise
            except Exception as exc:
                # Not logged here — crawl_service.py logs the escalated
                # CrawlFatalException with exc_info=exc, which surfaces this
                # exception's own traceback via chaining. Logging both here
                # and there would double-log the same failure.
                raise CrawlFatalException(
                    f"HKEX Phase 1 (playwright pagination) failed: {exc}"
                ) from exc
        finally:
            await browser_manager.stop()

        logger.info(
            "[hkex_crawler] Phase 1 collected %d announcements", len(announcements)
        )

        await self._fetch_pdfs(announcements, result)
        logger.info(
            "[hkex_crawler] Completed: %d successes, %d failures",
            len(result.successes),
            len(result.failures),
        )
        return result

    # --------------------------------------------------------- Phase 1

    async def _collect_announcements(
        self,
        browser_manager: BrowserManager,
        window: CrawlWindow,
    ) -> list[HKEXAnnouncement]:
        """The filings released inside the window, plus those whose release time is unreadable."""
        url = HKEX_SEARCH_URL_TEMPLATE.format(
            from_date=window.start.astimezone(HKT).strftime("%Y%m%d"),
            to_date=window.end.astimezone(HKT).strftime("%Y%m%d"),
        )
        # Release times are whole minutes, so the window is compared at minute precision too.
        start = window.start.replace(second=0, microsecond=0)
        end = window.end.replace(second=0, microsecond=0)
        nav_timeout_ms = self.page_crawler.config.browser_navigation_timeout_ms
        context = await browser_manager.acquire_context()
        try:
            page = await context.new_page()
            logger.info("[hkex_crawler] Loading search page %s", url)
            await page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
            await page.wait_for_selector(
                f"{PAGINATION_SELECTOR}, {NO_MATCHES_SELECTOR}", timeout=nav_timeout_ms
            )
            if await page.query_selector(NO_MATCHES_SELECTOR) is not None:
                logger.info("[hkex_crawler] Search matched no filings")
                return []

            for click_idx in range(MAX_LOAD_MORE_CLICKS):
                pagination_text = await page.text_content(PAGINATION_SELECTOR, timeout=nav_timeout_ms) or ""
                showing, total = self._parse_pagination_counts(pagination_text)
                logger.debug(
                    "[hkex_crawler] Pagination state: showing=%d total=%d", showing, total
                )
                if showing >= total:
                    logger.info("[hkex_crawler] All %d rows visible", total)
                    break
                # Rows are newest first, so the rest are all older than the window.
                oldest = await self._get_oldest_release_time(page)
                if oldest is not None and oldest < start:
                    logger.info(
                        "[hkex_crawler] Rows reach back past the window start at %d of %d",
                        showing,
                        total,
                    )
                    break
                logger.debug("[hkex_crawler] Clicking LOAD MORE (#%d)", click_idx + 1)
                await page.click(LOAD_MORE_SELECTOR, timeout=nav_timeout_ms)
                # LOAD MORE fires an XHR invisible to load/domcontentloaded events.
                # Poll the pagination counter until it advances past the pre-click
                # value — otherwise the next iteration reads stale text and re-clicks
                # a detached button mid-rerender, hanging until timeout.
                await page.wait_for_function(
                    """
                    ({selector, prev}) => {
                        const el = document.querySelector(selector);
                        if (!el) return false;
                        const m = (el.textContent || '').match(/(\\d+)\\D+(\\d+)/);
                        if (!m) return false;
                        return parseInt(m[1], 10) > prev;
                    }
                    """,
                    arg={"selector": PAGINATION_SELECTOR, "prev": showing},
                    timeout=nav_timeout_ms,
                )
            else:
                logger.warning(
                    "[hkex_crawler] Reached MAX_LOAD_MORE_CLICKS=%d without termination",
                    MAX_LOAD_MORE_CLICKS,
                )

            row_elements = await page.query_selector_all(ROW_SELECTOR)
            announcements: list[HKEXAnnouncement] = []
            drop_reasons: Counter[str] = Counter()
            for row in row_elements:
                parsed, reason = await self._extract_row(row)
                if parsed is None:
                    drop_reasons[reason] += 1
                elif parsed.published_at is not None and not (
                    start <= parsed.published_at < end
                ):
                    drop_reasons["outside_window"] += 1
                else:
                    announcements.append(parsed)
            logger.info(
                "[hkex_crawler] Phase 1 row buckets: total=%d parsed=%d drops=%s",
                len(row_elements),
                len(announcements),
                dict(drop_reasons),
            )
            return announcements
        finally:
            await browser_manager.release_context(context)

    async def _get_oldest_release_time(self, page) -> Optional[datetime]:
        """The last visible row's release time, or None if there is no row or it is unreadable."""
        rows = await page.query_selector_all(ROW_SELECTOR)
        if not rows:
            return None
        release_el = await rows[-1].query_selector(RELEASE_TIME_SELECTOR)
        release_raw = (await release_el.text_content() if release_el else "") or ""
        try:
            return self._parse_release_time(release_raw.strip())
        except ValueError:
            return None

    async def _extract_row(
        self, row
    ) -> tuple[Optional[HKEXAnnouncement], str]:
        """
        Returns (announcement | None, reason). Reason is one of:
        "ok", "no_pdf_link", "no_href". On a drop, logs the row's inner HTML
        at DEBUG so dropped rows can be spot-checked.
        """
        pdf_el = await row.query_selector(PDF_LINK_SELECTOR)
        if pdf_el is None:
            if logger.isEnabledFor(logging.DEBUG):
                try:
                    html = await row.inner_html()
                except Exception:
                    html = "<inner_html unavailable>"
                logger.debug(
                    "[hkex_crawler] Drop row (no_pdf_link); html[:200]=%s",
                    html[:200],
                )
            return None, "no_pdf_link"
        href = await pdf_el.get_attribute("href")
        if not href:
            if logger.isEnabledFor(logging.DEBUG):
                try:
                    html = await row.inner_html()
                except Exception:
                    html = "<inner_html unavailable>"
                logger.debug(
                    "[hkex_crawler] Drop row (no_href); html[:200]=%s",
                    html[:200],
                )
            return None, "no_href"
        pdf_url = href if href.startswith("http") else HKEX_BASE_URL + href

        headline_el = await row.query_selector(HEADLINE_SELECTOR)
        title = (await headline_el.text_content() if headline_el else "") or ""
        title = title.strip()

        release_el = await row.query_selector(RELEASE_TIME_SELECTOR)
        release_raw = (await release_el.text_content() if release_el else "") or ""
        try:
            published_at = self._parse_release_time(release_raw.strip())
        except ValueError:
            logger.warning(
                "[hkex_crawler] Failed to parse release time '%s' for %s",
                release_raw,
                pdf_url,
            )
            published_at = None

        stock_el = await row.query_selector(STOCK_CODE_SELECTOR)
        stock_raw = (await stock_el.text_content() if stock_el else "") or ""
        stock_codes = self._parse_stock_codes(stock_raw)

        return (
            HKEXAnnouncement(
                pdf_url=pdf_url,
                title=title,
                published_at=published_at,
                stock_codes=stock_codes,
            ),
            "ok",
        )

    # --------------------------------------------------------- Phase 2

    async def _fetch_pdfs(
        self, announcements: list[HKEXAnnouncement], result: CrawlResult
    ) -> None:
        if not announcements:
            return
        semaphore = asyncio.Semaphore(self.source_config.max_concurrent)

        async def worker(announcement: HKEXAnnouncement) -> None:
            if await self._is_url_in_error_log(announcement.pdf_url):
                logger.info(
                    "[hkex_crawler] Skipping URL in error log: %s", announcement.pdf_url
                )
                return
            async with semaphore:
                await self._fetch_one_pdf(announcement, result)

        await asyncio.gather(*(worker(a) for a in announcements))

    async def _fetch_one_pdf(
        self, announcement: HKEXAnnouncement, result: CrawlResult
    ) -> None:
        pdf_url = announcement.pdf_url
        max_retry = self.page_crawler.config.max_retry
        jitter_s = random.uniform(
            self.source_config.request_interval_min_ms / 1000,
            self.source_config.request_interval_max_ms / 1000,
        )
        await asyncio.sleep(jitter_s)
        try:
            response = await self.page_crawler.fetch(pdf_url)
        except CrawlRateLimitedException as exc:
            logger.log(exc.error_code.log_level, "[hkex_crawler] Rate limited %s: %s", pdf_url, exc)
            return
        except CrawlBlockedException as exc:
            logger.log(exc.error_code.log_level, "[hkex_crawler] Fetch failed %s: %s", pdf_url, exc)
            result.failures.append(
                CrawlFailItem(
                    source_url=pdf_url,
                    error_type=CrawlErrorCode.URL_GET_FAILED.error_type,
                    error_code=CrawlErrorCode.URL_GET_FAILED.error_code,
                    attempt_count=max_retry,
                )
            )
            return

        try:
            body = await parse_pdf(response.content)
        except PdfEncryptedException as exc:
            logger.log(exc.error_code.log_level, "[hkex_crawler] Encrypted PDF %s: %s", pdf_url, exc)
            result.failures.append(
                CrawlFailItem(
                    source_url=pdf_url,
                    error_type=DocumentParseErrorCode.PDF_ENCRYPTED.error_type,
                    error_code=DocumentParseErrorCode.PDF_ENCRYPTED.error_code,
                    attempt_count=1,
                )
            )
            return
        except PdfParseException as exc:
            logger.log(exc.error_code.log_level, "[hkex_crawler] PDF parse error %s: %s", pdf_url, exc)
            result.failures.append(
                CrawlFailItem(
                    source_url=pdf_url,
                    error_type=DocumentParseErrorCode.PDF_PARSE_ERROR.error_type,
                    error_code=DocumentParseErrorCode.PDF_PARSE_ERROR.error_code,
                    attempt_count=1,
                )
            )
            return
        except Exception as exc:
            logger.log(
                DocumentParseErrorCode.PARSE_ERROR.log_level,
                "[hkex_crawler] Unexpected PDF parse failure %s",
                pdf_url,
                exc_info=True,
            )
            result.failures.append(
                CrawlFailItem(
                    source_url=pdf_url,
                    error_type=DocumentParseErrorCode.PARSE_ERROR.error_type,
                    error_code=DocumentParseErrorCode.PARSE_ERROR.error_code,
                    attempt_count=1,
                )
            )
            return

        if not body or not body.strip():
            logger.warning("[hkex_crawler] Empty PDF body for %s — skipping", pdf_url)
            return

        result.successes.append(
            CrawlSuccessItem(
                title=announcement.title,
                body=body.strip(),
                source_url=pdf_url,
                published_at=announcement.published_at,
                extra_metadata={"stock_code": announcement.stock_codes},
            )
        )

    # --------------------------------------------------------- helpers

    _RELEASE_TIME_PATTERN = re.compile(r"(\d{2}/\d{2}/\d{4} \d{2}:\d{2})")

    @classmethod
    def _parse_release_time(cls, raw: str) -> datetime:
        """
        Parse 'DD/MM/YYYY HH:mm' (HKT) → UTC datetime. The cell text may be
        wrapped in a label prefix like 'Release Time: 14/04/2026 22:52' on
        live pages, so we regex-extract the datetime substring first.
        Raises ValueError if no timestamp pattern is found.
        """
        match = cls._RELEASE_TIME_PATTERN.search(raw)
        if match is None:
            raise ValueError(f"No timestamp pattern in {raw!r}")
        hkt = datetime.strptime(match.group(1), "%d/%m/%Y %H:%M")
        # HKT is UTC+8; convert to UTC
        utc = hkt.replace(tzinfo=HKT).astimezone(timezone.utc)
        return utc

    @staticmethod
    def _parse_pagination_counts(text: str) -> tuple[int, int]:
        """
        Extract (showing, total) from a label like 'Showing 1471 of 1471 records'.
        Raises ValueError if the regex does not match.
        """
        match = re.search(r"(\d+)\D+(\d+)", text)
        if match is None:
            raise ValueError(f"Cannot parse pagination text: {text!r}")
        return int(match.group(1)), int(match.group(2))

    @staticmethod
    def _parse_stock_codes(raw: str) -> list[str]:
        """
        Split a stock-code cell into a list of codes. Cells may contain a single
        code, comma-separated codes, or whitespace-separated codes. Empty input
        returns [].
        """
        if not raw:
            return []
        tokens = re.split(r"[\s,]+", raw.strip())
        return [t for t in tokens if t]
