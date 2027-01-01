from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from app.config import CrawlConfig, CrawlSourceConfig
from app.crawl import crawl_service
from app.crawl.crawlers.aastocks_crawler import AAStocksCrawler
from app.crawl.crawlers.base_crawler import (
    CrawlFailItem,
    CrawlResult,
    CrawlSuccessItem,
    CrawlWindow,
)
from app.crawl.crawlers.hkex_crawler import HKEXCrawler
from app.crawl.crawlers.mingpao_crawler import MingPaoCrawler
from app.crawl.crawlers.yahoo_hk_crawler import YahooHKCrawler
from app.crawl.exceptions import CrawlFatalException
from app.crawl.source_name import CrawlSourceName
from app.db.exceptions import DatabaseError, UniqueConstraintError

FIRST_ID = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
SECOND_ID = UUID("7c9e6679-7425-40de-944b-e07fc1f90ae7")
THIRD_ID = UUID("16fd2706-8baf-433b-82eb-8c7fada847da")
INSERT_RAW_NEWS_SQL = """
INSERT INTO raw_news (
    raw_id, source_name, source_url, title, body,
    published_at, created_at, raw_hash, extra_metadata
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
ON CONFLICT (source_url) DO NOTHING
RETURNING raw_id
"""
INSERT_CRAWL_ERROR_LOG_SQL = """
INSERT INTO crawl_error_log (
    error_id, execution_id, source_name, url,
    error_type, error_code, attempt_count, created_at
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
"""
# Deliberately not in normal form (fullwidth digits, a double space), so storing
# a normalised body instead of the raw one is caught.
BODY = "本公司公布截至２０２５年十二月三十一日止年度之業績。  詳情請參閱公告。"
COMPLETED_SUCCESS = {"execution_id": "exec-1", "status": "SUCCESS"}
# sha256 of "騰訊公布 2025年業績", the normalised form of NORMALISED_TITLE.
NORMALISED_HASH = "f744bec6f7bb03726fb622f966ea7145fddabc86af2038275c0ee65197096a15"
NORMALISED_TITLE = " 騰訊公布\n\n２０２５年業績 "
# sha256 of "騰訊公布業績" and of "港交所公告".
FIRST_HASH = "a39acf8390bd0ec13981fbe27b55d2e7771e44a1b7b5fa0e8e47993cc98a1977"
SECOND_HASH = "90044206da1859bbf0c0654951a1b9c9690d9f94e7497e6173e6113a2d735112"


@pytest.fixture(autouse=True)
def ids(monkeypatch):
    """Generated ids come out as FIRST_ID, SECOND_ID, THIRD_ID in order."""
    monkeypatch.setattr(
        crawl_service, "uuid4", mock.Mock(side_effect=[FIRST_ID, SECOND_ID, THIRD_ID])
    )


@pytest.fixture
def db():
    client = MagicMock()
    client.execute = AsyncMock()
    client.execute_returning = AsyncMock(return_value=MagicMock())
    return client


@pytest.fixture
def stream_client():
    client = MagicMock()
    client.publish = AsyncMock()
    return client


@pytest.fixture
def page_crawler():
    return MagicMock()


@pytest.fixture
def service(db, stream_client, page_crawler) -> crawl_service.CrawlService:
    config = CrawlConfig(
        max_retry=3,
        retry_base_wait_ms=500,
        request_timeout_s=10,
        browser_navigation_timeout_ms=15000,
        crawl_sources={
            "HKEX": CrawlSourceConfig(5, 500, 1000),
            "MINGPAO": CrawlSourceConfig(3, 600, 1100),
            "AASTOCKS": CrawlSourceConfig(2, 700, 1200),
            "YAHOO_HK": CrawlSourceConfig(1, 800, 1300),
        },
    )
    return crawl_service.CrawlService(db, stream_client, page_crawler, config)


def _patch_run(monkeypatch, crawler_cls, outcome) -> list:
    """Replace crawler_cls.run with one that returns (or raises) outcome; the list
    returned collects each crawler instance run was called on."""
    ran = []

    async def run(self):
        ran.append(self)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(crawler_cls, "run", run)
    return ran


def _make_success(
    title, url, published_at=None, extra_metadata=None
) -> CrawlSuccessItem:
    return CrawlSuccessItem(
        title=title,
        body=BODY,
        source_url=url,
        published_at=published_at,
        extra_metadata=extra_metadata,
    )


