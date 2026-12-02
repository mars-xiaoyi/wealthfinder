import asyncio
from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import redis.exceptions

from app.clients import admin_client as admin_client_module
from app.clients.admin_client import AdminClient
from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.common.stock import Stock
from app.config import EventTypeScore, ScoringConfig
from app.db.errors import DatabaseError
from app.llm import vertex_adapter as vertex_adapter_module
from app.llm.adapter import LLMAdapter, StructuredLLMResponse
from app.llm.errors import (
    LLMAuthenticationError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestError,
    LLMSchemaViolationError,
)
from app.models.entity_event import AnalysisOutcome, EntityEvent, EventTypeEnum, SentimentEnum
from app.models.event import BriefSummary, EntitySource, Event
from app.models.event_score import EventScore, LLMScore, RuleScore
from app.models.versioned_metadata import VersionedMetadata
from app.persistent import entity_event_repository as entity_event_repository_module
from app.persistent import event_repository as event_repository_module
from app.persistent import event_score_repository as event_score_repository_module
from app.persistent.entity_event_repository import EntityEventRepository
from app.persistent.event_repository import EventRepository
from app.persistent.event_score_repository import EventScoreRepository
from app.redis import state_client as state_client_module
from app.redis import stream_client as stream_client_module
from app.redis.state_client import RedisStateClient
from app.redis.stream_client import RedisStreamClient
from app.scoring import scoring_service as scoring_service_module
from app.scoring.scoring_service import ScoringService
from app.skills.event_scoring_skill import EventLLMScoringInput, EventLLMScoringSkill

CONFIG = ScoringConfig(
    batch_size=5,
    batch_timeout_ms=200,
    max_concurrent=2,
    max_retry=3,
    consumer_name="pod-1",
    source_config_ttl_s=60,
    admin_api_url="http://admin:8080",
    total_active_sources_default=4,
    event_type_score=[
        EventTypeScore(EventTypeEnum.EARNINGS, 9.0),
        EventTypeScore(EventTypeEnum.BUYBACK, 7.0),
        EventTypeScore(EventTypeEnum.MA, 8.5),
        EventTypeScore(EventTypeEnum.REGULATORY, 8.0),
        EventTypeScore(EventTypeEnum.MANAGEMENT_CHANGE, 7.0),
        EventTypeScore(EventTypeEnum.ANALYST_RATING, 5.0),
        EventTypeScore(EventTypeEnum.DIVIDEND, 6.0),
        EventTypeScore(EventTypeEnum.GENERAL_ANNOUNCEMENT, 4.0),
    ],
)
EVENT_ID = UUID("00000000-0000-0000-0000-0000000000e1")
SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)
AGGREGATION_UPDATED_AT = datetime(2026, 9, 8, 3, 0, 5, tzinfo=UTC)
TENCENT = Stock("00700", "HKEX", "騰訊控股", "TENCENT")
SUMMARY = BriefSummary(
    summary_short="騰訊業績超預期",
    summary_full="騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
    key_numbers=["收入增長 12%"],
)
LLM_SCORE = LLMScore(stock_impact_score=3.0, adjustment_reason="業績勝預期")
RULE_SCORE_DETAIL = VersionedMetadata(
    version="v1.0.0",
    output=RuleScore(
        event_type_score=9.0,
        source_authority_score=8.0,
        sentiment_strength_score=pytest.approx(6.133333),
        source_heat_score=4.0,
    ),
)


def _event() -> Event:
    return Event(
        event_id=EVENT_ID,
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=EventTypeEnum.EARNINGS,
        first_seen_at=SEEN_AT,
        last_seen_at=SEEN_AT,
        event_type_secondary=[],
        source_list=[
            EntitySource(name, f"https://example.com/{name}", SEEN_AT)
            for name in ["HKEX", "MINGPAO"]
        ],
        aggregation_updated_at=AGGREGATION_UPDATED_AT,
        updated_at=AGGREGATION_UPDATED_AT,
        created_at=SEEN_AT,
    )


