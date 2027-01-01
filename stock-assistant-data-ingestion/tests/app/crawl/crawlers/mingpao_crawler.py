from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import CrawlSourceConfig
from app.crawl.crawlers import mingpao_crawler
from app.crawl.crawlers.base_crawler import CrawlResult, CrawlSuccessItem
from app.crawl.exceptions import CrawlFatalException
from app.crawl.fetchers.feed_fetcher import FeedEntry, FeedFetchException

RSS_URL = "https://news.mingpao.com/rss/pns/s00004.xml"
ERROR_LOG_SQL = "SELECT EXISTS(SELECT 1 FROM crawl_error_log WHERE url = $1) AS exists"
LOGGED_URL = "https://news.mingpao.com/pns/a/3"


@pytest.fixture
def db():
    """A db whose crawl_error_log holds only LOGGED_URL."""
    client = MagicMock()
    client.fetch_one = AsyncMock(
        side_effect=lambda sql, url: {"exists": url == LOGGED_URL}
    )
    return client


def _make_crawler(db) -> mingpao_crawler.MingPaoCrawler:
    return mingpao_crawler.MingPaoCrawler(
        CrawlSourceConfig(3, 500, 1000), MagicMock(), db
    )


def _patch_fetch_rss(monkeypatch, entries=None, error=None) -> AsyncMock:
    fetch_rss = AsyncMock(return_value=entries, side_effect=error)
    monkeypatch.setattr(mingpao_crawler, "fetch_rss", fetch_rss)
    return fetch_rss


async def mingpao_crawler_run_success(monkeypatch, db):
    """Each RSS entry becomes a success with its trimmed description as the body."""
    fetch_rss = _patch_fetch_rss(
        monkeypatch,
        entries=[
            FeedEntry(
                title="港股收市",
                url="https://news.mingpao.com/pns/a/1",
                published_at=datetime(2026, 4, 6, 1, 0, tzinfo=UTC),
                description="  恒指今日收市上升二百點。\n",
            ),
            FeedEntry(
                title="騰訊公布業績",
                url="https://news.mingpao.com/pns/a/2",
                published_at=None,
                description="騰訊全年盈利增長。",
            ),
        ],
    )

    result = await _make_crawler(db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="港股收市",
                body="恒指今日收市上升二百點。",
                source_url="https://news.mingpao.com/pns/a/1",
                published_at=datetime(2026, 4, 6, 1, 0, tzinfo=UTC),
            ),
            CrawlSuccessItem(
                title="騰訊公布業績",
                body="騰訊全年盈利增長。",
                source_url="https://news.mingpao.com/pns/a/2",
                published_at=None,
            ),
        ]
    )
    fetch_rss.assert_awaited_once_with(RSS_URL)
    assert db.fetch_one.await_args_list == [
        mock.call(ERROR_LOG_SQL, "https://news.mingpao.com/pns/a/1"),
        mock.call(ERROR_LOG_SQL, "https://news.mingpao.com/pns/a/2"),
    ]


@pytest.mark.parametrize(
    "url, description",
    [
        pytest.param(LOGGED_URL, "恒指今日收市上升二百點。", id="in_error_log"),
        pytest.param("https://news.mingpao.com/pns/a/4", None, id="no_description"),
        pytest.param("https://news.mingpao.com/pns/a/4", "", id="empty_description"),
        pytest.param(
            "https://news.mingpao.com/pns/a/4", "  \n ", id="blank_description"
        ),
    ],
)
async def mingpao_crawler_run_entry_skipped(monkeypatch, db, url, description):
    """An entry already in crawl_error_log or without a description is left out,
    without being recorded as a failure; the other entries are still crawled."""
    _patch_fetch_rss(
        monkeypatch,
        entries=[
            FeedEntry(
                title="港股收市",
                url=url,
                published_at=None,
                description=description,
            ),
            FeedEntry(
                title="騰訊公布業績",
                url="https://news.mingpao.com/pns/a/2",
                published_at=None,
                description="騰訊全年盈利增長。",
            ),
        ],
    )

    result = await _make_crawler(db).run()

    assert result == CrawlResult(
        successes=[
            CrawlSuccessItem(
                title="騰訊公布業績",
                body="騰訊全年盈利增長。",
                source_url="https://news.mingpao.com/pns/a/2",
                published_at=None,
            )
        ]
    )


async def mingpao_crawler_run_rss_failed(monkeypatch, db):
    error = FeedFetchException("RSS feed returned no entries")
    _patch_fetch_rss(monkeypatch, error=error)

    with pytest.raises(CrawlFatalException) as excinfo:
        await _make_crawler(db).run()

    assert excinfo.value.__cause__ is error
    db.fetch_one.assert_not_awaited()