def _assert_raw_news_inserts(db, expected, before):
    """db.execute_returning inserted each expected (raw_id, title, url,
    published_at, raw_hash, extra_metadata) row in order, with created_at
    between before and now."""
    calls = db.execute_returning.await_args_list
    assert len(calls) == len(expected)
    for call, (raw_id, title, url, published_at, raw_hash, extra) in zip(
        calls, expected
    ):
        args = list(call.args)
        created_at = args.pop(7)
        assert args == [
            INSERT_RAW_NEWS_SQL,
            raw_id,
            "HKEX",
            url,
            title,
            BODY,
            published_at,
            raw_hash,
            extra,
        ]
        assert before <= created_at <= datetime.now(UTC)
        assert call.kwargs == {}


def _assert_crawl_error_inserts(db, expected, before):
    """db.execute inserted a crawl_error_log row for each expected (error_id, url)
    in order, for a CRAWL / SADI-6101 failure after 3 attempts, with created_at
    between before and now."""
    calls = db.execute.await_args_list
    assert len(calls) == len(expected)
    for call, (error_id, url) in zip(calls, expected):
        args = list(call.args)
        created_at = args.pop()
        assert args == [
            INSERT_CRAWL_ERROR_LOG_SQL,
            error_id,
            "exec-1",
            "HKEX",
            url,
            "CRAWL",
            "SADI-6101",
            3,
        ]
        assert before <= created_at <= datetime.now(UTC)
        assert call.kwargs == {}


def _make_two_successes() -> list[CrawlSuccessItem]:
    return [
        _make_success("騰訊公布業績", "https://www.hkexnews.hk/a/1.pdf"),
        _make_success("港交所公告", "https://www.hkexnews.hk/a/2.pdf"),
    ]


async def crawl_service_execute_success(
    monkeypatch, service, db, stream_client, page_crawler
):
    """Failures go to crawl_error_log, successes to raw_news with the hash of the
    normalised title and a raw_news_inserted signal each, then crawl_completed
    SUCCESS is published."""
    window = CrawlWindow(
        start=datetime(2026, 4, 14, 14, 0, tzinfo=UTC),
        end=datetime(2026, 4, 15, 1, 0, tzinfo=UTC),
    )
    ran = _patch_run(
        monkeypatch,
        HKEXCrawler,
        CrawlResult(
            successes=[
                _make_success(
                    NORMALISED_TITLE,
                    "https://www.hkexnews.hk/a/1.pdf",
                    published_at=datetime(2026, 4, 14, 16, 30, tzinfo=UTC),
                    extra_metadata={"stock_code": ["00700", "00388"]},
                ),
                _make_success("港交所公告", "https://www.hkexnews.hk/a/2.pdf"),
            ],
            failures=[
                CrawlFailItem(
                    source_url="https://www.hkexnews.hk/a/3.pdf",
                    error_type="CRAWL",
                    error_code="SADI-6101",
                    attempt_count=3,
                )
            ],
        ),
    )
    before = datetime.now(UTC)

    await service.execute("exec-1", CrawlSourceName.HKEX, window)

    [crawler] = ran
    assert type(crawler) is HKEXCrawler
    assert crawler.source_config == CrawlSourceConfig(5, 500, 1000)
    assert crawler.page_crawler is page_crawler
    assert crawler.db is db
    assert crawler.window == window
    _assert_crawl_error_inserts(
        db, [(FIRST_ID, "https://www.hkexnews.hk/a/3.pdf")], before
    )
    _assert_raw_news_inserts(
        db,
        [
            (
                SECOND_ID,
                NORMALISED_TITLE,
                "https://www.hkexnews.hk/a/1.pdf",
                datetime(2026, 4, 14, 16, 30, tzinfo=UTC),
                NORMALISED_HASH,
                '{"stock_code": ["00700", "00388"]}',
            ),
            (
                THIRD_ID,
                "港交所公告",
                "https://www.hkexnews.hk/a/2.pdf",
                None,
                SECOND_HASH,
                None,
            ),
        ],
        before,
    )
    assert stream_client.publish.await_args_list == [
        mock.call("stream:raw_news_inserted", {"raw_id": str(SECOND_ID)}),
        mock.call("stream:raw_news_inserted", {"raw_id": str(THIRD_ID)}),
        mock.call("stream:crawl_completed", COMPLETED_SUCCESS),
    ]