def _entity_event(
    source_name: str, sentiment_label: SentimentEnum, sentiment_score: float
) -> EntityEvent:
    return EntityEvent(
        source_id=UUID("00000000-0000-0000-0000-00000000000c"),
        source_url=f"https://example.com/{source_name}",
        source_name=source_name,
        published_at=SEEN_AT,
        analysis_outcome=VersionedMetadata(
            "v1.0.0",
            AnalysisOutcome(
                stock_code="00700",
                event_type_primary=EventTypeEnum.EARNINGS,
                event_type_secondary=None,
                sentiment_label=sentiment_label,
                sentiment_score=sentiment_score,
                headline=f"{source_name}標題",
                entity_summary="騰訊公布季度業績。",
            ),
        ),
        stock=TENCENT,
    )


@pytest.fixture(autouse=True)
def reset_singleton(monkeypatch):
    monkeypatch.setattr(scoring_service_module, "_scoring_service", None)


@pytest.fixture(autouse=True)
def event_repository(monkeypatch):
    """An EventRepository holding the Event, never re-aggregated, unless a test says
    otherwise."""
    repo = AsyncMock(spec=EventRepository)
    repo.fetch_event.return_value = _event()
    repo.fetch_aggregation_updated_at.return_value = AGGREGATION_UPDATED_AT
    monkeypatch.setattr(event_repository_module, "_event_repository", repo)
    return repo


@pytest.fixture(autouse=True)
def entity_event_repository(monkeypatch):
    repo = AsyncMock(spec=EntityEventRepository)
    repo.fetch_entity_events_for_event.return_value = [
        _entity_event("HKEX", SentimentEnum.POSITIVE, 0.8),
        _entity_event("MINGPAO", SentimentEnum.NEGATIVE, 0.4),
    ]
    monkeypatch.setattr(entity_event_repository_module, "_entity_event_repository", repo)
    return repo


@pytest.fixture(autouse=True)
def event_score_repository(monkeypatch):
    """An EventScoreRepository with no score for the Event that stores every score it is
    given, unless a test says otherwise."""
    repo = AsyncMock(spec=EventScoreRepository)
    repo.fetch_scored_aggregation_updated_at.return_value = None
    repo.persist_score_if_not_stale.side_effect = lambda score, expected: score
    monkeypatch.setattr(event_score_repository_module, "_event_score_repository", repo)
    return repo


@pytest.fixture(autouse=True)
def redis_stream(monkeypatch):
    client = AsyncMock(spec=RedisStreamClient)
    monkeypatch.setattr(stream_client_module, "_redis_stream_client", client)
    return client


@pytest.fixture(autouse=True)
def redis_state(monkeypatch):
    """A state Redis caching Admin's source configuration: HKEX 8 and MINGPAO 7, of 5 active
    sources, unlike the tier defaults and the configured source count."""
    client = AsyncMock(spec=RedisStateClient)
    client.hmget.return_value = {"HKEX": "8.0", "MINGPAO": "7.0"}
    client.hlen.return_value = 5
    monkeypatch.setattr(state_client_module, "_redis_state_client", client)
    return client


@pytest.fixture(autouse=True)
def admin_client(monkeypatch):
    monkeypatch.setattr(admin_client_module, "_admin_client", AsyncMock(spec=AdminClient))


def _expected_score(
    score: EventScore,
    *,
    abs_final_score: float,
    llm_score: LLMScore,
    direction: int,
    llm_fallback: bool,
) -> EventScore:
    """The EventScore score_event() should write for the Event, scored as given; the id and
    the times are the actual score's."""
    return EventScore(
        score_id=score.score_id,
        event_id=EVENT_ID,
        abs_final_score=pytest.approx(abs_final_score),
        base_rule_score=pytest.approx(6.02),
        stock_impact_score=llm_score.stock_impact_score,
        direction=direction,
        llm_fallback=llm_fallback,
        rule_score_detail=RULE_SCORE_DETAIL,
        llm_score_detail=VersionedMetadata(version="v1.0.0", output=llm_score),
        scored_at=score.scored_at,
        scored_aggregation_updated_at=AGGREGATION_UPDATED_AT,
        updated_at=score.scored_at,
        created_at=score.scored_at,
    )


@pytest.fixture
def llm_answers():
    """What the LLM answers for each output schema: a model, or an error it raises. SUMMARY
    and LLM_SCORE, unless a test says otherwise."""
    return {BriefSummary: SUMMARY, LLMScore: LLM_SCORE}


