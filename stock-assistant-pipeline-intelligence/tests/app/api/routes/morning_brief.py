import json
import logging
from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from app.api import main as api_main
from app.api.routes import morning_brief
from app.api.schemas import (
    ErrorResponse,
    EventDetail,
    LLMScoreDetail,
    MorningBriefResponse,
    RuleScoreDetail,
    ScoreDetail,
    ScoredEventRecord,
    SourceListEntry,
)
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
from app.persistent.score_cache_store import ScoreCachePointer, ScoreCacheStore
from app.score_cache import score_cache_reader as score_cache_reader_module
from app.score_cache.score_cache_reader import ScoreCacheReader

LAST_UPDATED = datetime(2026, 9, 8, 3, 0, 5, tzinfo=UTC)
FIRST_SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)
LAST_SEEN_AT = datetime(2026, 9, 8, 3, 0, tzinfo=UTC)
AGGREGATION_UPDATED_AT = datetime(2026, 9, 8, 3, 0, 1, tzinfo=UTC)
SCORED_AT = datetime(2026, 9, 8, 3, 0, 4, tzinfo=UTC)

# The stored version, in its ranking order: A is the best Event, E the worst.
A = UUID("00000000-0000-0000-0000-00000000000a")
B = UUID("00000000-0000-0000-0000-00000000000b")
C = UUID("00000000-0000-0000-0000-00000000000c")
D = UUID("00000000-0000-0000-0000-00000000000d")
E = UUID("00000000-0000-0000-0000-00000000000e")
STOCK_CODES = {A: "00005", B: "00700", C: "00700", D: "09988", E: "03690"}
ABS_FINAL_SCORES = {A: 9.5, B: 8.0, C: 7.6, D: 7.4, E: 6.0}


def _cached_record(event_id: UUID) -> ScoreCacheRecord:
    return ScoreCacheRecord(
        event_id=event_id,
        exchange="HKEX",
        stock_code=STOCK_CODES[event_id],
        event_type_primary=EventTypeEnum.EARNINGS,
        abs_final_score=ABS_FINAL_SCORES[event_id],
        base_rule_score=-6.4,
        first_seen_at=FIRST_SEEN_AT,
        last_seen_at=LAST_SEEN_AT,
        event=ScoreCacheEventDetail(
            event_type_secondary=[EventTypeEnum.DIVIDEND],
            source_count=1,
            source_list=[EntitySource("HKEX", "https://example.com/1", FIRST_SEEN_AT)],
            summary_short="業績勝預期",
            summary_full="季度盈利按年增長。",
            key_numbers=["盈利增長 12%"],
            aggregation_updated_at=AGGREGATION_UPDATED_AT,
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
                adjustment_reason="盈利勝預期", score_version="v1.2.0", scored_at=SCORED_AT
            ),
            stored_base_rule_score=7.3,
            direction=-1,
        ),
    )


def _stored_version(*event_ids: UUID) -> str:
    return json.dumps([_cached_record(event_id).to_dict() for event_id in event_ids])


def _stored_record(**event_values: object) -> str:
    """A stored version holding B, with event_values replacing values of its event detail."""
    values = _cached_record(B).to_dict()
    assert isinstance(values["event"], dict)
    values["event"].update(event_values)
    return json.dumps([values])


def _served_event(event_id: UUID) -> ScoredEventRecord:
    """The response entry for a cached record: its display fields, none of its internal ones."""
    return ScoredEventRecord(
        event_id=event_id,
        exchange="HKEX",
        stock_code=STOCK_CODES[event_id],
        event_type_primary=EventTypeEnum.EARNINGS,
        abs_final_score=ABS_FINAL_SCORES[event_id],
        base_rule_score=-6.4,
        first_seen_at=FIRST_SEEN_AT,
        last_seen_at=LAST_SEEN_AT,
        event=EventDetail(
            event_type_secondary=[EventTypeEnum.DIVIDEND],
            source_count=1,
            source_list=[
                SourceListEntry(
                    source_name="HKEX", url="https://example.com/1", published_at=FIRST_SEEN_AT
                )
            ],
            summary_short="業績勝預期",
            summary_full="季度盈利按年增長。",
            key_numbers=["盈利增長 12%"],
        ),
        score=ScoreDetail(
            stock_impact_score=-3.5,
            llm_fallback=False,
            rule_score_detail=RuleScoreDetail(
                event_type_score=9.0,
                source_authority_score=9.0,
                sentiment_strength_score=6.4,
                source_heat_score=5.0,
            ),
            llm_score_detail=LLMScoreDetail(
                adjustment_reason="盈利勝預期", score_version="v1.2.0", scored_at=SCORED_AT
            ),
        ),
    )


@pytest.fixture(autouse=True)
def config(monkeypatch):
    """A config whose default k is 3."""
    config = MagicMock()
    config.score_cache.top_k_default = 3
    monkeypatch.setattr(morning_brief, "get_config", lambda: config)
    return config


@pytest.fixture(autouse=True)
def cache_store(monkeypatch):
    """A ScoreCacheStore whose current version 7 holds A to E."""
    store = AsyncMock(spec=ScoreCacheStore)
    store.get_current_pointer.return_value = ScoreCachePointer(7, LAST_UPDATED)
    store.read_cache_version.return_value = _stored_version(A, B, C, D, E)
    monkeypatch.setattr(score_cache_store_module, "_score_cache_store", store)
    return store


