"""Shared fixtures for the live integration tests (opt-in via `-m live`)."""

from datetime import datetime
from typing import Any

import httpx
import pytest

from app.config import CrawlConfig, CrawlSourceConfig
from app.crawl.crawlers.base_crawler import CrawlResult, CrawlSuccessItem
from app.crawl.fetchers.page_crawler import PageCrawler

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


class StubDB:
    """A database with no crawl_error_log entries and no earlier raw_news, for
    the only two reads the crawlers make."""

    async def fetch_one(self, sql: str, *args: Any) -> dict | None:
        if "crawl_error_log" in sql:
            return {"exists": False}
        if "MAX(created_at)" in sql:
            return {"max_created_at": None}
        return None


@pytest.fixture
def stub_db() -> StubDB:
    return StubDB()


@pytest.fixture
def source_config() -> CrawlSourceConfig:
    return CrawlSourceConfig(
        max_concurrent=5,
        request_interval_min_ms=500,
        request_interval_max_ms=1000,
    )


@pytest.fixture
def crawl_config() -> CrawlConfig:
    return CrawlConfig(
        max_retry=3,
        retry_base_wait_ms=500,
        request_timeout_s=20,
        browser_navigation_timeout_ms=15000,
        crawl_sources={},
    )


@pytest.fixture
async def page_crawler(crawl_config):
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        yield PageCrawler(client=client, config=crawl_config)


def _assert_success_shape(item: CrawlSuccessItem, host: str) -> None:
    """Loose checks that survive normal changes in the source's content."""
    assert item.title.strip()
    assert len(item.body) >= 100
    assert host in item.source_url
    assert item.published_at is None or isinstance(item.published_at, datetime)


def _summarize(label: str, result: CrawlResult) -> None:
    """Prints the crawl's counts, its first success and its first failures, for
    reading a live run with -s."""
    print(
        f"\n[{label}] successes={len(result.successes)} failures={len(result.failures)}"
    )
    if result.successes:
        first = result.successes[0]
        body_preview = first.body[:80].replace("\n", " ")
        print(
            f"[{label}] first: {first.title[:60]!r} "
            f"@ {first.published_at} — {body_preview!r}..."
        )
    for failure in result.failures[:3]:
        print(f"[{label}] failure: {failure.error_code} {failure.source_url}")