@pytest.fixture(autouse=True)
def adapter(monkeypatch, llm_answers):
    async def answer(messages, output_schema, generation_config):
        answer = llm_answers[output_schema]
        if isinstance(answer, Exception):
            raise answer
        return StructuredLLMResponse(
            output=answer.model_copy(), input_tokens=800, output_tokens=120, latency_ms=700
        )

    llm_adapter = AsyncMock(spec=LLMAdapter)
    llm_adapter.generate_structured.side_effect = answer
    monkeypatch.setattr(vertex_adapter_module, "_llm_adapter", llm_adapter)
    return llm_adapter


@pytest.fixture(autouse=True)
def scoring_skill(monkeypatch):
    """The real EventLLMScoringSkill, recording the input each instance is made with."""
    skill_cls = mock.Mock(wraps=EventLLMScoringSkill)
    monkeypatch.setattr(scoring_service_module, "EventLLMScoringSkill", skill_cls)
    return skill_cls


def _scoring_input(
    brief_summary: BriefSummary, brief_from_fallback: bool, event: Event | None = None
) -> EventLLMScoringInput:
    return EventLLMScoringInput(
        event or _event(),
        TENCENT,
        VersionedMetadata("v1.0.0", brief_summary),
        brief_from_fallback,
    )


@pytest.mark.parametrize(
    ("llm_score", "direction", "abs_final_score"),
    [
        pytest.param(LLM_SCORE, 1, 6.0134, id="positive"),
        pytest.param(
            LLMScore(stock_impact_score=-2.0, adjustment_reason="盈利遜預期"),
            -1,
            5.3534,
            id="negative",
        ),
    ],
)
@pytest.mark.parametrize(
    "scored_aggregation_updated_at",
    [
        pytest.param(None, id="never_scored"),
        pytest.param(datetime(2026, 9, 8, 2, 0, tzinfo=UTC), id="earlier_version_scored"),
    ],
)
async def score_event_success(
    scoring_skill,
    llm_answers,
    event_repository,
    entity_event_repository,
    event_score_repository,
    redis_stream,
    llm_score,
    direction,
    abs_final_score,
    scored_aggregation_updated_at,
):
    """
    HKEX (weight 8) at 0.8 and MINGPAO (weight 7) at 0.4: strength 9.2 / 15 = 0.61333,
    authority 8, heat 2 of 5 sources, so base 9 * 0.30 + 8 * 0.25 + 6.1333 * 0.15 + 4 * 0.10 =
    6.02. The direction is the sign of the LLM's score, and the final score is
    |direction * 6.02 * 0.67 + score * 0.66|: 6.0134 for +3, 5.3534 for -2. An Event scored at
    an earlier version is scored the same way.
    """
    llm_answers[LLMScore] = llm_score
    event_score_repository.fetch_scored_aggregation_updated_at.return_value = (
        scored_aggregation_updated_at
    )
    before = datetime.now(UTC)

    await ScoringService(CONFIG).score_event(EVENT_ID)

    event_repository.fetch_event.assert_awaited_once_with(EVENT_ID)
    event_score_repository.fetch_scored_aggregation_updated_at.assert_awaited_once_with(EVENT_ID)
    entity_event_repository.fetch_entity_events_for_event.assert_awaited_once_with(EVENT_ID)
    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID, VersionedMetadata("v1.0.0", SUMMARY), AGGREGATION_UPDATED_AT, False
    )
    scoring_skill.assert_called_once_with(_scoring_input(SUMMARY, False))
    assert event_repository.fetch_aggregation_updated_at.await_args_list == [
        mock.call(EVENT_ID),
        mock.call(EVENT_ID),
    ]
    score, expected = event_score_repository.persist_score_if_not_stale.await_args.args
    assert expected == AGGREGATION_UPDATED_AT
    assert isinstance(score.score_id, UUID)
    assert before <= score.scored_at <= datetime.now(UTC)
    assert score == _expected_score(
        score,
        abs_final_score=abs_final_score,
        llm_score=llm_score,
        direction=direction,
        llm_fallback=False,
    )
    redis_stream.publish.assert_awaited_once_with(
        "stream:event_scored", {"event_id": str(EVENT_ID), "v": "1"}
    )