@pytest.fixture(autouse=True)
def cache_reader(monkeypatch, cache_store):
    """A ScoreCacheReader holding no version yet, reading through the cache store."""
    reader = ScoreCacheReader()
    monkeypatch.setattr(score_cache_reader_module, "_score_cache_reader", reader)
    return reader


@pytest.mark.parametrize(
    ("stocks", "k", "served"),
    [
        pytest.param(["00700", "09988"], 5, [B, C, D, A, E], id="watchlist_then_backfill"),
        pytest.param(["00700", "09988"], 2, [B, C], id="watchlist_fills_k"),
        pytest.param(["99999"], 2, [A, B], id="no_watchlist_match"),
        pytest.param(["00700"], None, [B, C, A], id="default_k"),
    ],
)
async def get_morning_brief_success(cache_store, stocks, k, served):
    """Watchlist Events come first and the best other Events fill the rest up to k, each group
    in the stored order."""
    response = await morning_brief.get_morning_brief(stocks, k)

    assert response == MorningBriefResponse(
        cache_version=7,
        last_updated=LAST_UPDATED,
        events=[_served_event(event_id) for event_id in served],
    )
    cache_store.read_cache_version.assert_awaited_once_with(7)


async def get_morning_brief_empty_version(cache_store):
    """A built version with no Events is still served, against its version."""
    cache_store.read_cache_version.return_value = "[]"

    response = await morning_brief.get_morning_brief(["00700"], 5)

    assert response == MorningBriefResponse(cache_version=7, last_updated=LAST_UPDATED, events=[])


async def get_morning_brief_version_replaced(cache_store):
    """A version replaced between the two reads is read again from the new pointer, and the
    response carries the version actually served."""
    replaced_at = datetime(2026, 9, 8, 3, 5, tzinfo=UTC)
    cache_store.get_current_pointer.side_effect = [
        ScoreCachePointer(7, LAST_UPDATED),
        ScoreCachePointer(8, replaced_at),
    ]
    cache_store.read_cache_version.side_effect = [None, _stored_version(D)]

    response = await morning_brief.get_morning_brief(["09988"], 5)

    assert response == MorningBriefResponse(
        cache_version=8, last_updated=replaced_at, events=[_served_event(D)]
    )
    assert cache_store.read_cache_version.await_args_list == [mock.call(7), mock.call(8)]


async def get_morning_brief_version_keeps_being_replaced(cache_store):
    cache_store.read_cache_version.return_value = None

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await morning_brief.get_morning_brief(["00700"], 5)

    assert exc_info.value.error_code == "COMMON-5001"
    assert exc_info.value.category is ErrorCategory.SCORE_CACHE
    assert exc_info.value.log_level == logging.WARNING
    assert cache_store.get_current_pointer.await_count == 3


async def get_morning_brief_never_built(cache_store):
    cache_store.get_current_pointer.return_value = None

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await morning_brief.get_morning_brief(["00700"], 5)

    assert exc_info.value.error_code == "COMMON-5001"
    assert exc_info.value.category is ErrorCategory.SCORE_CACHE
    assert exc_info.value.log_level == logging.WARNING
    cache_store.read_cache_version.assert_not_awaited()


async def get_morning_brief_unparsable_record(cache_store):
    """A stored record the response model rejects is a parse failure."""
    cache_store.read_cache_version.return_value = _stored_record(source_count="many")

    with pytest.raises(ParseError) as exc_info:
        await morning_brief.get_morning_brief(["00700"], 5)

    assert exc_info.value.error_code == "COMMON-6000"
    assert exc_info.value.category is ErrorCategory.SCORE_CACHE
    assert type(exc_info.value.__cause__) is ValidationError


async def get_morning_brief_shared_records_unchanged(cache_reader):
    """Serving requests leaves the version's shared records as the build wrote them."""
    records = await cache_reader.get_records(7)
    assert records is not None

    await morning_brief.get_morning_brief(["00700"], 2)
    await morning_brief.get_morning_brief(["09988"], 5)

    assert records == [_cached_record(event_id) for event_id in (A, B, C, D, E)]


async def _get(query: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=api_main.create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://sapi") as client:
        return await client.get(f"/v1/morning-brief{query}")


@pytest.mark.parametrize(
    ("query", "field"),
    [
        pytest.param("", "stocks", id="stocks_missing"),
        pytest.param("?stocks=", "stocks.0", id="stocks_empty"),
        pytest.param("?stocks=00700,09988", "stocks.0", id="stocks_comma_separated"),
        pytest.param("?stocks=00700&stocks=%2009988", "stocks.1", id="stocks_with_space"),
        pytest.param("?stocks=00700&stocks=700", "stocks.1", id="stocks_not_five_digits"),
        pytest.param("?stocks=00700&k=0", "k", id="k_below_range"),
        pytest.param("?stocks=00700&k=51", "k", id="k_above_range"),
        pytest.param("?stocks=00700&k=five", "k", id="k_not_an_integer"),
    ],
)
async def get_morning_brief_invalid_request(query, field):
    """A rejected request is a 400 naming the invalid field. Sent through the app, since the
    query is validated before the route runs."""
    response = await _get(query)

    assert response.status_code == 400
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-4001"
    assert isinstance(body.detail, dict)
    assert [error["field"] for error in body.detail["errors"]] == [field]


async def get_morning_brief_error(cache_store):
    """A failed read reaches the caller as an ErrorResponse with its HTTP status. Sent through
    the app, since the mapping happens in its registered error handler."""
    cache_store.get_current_pointer.return_value = None

    response = await _get("?stocks=00700")

    assert response.status_code == 503
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-5001"
    assert body.detail == {}