@pytest.mark.parametrize(
    "source_name, crawler_cls, source_config",
    [
        pytest.param(
            CrawlSourceName.HKEX,
            HKEXCrawler,
            CrawlSourceConfig(5, 500, 1000),
            id="hkex",
        ),
        pytest.param(
            CrawlSourceName.MINGPAO,
            MingPaoCrawler,
            CrawlSourceConfig(3, 600, 1100),
            id="mingpao",
        ),
        pytest.param(
            CrawlSourceName.AASTOCKS,
            AAStocksCrawler,
            CrawlSourceConfig(2, 700, 1200),
            id="aastocks",
        ),
        pytest.param(
            CrawlSourceName.YAHOO_HK,
            YahooHKCrawler,
            CrawlSourceConfig(1, 800, 1300),
            id="yahoo_hk",
        ),
    ],
)
async def crawl_service_execute_no_records(
    monkeypatch, service, db, stream_client, source_name, crawler_cls, source_config
):
    """Each source runs its own crawler with its own config; a crawl that finds
    nothing still publishes crawl_completed SUCCESS."""
    ran = _patch_run(monkeypatch, crawler_cls, CrawlResult())

    await service.execute("exec-1", source_name, None)

    [crawler] = ran
    assert type(crawler) is crawler_cls
    assert crawler.source_config == source_config
    assert crawler.window is None
    db.execute.assert_not_awaited()
    db.execute_returning.assert_not_awaited()
    assert stream_client.publish.await_args_list == [
        mock.call("stream:crawl_completed", COMPLETED_SUCCESS)
    ]


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(
            UniqueConstraintError("uq_raw_news_raw_hash"), id="duplicate_hash"
        ),
        pytest.param(None, id="duplicate_source_url"),
        pytest.param(DatabaseError("insert failed"), id="insert_failed"),
    ],
)
async def crawl_service_execute_record_skipped(
    monkeypatch, service, db, stream_client, outcome
):
    """A record that is not written gets no raw_news_inserted signal; the next
    record is still written and the crawl still succeeds."""
    _patch_run(monkeypatch, HKEXCrawler, CrawlResult(successes=_make_two_successes()))
    db.execute_returning.side_effect = [outcome, MagicMock()]
    before = datetime.now(UTC)

    await service.execute("exec-1", CrawlSourceName.HKEX, None)

    _assert_raw_news_inserts(
        db,
        [
            (
                FIRST_ID,
                "騰訊公布業績",
                "https://www.hkexnews.hk/a/1.pdf",
                None,
                FIRST_HASH,
                None,
            ),
            (
                SECOND_ID,
                "港交所公告",
                "https://www.hkexnews.hk/a/2.pdf",
                None,
                SECOND_HASH,
                None,
            ),
        ],
        before,
    )
    assert stream_client.publish.await_args_list == [
        mock.call("stream:raw_news_inserted", {"raw_id": str(SECOND_ID)}),
        mock.call("stream:crawl_completed", COMPLETED_SUCCESS),
    ]


async def crawl_service_execute_hash_failed(monkeypatch, service, db, stream_client):
    """A record whose hash cannot be computed is skipped without being written."""
    _patch_run(monkeypatch, HKEXCrawler, CrawlResult(successes=_make_two_successes()))
    monkeypatch.setattr(
        crawl_service,
        "compute_hash",
        mock.Mock(side_effect=[ValueError("bad title"), SECOND_HASH]),
    )
    before = datetime.now(UTC)

    await service.execute("exec-1", CrawlSourceName.HKEX, None)

    _assert_raw_news_inserts(
        db,
        [
            (
                SECOND_ID,
                "港交所公告",
                "https://www.hkexnews.hk/a/2.pdf",
                None,
                SECOND_HASH,
                None,
            )
        ],
        before,
    )
    assert stream_client.publish.await_args_list == [
        mock.call("stream:raw_news_inserted", {"raw_id": str(SECOND_ID)}),
        mock.call("stream:crawl_completed", COMPLETED_SUCCESS),
    ]