@pytest.mark.parametrize(
    ("hkex_label", "mingpao_label", "direction"),
    [
        pytest.param(SentimentEnum.POSITIVE, SentimentEnum.NEGATIVE, 1, id="positive"),
        pytest.param(SentimentEnum.NEGATIVE, SentimentEnum.POSITIVE, -1, id="negative"),
        pytest.param(SentimentEnum.NEUTRAL, SentimentEnum.NEUTRAL, 1, id="neutral"),
    ],
)
@pytest.mark.parametrize(
    ("answer", "llm_score", "llm_fallback"),
    [
        pytest.param(
            LLMSchemaViolationError("bad json", category=ErrorCategory.LLM),
            LLMScore(stock_impact_score=0.0, adjustment_reason=""),
            True,
            id="fallback",
        ),
        pytest.param(
            LLMScore(stock_impact_score=0.0, adjustment_reason="例行公告"),
            LLMScore(stock_impact_score=0.0, adjustment_reason="例行公告"),
            False,
            id="scored_zero",
        ),
    ],
)
async def score_event_no_impact(
    llm_answers,
    entity_event_repository,
    event_score_repository,
    redis_stream,
    answer,
    llm_score,
    llm_fallback,
    hkex_label,
    mingpao_label,
    direction,
):
    """A score of no impact, given by the LLM or as the fallback for an answer that doesn't
    fit the schema, takes the sign of the weighted sentiment as its direction, +1 when that is
    0, and the final score is 6.02 * 0.67."""
    llm_answers[LLMScore] = answer
    entity_event_repository.fetch_entity_events_for_event.return_value = [
        _entity_event("HKEX", hkex_label, 0.8),
        _entity_event("MINGPAO", mingpao_label, 0.4),
    ]

    await ScoringService(CONFIG).score_event(EVENT_ID)

    score, _expected = event_score_repository.persist_score_if_not_stale.await_args.args
    assert score == _expected_score(
        score,
        abs_final_score=4.0334,
        llm_score=llm_score,
        direction=direction,
        llm_fallback=llm_fallback,
    )
    redis_stream.publish.assert_awaited_once_with(
        "stream:event_scored", {"event_id": str(EVENT_ID), "v": "1"}
    )


@pytest.mark.parametrize(
    "error_cls",
    [
        pytest.param(LLMRateLimitError, id="rate_limited"),
        pytest.param(LLMProviderError, id="provider_error"),
        pytest.param(LLMRequestError, id="request_rejected"),
        pytest.param(LLMAuthenticationError, id="authentication_failure"),
    ],
)
async def score_event_score_failed(
    llm_answers, event_repository, event_score_repository, redis_stream, error_cls
):
    """A failed score is raised, with the summary kept for a retry and nothing scored or
    announced."""
    error = error_cls("call failed", category=ErrorCategory.LLM)
    llm_answers[LLMScore] = error

    with pytest.raises(error_cls) as exc_info:
        await ScoringService(CONFIG).score_event(EVENT_ID)

    assert exc_info.value is error
    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID, VersionedMetadata("v1.0.0", SUMMARY), AGGREGATION_UPDATED_AT, False
    )
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_already_scored(
    adapter, event_repository, entity_event_repository, event_score_repository, redis_stream
):
    """A version already scored is announced again, with nothing loaded, summarized or
    written."""
    event_score_repository.fetch_scored_aggregation_updated_at.return_value = AGGREGATION_UPDATED_AT

    await ScoringService(CONFIG).score_event(EVENT_ID)

    event_score_repository.fetch_scored_aggregation_updated_at.assert_awaited_once_with(EVENT_ID)
    redis_stream.publish.assert_awaited_once_with(
        "stream:event_scored", {"event_id": str(EVENT_ID), "v": "1"}
    )
    entity_event_repository.fetch_entity_events_for_event.assert_not_awaited()
    adapter.generate_structured.assert_not_awaited()
    event_repository.update_brief_summary.assert_not_awaited()
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()


