import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError, ServiceUnavailableError
from app.models.entity_event import EventTypeEnum
from app.models.event import EntitySource
from app.models.event_score import RuleScore
from app.models.score_cache_record import (
    ScoreCacheEventDetail,
    ScoreCacheLLMScoreDetail,
    ScoreCacheRecord,
    ScoreCacheScoreDetail,
)
from app.persistent import score_cache_store as score_cache_store_module
from app.persistent.score_cache_store import ScoreCacheStore
from app.score_cache import score_cache_reader as score_cache_reader_module
from app.score_cache.score_cache_reader import ScoreCacheReader

SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)
A = UUID("00000000-0000-0000-0000-00000000000a")
B = UUID("00000000-0000-0000-0000-00000000000b")
C = UUID("00000000-0000-0000-0000-00000000000c")


def _record(event_id: UUID) -> ScoreCacheRecord:
    return ScoreCacheRecord(
        event_id=event_id,
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=EventTypeEnum.EARNINGS,
        abs_final_score=6.2,
        base_rule_score=-5.1,
        first_seen_at=SEEN_AT,
        last_seen_at=SEEN_AT,
        event=ScoreCacheEventDetail(
            event_type_secondary=[EventTypeEnum.DIVIDEND],
            source_count=1,
            source_list=[EntitySource("HKEX", "https://example.com/1", SEEN_AT)],
            summary_short="業績勝預期",
            summary_full="季度盈利按年增長。",
            key_numbers=["盈利增長 12%"],
            aggregation_updated_at=SEEN_AT,
        ),
        score=ScoreCacheScoreDetail(
            stock_impact_score=-3.5,
            llm_fallback=False,
            rule_score_detail=RuleScore(
                event_type_score=9.0,
                source_authority_score=9.0,
                sentiment_strength_score=6.4,
                source_heat_score=5.0,
            ),
            llm_score_detail=ScoreCacheLLMScoreDetail(
                adjustment_reason="盈利勝預期", score_version="v1.2.0", scored_at=SEEN_AT
            ),
            stored_base_rule_score=7.3,
            direction=-1,
        ),
    )


def _stored_version(*event_ids: UUID) -> str:
    return json.dumps([_record(event_id).to_dict() for event_id in event_ids], ensure_ascii=False)


@pytest.fixture(autouse=True)
def reset_singleton(monkeypatch):
    monkeypatch.setattr(score_cache_reader_module, "_score_cache_reader", None)


@pytest.fixture(autouse=True)
def cache_store(monkeypatch):
    """A ScoreCacheStore whose version 7 holds A and B, and version 8 holds C."""
    store = AsyncMock(spec=ScoreCacheStore)
    store.read_cache_version.side_effect = lambda version: {
        7: _stored_version(A, B),
        8: _stored_version(C),
    }.get(version)
    monkeypatch.setattr(score_cache_store_module, "_score_cache_store", store)
    return store


async def hold_written_version_success(cache_store):
    """A version handed over by the build is served as is, without a read."""
    records = [_record(A), _record(B)]
    reader = ScoreCacheReader()
    reader.hold_written_version(7, records)

    assert await reader.get_records(7) is records
    cache_store.read_cache_version.assert_not_awaited()


async def get_records_read_once(cache_store):
    """A version not held is read and parsed once, then served from memory."""
    reader = ScoreCacheReader()

    first = await reader.get_records(7)
    second = await reader.get_records(7)

    assert first == [_record(A), _record(B)]
    assert second is first
    cache_store.read_cache_version.assert_awaited_once_with(7)


async def get_records_newer_version(cache_store):
    """A newer version than the one held replaces it."""
    reader = ScoreCacheReader()
    reader.hold_written_version(7, [_record(A), _record(B)])

    first = await reader.get_records(8)
    second = await reader.get_records(8)

    assert first == [_record(C)]
    assert second is first
    cache_store.read_cache_version.assert_awaited_once_with(8)


async def get_records_older_version(cache_store):
    """An older version than the one held is served, but the newer one stays held."""
    held = [_record(C)]
    reader = ScoreCacheReader()
    reader.hold_written_version(8, held)

    older = await reader.get_records(7)

    assert older == [_record(A), _record(B)]
    assert await reader.get_records(8) is held
    cache_store.read_cache_version.assert_awaited_once_with(7)


async def get_records_newer_version_held_during_read(cache_store):
    """A build holding a newer version while an older one is being read keeps the newer one."""
    held = [_record(C)]
    reader = ScoreCacheReader()

    async def _read_while_build_holds_newer(version: int) -> str:
        reader.hold_written_version(8, held)
        return _stored_version(A, B)

    cache_store.read_cache_version.side_effect = _read_while_build_holds_newer

    older = await reader.get_records(7)

    assert older == [_record(A), _record(B)]
    assert await reader.get_records(8) is held
    cache_store.read_cache_version.assert_awaited_once_with(7)


async def get_records_version_gone(cache_store):
    """A version no longer stored returns None, and the version held stays held."""
    held = [_record(C)]
    reader = ScoreCacheReader()
    reader.hold_written_version(8, held)

    assert await reader.get_records(9) is None
    assert await reader.get_records(8) is held
    cache_store.read_cache_version.assert_awaited_once_with(9)


@pytest.mark.parametrize(
    ("stored", "cause"),
    [
        pytest.param("[{", json.JSONDecodeError, id="not_json"),
        pytest.param('[{"event_id": "not-a-uuid"}]', ValueError, id="invalid_value"),
        pytest.param(
            '[{"event_id": "00000000-0000-0000-0000-00000000000a"}]', KeyError, id="missing_key"
        ),
        pytest.param("[1]", TypeError, id="not_a_record"),
        pytest.param('[{"event_id": 5}]', AttributeError, id="wrong_type"),
    ],
)
async def get_records_unparsable_version(cache_store, stored, cause):
    """A version that fails to parse isn't held: asking for it again reads and fails again."""
    cache_store.read_cache_version.side_effect = None
    cache_store.read_cache_version.return_value = stored
    reader = ScoreCacheReader()

    with pytest.raises(ParseError) as exc_info:
        await reader.get_records(7)
    with pytest.raises(ParseError):
        await reader.get_records(7)

    assert exc_info.value.error_code == "COMMON-6000"
    assert exc_info.value.category is ErrorCategory.SCORE_CACHE
    assert type(exc_info.value.__cause__) is cause
    assert cache_store.read_cache_version.await_count == 2


def get_score_cache_reader_not_initialized():
    with pytest.raises(ServiceUnavailableError):
        score_cache_reader_module.get_score_cache_reader()


def create_score_cache_reader_success():
    reader = score_cache_reader_module.create_score_cache_reader()

    assert score_cache_reader_module.get_score_cache_reader() is reader
