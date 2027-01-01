"""
Live integration test for HKEXCrawler.

WARNING: a run fetches every PDF HKEX released inside the window (typically
a hundred or more), so this can take multiple minutes. Only runs with
`pytest -m live`.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.crawl.crawlers.base_crawler import CrawlWindow
from app.crawl.crawlers.hkex_crawler import HKEXCrawler

from .conftest import assert_success_shape, summarize


@pytest.mark.live
@pytest.mark.asyncio
async def test_hkex_live_end_to_end(source_config, page_crawler, stub_db):
    """A past window spanning midnight: the evening's last filings and the next morning's."""
    hkt = timezone(timedelta(hours=8))
    window = CrawlWindow(
        start=datetime(2026, 4, 14, 22, 30, tzinfo=hkt),
        end=datetime(2026, 4, 15, 9, 0, tzinfo=hkt),
    )
    crawler = HKEXCrawler(
        source_config=source_config,
        page_crawler=page_crawler,
        db=stub_db,
        window=window,
    )

    result = await crawler.run()
    summarize("HKEX", result)

    assert len(result.successes) >= 1, "no HKEX filings crawled"
    first = result.successes[0]
    assert_success_shape(first, host_contains="hkexnews.hk")
    assert first.source_url.endswith(".pdf")
    assert first.extra_metadata and first.extra_metadata.get("stock_code"), (
        "HKEX successes must carry stock_code metadata"
    )
    released = [s.published_at for s in result.successes if s.published_at is not None]
    assert all(window.start <= published_at < window.end for published_at in released), (
        "every HKEX success must be released inside the window"
    )
    assert {published_at.astimezone(hkt).date() for published_at in released} == {
        date(2026, 4, 14),
        date(2026, 4, 15),
    }, "the window spans midnight, so successes must come from both dates"


@pytest.mark.live
@pytest.mark.asyncio
async def test_hkex_live_empty_window(source_config, page_crawler, stub_db):
    """A past window on a public holiday with no filings: a successful crawl with nothing to fetch."""
    hkt = timezone(timedelta(hours=8))
    window = CrawlWindow(
        start=datetime(2027, 1, 1, 0, 0, tzinfo=hkt),
        end=datetime(2027, 1, 1, 9, 0, tzinfo=hkt),
    )
    crawler = HKEXCrawler(
        source_config=source_config,
        page_crawler=page_crawler,
        db=stub_db,
        window=window,
    )

    result = await crawler.run()
    summarize("HKEX", result)

    assert result.successes == []
    assert result.failures == []