@pytest.mark.parametrize(
    "current",
    [
        pytest.param(datetime(2026, 9, 8, 3, 0, 9, tzinfo=UTC), id="re_aggregated"),
        pytest.param(None, id="deleted"),
    ],
)
async def score_event_stale_before_scoring(
    scoring_skill, event_repository, event_score_repository, redis_stream, current
):
    """An Event re-aggregated or gone once its summary is stored is not scored, so no score
    is announced; the summary stays stored."""
    event_repository.fetch_aggregation_updated_at.return_value = current

    await ScoringService(CONFIG).score_event(EVENT_ID)

    event_repository.fetch_aggregation_updated_at.assert_awaited_once_with(EVENT_ID)
    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID, VersionedMetadata("v1.0.0", SUMMARY), AGGREGATION_UPDATED_AT, False
    )
    scoring_skill.assert_not_called()
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


@pytest.mark.parametrize(
    "current",
    [
        pytest.param(datetime(2026, 9, 8, 3, 0, 9, tzinfo=UTC), id="re_aggregated"),
        pytest.param(None, id="deleted"),
    ],
)
async def score_event_stale_after_scoring(
    scoring_skill, event_repository, event_score_repository, redis_stream, current
):
    """An Event re-aggregated or gone while it is scored gets no score, so none is
    announced; the summary stays stored."""
    event_repository.fetch_aggregation_updated_at.side_effect = [AGGREGATION_UPDATED_AT, current]

    await ScoringService(CONFIG).score_event(EVENT_ID)

    assert event_repository.fetch_aggregation_updated_at.await_args_list == [
        mock.call(EVENT_ID),
        mock.call(EVENT_ID),
    ]
    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID, VersionedMetadata("v1.0.0", SUMMARY), AGGREGATION_UPDATED_AT, False
    )
    scoring_skill.assert_called_once_with(_scoring_input(SUMMARY, False))
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_summary_fallback(scoring_skill, llm_answers, event_repository, redis_stream):
    """A summary that doesn't fit the schema is replaced by the highest-weight source's
    headline, and the Event is still scored from it."""
    llm_answers[BriefSummary] = LLMSchemaViolationError("bad json", category=ErrorCategory.LLM)

    await ScoringService(CONFIG).score_event(EVENT_ID)

    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID,
        VersionedMetadata(
            "v1.0.0",
            BriefSummary(summary_short="HKEX標題", summary_full="HKEX標題", key_numbers=[]),
        ),
        AGGREGATION_UPDATED_AT,
        True,
    )
    scoring_skill.assert_called_once_with(
        _scoring_input(
            BriefSummary(summary_short="HKEX標題", summary_full="HKEX標題", key_numbers=[]), True
        )
    )
    redis_stream.publish.assert_awaited_once_with(
        "stream:event_scored", {"event_id": str(EVENT_ID), "v": "1"}
    )


@pytest.mark.parametrize(
    "error_cls",
    [
        pytest.param(LLMRateLimitError, id="rate_limited"),
        pytest.param(LLMProviderError, id="provider_error"),
        pytest.param(LLMRequestError, id="request_rejected"),
        pytest.param(LLMAuthenticationError, id="authentication_failure"),
    ],
)
async def score_event_summary_failed(
    scoring_skill, llm_answers, event_repository, event_score_repository, redis_stream, error_cls
):
    """A failed summary is raised, and nothing is scored, stored or announced."""
    error = error_cls("call failed", category=ErrorCategory.LLM)
    llm_answers[BriefSummary] = error

    with pytest.raises(error_cls) as exc_info:
        await ScoringService(CONFIG).score_event(EVENT_ID)

    assert exc_info.value is error
    scoring_skill.assert_not_called()
    event_repository.update_brief_summary.assert_not_awaited()
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_summary_reused(
    adapter, scoring_skill, event_repository, event_score_repository, redis_stream
):
    """A summary already stored for this version is kept, with no new summary made or
    stored, and the Event is scored from it."""
    event = _event()
    event.brief_summary = VersionedMetadata(
        "v1.0.0", BriefSummary(summary_short="舊", summary_full="已存摘要", key_numbers=[])
    )
    event.brief_summary_aggregation_updated_at = AGGREGATION_UPDATED_AT
    event.brief_summary_fallback = True
    event_repository.fetch_event.return_value = event

    await ScoringService(CONFIG).score_event(EVENT_ID)

    assert [call.args[1] for call in adapter.generate_structured.await_args_list] == [LLMScore]
    scoring_skill.assert_called_once_with(
        _scoring_input(
            BriefSummary(summary_short="舊", summary_full="已存摘要", key_numbers=[]), True, event
        )
    )
    event_repository.update_brief_summary.assert_not_awaited()
    score, expected = event_score_repository.persist_score_if_not_stale.await_args.args
    assert expected == AGGREGATION_UPDATED_AT
    assert score == _expected_score(
        score, abs_final_score=6.0134, llm_score=LLM_SCORE, direction=1, llm_fallback=False
    )
    redis_stream.publish.assert_awaited_once_with(
        "stream:event_scored", {"event_id": str(EVENT_ID), "v": "1"}
    )