async def crawl_service_execute_inserted_publish_failed(
    monkeypatch, service, db, stream_client
):
    """A failed raw_news_inserted publish does not stop the next record or the
    crawl_completed signal."""
    _patch_run(monkeypatch, HKEXCrawler, CrawlResult(successes=_make_two_successes()))
    stream_client.publish.side_effect = [ConnectionError("redis down"), None, None]
    before = datetime.now(UTC)

    await service.execute("exec-1", CrawlSourceName.HKEX, None)

    _assert_raw_news_inserts(
        db,
        [
            (
                FIRST_ID,
                "騰訊公布業績",
                "https://www.hkexnews.hk/a/1.pdf",
                None,
                FIRST_HASH,
                None,
            ),
            (
                SECOND_ID,
                "港交所公告",
                "https://www.hkexnews.hk/a/2.pdf",
                None,
                SECOND_HASH,
                None,
            ),
        ],
        before,
    )
    assert stream_client.publish.await_args_list == [
        mock.call("stream:raw_news_inserted", {"raw_id": str(FIRST_ID)}),
        mock.call("stream:raw_news_inserted", {"raw_id": str(SECOND_ID)}),
        mock.call("stream:crawl_completed", COMPLETED_SUCCESS),
    ]


async def crawl_service_execute_error_log_failed(
    monkeypatch, service, db, stream_client
):
    """A failed crawl_error_log insert does not stop the next failure, the
    successes or the crawl_completed signal."""
    failures = [
        CrawlFailItem(
            source_url=f"https://www.hkexnews.hk/a/{n}.pdf",
            error_type="CRAWL",
            error_code="SADI-6101",
            attempt_count=3,
        )
        for n in (3, 4)
    ]
    _patch_run(
        monkeypatch,
        HKEXCrawler,
        CrawlResult(
            successes=[
                _make_success("騰訊公布業績", "https://www.hkexnews.hk/a/1.pdf")
            ],
            failures=failures,
        ),
    )
    db.execute.side_effect = [DatabaseError("insert failed"), None]
    before = datetime.now(UTC)

    await service.execute("exec-1", CrawlSourceName.HKEX, None)

    _assert_crawl_error_inserts(
        db,
        [
            (FIRST_ID, "https://www.hkexnews.hk/a/3.pdf"),
            (SECOND_ID, "https://www.hkexnews.hk/a/4.pdf"),
        ],
        before,
    )
    _assert_raw_news_inserts(
        db,
        [
            (
                THIRD_ID,
                "騰訊公布業績",
                "https://www.hkexnews.hk/a/1.pdf",
                None,
                FIRST_HASH,
                None,
            )
        ],
        before,
    )
    assert stream_client.publish.await_args_list == [
        mock.call("stream:raw_news_inserted", {"raw_id": str(THIRD_ID)}),
        mock.call("stream:crawl_completed", COMPLETED_SUCCESS),
    ]


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(CrawlFatalException("RSS feed unreachable"), id="fatal"),
        pytest.param(RuntimeError("unexpected"), id="unexpected"),
    ],
)
async def crawl_service_execute_crawl_failed(
    monkeypatch, service, db, stream_client, error
):
    """A crawler that raises gets crawl_completed FAILED with the error as detail,
    and nothing is written."""
    _patch_run(monkeypatch, MingPaoCrawler, error)

    await service.execute("exec-1", CrawlSourceName.MINGPAO, None)

    db.execute.assert_not_awaited()
    db.execute_returning.assert_not_awaited()
    stream_client.publish.assert_awaited_once_with(
        "stream:crawl_completed",
        {"execution_id": "exec-1", "status": "FAILED", "error_detail": str(error)},
    )


async def crawl_service_execute_completed_publish_failed(
    monkeypatch, service, stream_client
):
    """When the SUCCESS signal cannot be published a FAILED one is tried, and
    execute still returns normally when that fails too."""
    _patch_run(monkeypatch, HKEXCrawler, CrawlResult())
    error = ConnectionError("redis down")
    stream_client.publish.side_effect = error

    await service.execute("exec-1", CrawlSourceName.HKEX, None)

    assert stream_client.publish.await_args_list == [
        mock.call("stream:crawl_completed", COMPLETED_SUCCESS),
        mock.call(
            "stream:crawl_completed",
            {"execution_id": "exec-1", "status": "FAILED", "error_detail": str(error)},
        ),
    ]
