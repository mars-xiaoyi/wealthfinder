import time
from datetime import UTC, datetime
from unittest.mock import MagicMock

import feedparser
import pytest

from app.crawl.fetchers import feed_fetcher
from app.crawl.fetchers.feed_fetcher import FeedEntry

FEED_URL = "https://news.example.com/rss/finance.xml"


def _make_feed(entries, bozo=False) -> feedparser.FeedParserDict:
    return feedparser.FeedParserDict(
        bozo=bozo,
        bozo_exception=ValueError("mismatched tag") if bozo else None,
        entries=[feedparser.FeedParserDict(entry) for entry in entries],
    )


def _patch_parse(monkeypatch, feed) -> MagicMock:
    parse = MagicMock(return_value=feed)
    monkeypatch.setattr(feed_fetcher.feedparser, "parse", parse)
    return parse


async def fetch_rss_success(monkeypatch):
    """Titles, links and descriptions are trimmed, the published time is read as
    UTC, and a missing or blank description or published time is None."""
    parse = _patch_parse(
        monkeypatch,
        _make_feed(
            [
                {
                    "title": "  騰訊公布業績 \n",
                    "link": " https://news.example.com/a/1 ",
                    "published_parsed": time.struct_time(
                        (2026, 1, 15, 12, 30, 45, 3, 15, 0)
                    ),
                    "summary": "  盈利增長 \n",
                },
                {"title": "港交所公告", "link": "https://news.example.com/a/2"},
                {
                    "title": "恒指收市",
                    "link": "https://news.example.com/a/3",
                    "summary": "  \n ",
                },
            ]
        ),
    )

    entries = await feed_fetcher.fetch_rss(FEED_URL)

    assert entries == [
        FeedEntry(
            title="騰訊公布業績",
            url="https://news.example.com/a/1",
            published_at=datetime(2026, 1, 15, 12, 30, 45, tzinfo=UTC),
            description="盈利增長",
        ),
        FeedEntry(
            title="港交所公告",
            url="https://news.example.com/a/2",
            published_at=None,
            description=None,
        ),
        FeedEntry(
            title="恒指收市",
            url="https://news.example.com/a/3",
            published_at=None,
            description=None,
        ),
    ]
    parse.assert_called_once_with(FEED_URL)


async def fetch_rss_invalid_entry_skipped(monkeypatch):
    """Entries without a non-blank title and link are left out."""
    _patch_parse(
        monkeypatch,
        _make_feed(
            [
                {"title": "", "link": "https://news.example.com/a/1"},
                {"title": " \n ", "link": "https://news.example.com/a/2"},
                {"link": "https://news.example.com/a/3"},
                {"title": "港交所公告", "link": "  "},
                {"title": "港交所公告"},
                {"title": "恒指收市", "link": "https://news.example.com/a/4"},
            ]
        ),
    )

    entries = await feed_fetcher.fetch_rss(FEED_URL)

    assert entries == [
        FeedEntry(
            title="恒指收市",
            url="https://news.example.com/a/4",
            published_at=None,
            description=None,
        )
    ]


async def fetch_rss_malformed_with_entries(monkeypatch):
    """A feed that is malformed but still yields entries is used."""
    _patch_parse(
        monkeypatch,
        _make_feed(
            [{"title": "恒指收市", "link": "https://news.example.com/a/4"}],
            bozo=True,
        ),
    )

    entries = await feed_fetcher.fetch_rss(FEED_URL)

    assert entries == [
        FeedEntry(
            title="恒指收市",
            url="https://news.example.com/a/4",
            published_at=None,
            description=None,
        )
    ]


@pytest.mark.parametrize(
    "bozo",
    [
        pytest.param(True, id="malformed"),
        pytest.param(False, id="no_entries"),
    ],
)
async def fetch_rss_failure(monkeypatch, bozo):
    _patch_parse(monkeypatch, _make_feed([], bozo=bozo))

    with pytest.raises(feed_fetcher.FeedFetchException):
        await feed_fetcher.fetch_rss(FEED_URL)