async def score_event_earlier_summary_replaced(
    adapter, event_repository, event_score_repository, redis_stream
):
    """A summary stored for an earlier version is replaced by a new one for this version."""
    event = _event()
    event.brief_summary = VersionedMetadata(
        "v1.0.0", BriefSummary(summary_short="舊", summary_full="舊摘要", key_numbers=[])
    )
    event.brief_summary_aggregation_updated_at = datetime(2026, 9, 8, 2, 0, tzinfo=UTC)
    event.brief_summary_fallback = False
    event_repository.fetch_event.return_value = event

    await ScoringService(CONFIG).score_event(EVENT_ID)

    assert [call.args[1] for call in adapter.generate_structured.await_args_list] == [
        BriefSummary,
        LLMScore,
    ]
    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID, VersionedMetadata("v1.0.0", SUMMARY), AGGREGATION_UPDATED_AT, False
    )
    event_score_repository.persist_score_if_not_stale.assert_awaited_once()
    redis_stream.publish.assert_awaited_once_with(
        "stream:event_scored", {"event_id": str(EVENT_ID), "v": "1"}
    )


async def score_event_source_count_failed_summary_stored(
    event_repository, event_score_repository, redis_state, redis_stream
):
    """When the active sources can't be counted, the summary being made is still stored for
    a retry to reuse, and the count's error is raised."""
    redis_state.hlen.side_effect = redis.exceptions.ConnectionError()

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await ScoringService(CONFIG).score_event(EVENT_ID)

    assert exc_info.value.category is ErrorCategory.REDIS
    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID, VersionedMetadata("v1.0.0", SUMMARY), AGGREGATION_UPDATED_AT, False
    )
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_source_count_failed_summary_failed(
    adapter, llm_answers, event_repository, event_score_repository, redis_state, redis_stream
):
    """When the active sources can't be counted and the summary fails too, nothing is stored
    and the count's error is raised, not the summary's."""
    redis_state.hlen.side_effect = redis.exceptions.ConnectionError()
    llm_answers[BriefSummary] = LLMProviderError("call failed", category=ErrorCategory.LLM)

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await ScoringService(CONFIG).score_event(EVENT_ID)

    assert exc_info.value.category is ErrorCategory.REDIS
    adapter.generate_structured.assert_awaited_once()
    event_repository.update_brief_summary.assert_not_awaited()
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


