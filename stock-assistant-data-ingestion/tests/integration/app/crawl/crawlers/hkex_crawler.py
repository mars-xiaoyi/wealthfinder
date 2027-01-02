from datetime import date, datetime, timedelta, timezone

import pytest

from app.crawl.crawlers import hkex_crawler
from app.crawl.crawlers.base_crawler import CrawlResult, CrawlWindow
from tests.integration.conftest import _assert_success_shape, _summarize

pytestmark = [pytest.mark.live]

HKT = timezone(timedelta(hours=8))


async def hkex_crawler_run_success(source_config, page_crawler, stub_db):
    """A past window spanning midnight gives filings from both dates, all
    released inside the window, the first with its stock codes. The run fetches
    every PDF released inside the window, so it can take several minutes."""
    window = CrawlWindow(
        start=datetime(2026, 4, 14, 22, 30, tzinfo=HKT),
        end=datetime(2026, 4, 15, 9, 0, tzinfo=HKT),
    )
    crawler = hkex_crawler.HKEXCrawler(
        source_config=source_config,
        page_crawler=page_crawler,
        db=stub_db,
        window=window,
    )

    result = await crawler.run()
    _summarize("HKEX", result)

    assert len(result.successes) >= 1
    first = result.successes[0]
    _assert_success_shape(first, "hkexnews.hk")
    assert first.source_url.endswith(".pdf")
    assert first.extra_metadata["stock_code"]
    released = [s.published_at for s in result.successes if s.published_at is not None]
    assert all(window.start <= published_at < window.end for published_at in released)
    assert {published_at.astimezone(HKT).date() for published_at in released} == {
        date(2026, 4, 14),
        date(2026, 4, 15),
    }


async def hkex_crawler_run_no_filings(source_config, page_crawler, stub_db):
    """A past window on a public holiday with no filings gives an empty result."""
    window = CrawlWindow(
        start=datetime(2027, 1, 1, 0, 0, tzinfo=HKT),
        end=datetime(2027, 1, 1, 9, 0, tzinfo=HKT),
    )
    crawler = hkex_crawler.HKEXCrawler(
        source_config=source_config,
        page_crawler=page_crawler,
        db=stub_db,
        window=window,
    )

    result = await crawler.run()
    _summarize("HKEX", result)

    assert result == CrawlResult()