@pytest.mark.parametrize(
    "store_error",
    [
        pytest.param(DatabaseError("write failed", category=ErrorCategory.DB), id="sapi_error"),
        pytest.param(RuntimeError("unexpected"), id="other_error"),
    ],
)
async def score_event_source_count_failed_store_failed(
    event_repository, event_score_repository, redis_state, redis_stream, store_error
):
    """When the active sources can't be counted and the summary can't be stored, the count's
    error is raised, not the store's."""
    redis_state.hlen.side_effect = redis.exceptions.ConnectionError()
    event_repository.update_brief_summary.side_effect = store_error

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await ScoringService(CONFIG).score_event(EVENT_ID)

    assert exc_info.value.category is ErrorCategory.REDIS
    event_repository.update_brief_summary.assert_awaited_once_with(
        EVENT_ID, VersionedMetadata("v1.0.0", SUMMARY), AGGREGATION_UPDATED_AT, False
    )
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_source_count_failed_summary_reused(
    adapter, event_repository, event_score_repository, redis_state, redis_stream
):
    """When the active sources can't be counted for a version already summarized, the count's
    error is raised and the stored summary is left as it is."""
    event = _event()
    event.brief_summary = VersionedMetadata("v1.0.0", SUMMARY)
    event.brief_summary_aggregation_updated_at = AGGREGATION_UPDATED_AT
    event.brief_summary_fallback = False
    event_repository.fetch_event.return_value = event
    redis_state.hlen.side_effect = redis.exceptions.ConnectionError()

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await ScoringService(CONFIG).score_event(EVENT_ID)

    assert exc_info.value.category is ErrorCategory.REDIS
    adapter.generate_structured.assert_not_awaited()
    event_repository.update_brief_summary.assert_not_awaited()
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_cancelled(adapter, event_repository, redis_state, redis_stream):
    """Cancelled while the active sources are counted, scoring stops at once and the summary
    being made is abandoned, not stored."""
    summary_started = asyncio.Event()
    count_started = asyncio.Event()
    summary_cancelled = asyncio.Event()

    async def hold_summary(*args, **kwargs):
        summary_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            summary_cancelled.set()
            raise

    async def hold_count(*args, **kwargs):
        count_started.set()
        await asyncio.Event().wait()

    adapter.generate_structured.side_effect = hold_summary
    redis_state.hlen.side_effect = hold_count
    scoring = asyncio.create_task(ScoringService(CONFIG).score_event(EVENT_ID))
    await asyncio.wait_for(summary_started.wait(), timeout=1)
    await asyncio.wait_for(count_started.wait(), timeout=1)

    scoring.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(scoring, timeout=1)
    await asyncio.wait_for(summary_cancelled.wait(), timeout=1)
    event_repository.update_brief_summary.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_cancelled_summary_reused(
    adapter, event_repository, redis_state, redis_stream
):
    """Cancelled while the active sources are counted for a version already summarized,
    scoring stops at once and the stored summary is left as it is."""
    event = _event()
    event.brief_summary = VersionedMetadata("v1.0.0", SUMMARY)
    event.brief_summary_aggregation_updated_at = AGGREGATION_UPDATED_AT
    event.brief_summary_fallback = False
    event_repository.fetch_event.return_value = event
    count_started = asyncio.Event()

    async def hold_count(*args, **kwargs):
        count_started.set()
        await asyncio.Event().wait()

    redis_state.hlen.side_effect = hold_count
    scoring = asyncio.create_task(ScoringService(CONFIG).score_event(EVENT_ID))
    await asyncio.wait_for(count_started.wait(), timeout=1)

    scoring.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(scoring, timeout=1)
    adapter.generate_structured.assert_not_awaited()
    event_repository.update_brief_summary.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


async def score_event_stale_at_write(event_score_repository, redis_stream):
    """An Event re-aggregated as its score is written gets no score, so none is announced."""
    event_score_repository.persist_score_if_not_stale.side_effect = None
    event_score_repository.persist_score_if_not_stale.return_value = None

    await ScoringService(CONFIG).score_event(EVENT_ID)

    score, expected = event_score_repository.persist_score_if_not_stale.await_args.args
    assert expected == AGGREGATION_UPDATED_AT
    assert score.scored_aggregation_updated_at == AGGREGATION_UPDATED_AT
    redis_stream.publish.assert_not_awaited()


async def score_event_missing(
    adapter, event_repository, entity_event_repository, event_score_repository, redis_stream
):
    """An Event no longer stored is skipped without loading or writing anything else."""
    event_repository.fetch_event.return_value = None

    await ScoringService(CONFIG).score_event(EVENT_ID)

    event_repository.fetch_event.assert_awaited_once_with(EVENT_ID)
    entity_event_repository.fetch_entity_events_for_event.assert_not_awaited()
    adapter.generate_structured.assert_not_awaited()
    event_repository.update_brief_summary.assert_not_awaited()
    event_score_repository.persist_score_if_not_stale.assert_not_awaited()
    redis_stream.publish.assert_not_awaited()


def get_scoring_service_not_initialized():
    with pytest.raises(ServiceUnavailableError):
        scoring_service_module.get_scoring_service()


def create_scoring_service_success():
    service = scoring_service_module.create_scoring_service(CONFIG)

    assert scoring_service_module.get_scoring_service() is service
