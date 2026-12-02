from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
import redis.exceptions

from app.clients import admin_client as admin_client_module
from app.clients.admin_client import AdminClient, SourceConfig
from app.common import error_codes
from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError, ServiceUnavailableError
from app.common.stock import Stock
from app.config import EventTypeScore, ScoringConfig
from app.models.entity_event import AnalysisOutcome, EntityEvent, EventTypeEnum, SentimentEnum
from app.models.event import EntitySource, Event
from app.models.event_score import RuleScore
from app.models.versioned_metadata import VersionedMetadata
from app.redis import state_client as state_client_module
from app.redis.state_client import RedisStateClient
from app.scoring import rule_score
from app.scoring.rule_score import SentimentAggregation

SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)
TENCENT = Stock("00700", "HKEX", "騰訊控股", "TENCENT")
SOURCE_WEIGHTS = {"HKEX": 10.0, "MINGPAO": 5.0, "AASTOCKS": 5.0}
CONFIG = ScoringConfig(
    batch_size=5,
    batch_timeout_ms=200,
    max_concurrent=2,
    max_retry=3,
    consumer_name="pod-1",
    source_config_ttl_s=60,
    admin_api_url="http://admin:8080",
    total_active_sources_default=3,
    event_type_score=[
        EventTypeScore(EventTypeEnum.EARNINGS, 9.0),
        EventTypeScore(EventTypeEnum.BUYBACK, 7.5),
        EventTypeScore(EventTypeEnum.MA, 8.5),
        EventTypeScore(EventTypeEnum.REGULATORY, 8.0),
        EventTypeScore(EventTypeEnum.MANAGEMENT_CHANGE, 7.0),
        EventTypeScore(EventTypeEnum.ANALYST_RATING, 5.0),
        EventTypeScore(EventTypeEnum.DIVIDEND, 6.0),
        EventTypeScore(EventTypeEnum.GENERAL_ANNOUNCEMENT, 4.0),
    ],
)
SENTIMENT_AGG = SentimentAggregation(weighted_signed_score=-0.3, sentiment_strength_score=0.65)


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
                headline="騰訊業績",
                entity_summary="騰訊公布季度業績。",
            ),
        ),
        stock=TENCENT,
    )


def _event(event_type: EventTypeEnum, source_names: list[str]) -> Event:
    return Event(
        event_id=UUID("00000000-0000-0000-0000-0000000000e1"),
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=event_type,
        first_seen_at=SEEN_AT,
        last_seen_at=SEEN_AT,
        source_list=[
            EntitySource(name, f"https://example.com/{name}", SEEN_AT) for name in source_names
        ],
    )


def compute_sentiment_aggregation_success():
    """YAHOO has no weight, so it doesn't count; NEUTRAL counts toward strength only."""
    entity_events = [
        _entity_event("HKEX", SentimentEnum.POSITIVE, 0.8),
        _entity_event("MINGPAO", SentimentEnum.NEGATIVE, 0.4),
        _entity_event("AASTOCKS", SentimentEnum.NEUTRAL, 0.6),
        _entity_event("YAHOO", SentimentEnum.POSITIVE, 0.9),
    ]

    result = rule_score.compute_sentiment_aggregation(entity_events, SOURCE_WEIGHTS)

    # total weight 20: signed (8 - 2 + 0) / 20, strength (8 + 2 + 3) / 20
    assert result.weighted_signed_score == pytest.approx(0.3)
    assert result.sentiment_strength_score == pytest.approx(0.65)


@pytest.mark.parametrize(
    "entity_events",
    [
        pytest.param([], id="no_entity_events"),
        pytest.param(
            [_entity_event("YAHOO", SentimentEnum.POSITIVE, 0.9)], id="no_weighted_source"
        ),
    ],
)
def compute_sentiment_aggregation_zero_total_weight(entity_events):
    result = rule_score.compute_sentiment_aggregation(entity_events, SOURCE_WEIGHTS)

    assert result == SentimentAggregation(weighted_signed_score=0.0, sentiment_strength_score=0.0)


def _expected_rule_score(
    event_type_score: float, source_authority_score: float, source_heat_score: float
) -> RuleScore:
    return RuleScore(
        event_type_score=event_type_score,
        source_authority_score=source_authority_score,
        sentiment_strength_score=pytest.approx(6.5),
        source_heat_score=pytest.approx(source_heat_score),
    )


@pytest.mark.parametrize(
    ("event_type", "source_names", "total_active_sources", "expected"),
    [
        pytest.param(
            event_type,
            ["MINGPAO", "HKEX", "YAHOO"],
            4,
            _expected_rule_score(event_type_score, 10.0, 7.5),
            id=event_type.lower(),
        )
        for event_type, event_type_score in [
            (EventTypeEnum.EARNINGS, 9.0),
            (EventTypeEnum.BUYBACK, 7.5),
            (EventTypeEnum.MA, 8.5),
            (EventTypeEnum.REGULATORY, 8.0),
            (EventTypeEnum.MANAGEMENT_CHANGE, 7.0),
            (EventTypeEnum.ANALYST_RATING, 5.0),
            (EventTypeEnum.DIVIDEND, 6.0),
            (EventTypeEnum.GENERAL_ANNOUNCEMENT, 4.0),
        ]
    ]
    + [
        pytest.param(
            EventTypeEnum.EARNINGS,
            ["YAHOO"],
            4,
            _expected_rule_score(9.0, 0.0, 2.5),
            id="no_weighted_source",
        ),
        pytest.param(
            EventTypeEnum.EARNINGS,
            ["HKEX", "MINGPAO", "AASTOCKS"],
            2,
            _expected_rule_score(9.0, 10.0, 10.0),
            id="source_heat_capped",
        ),
    ],
)
def compute_rule_score_success(event_type, source_names, total_active_sources, expected):
    """
    Authority is the highest weight among the sources, a source missing from the weights (YAHOO)
    counting as 0. Heat is the share of active sources reporting the Event, capped at 10.
    """
    event = _event(event_type, source_names)

    result = rule_score.compute_rule_score(
        event, SENTIMENT_AGG, SOURCE_WEIGHTS, total_active_sources, CONFIG
    )

    assert result == VersionedMetadata(version="v1.0.0", output=expected)


@pytest.fixture
def redis_state(monkeypatch):
    """A state Redis with no source configuration cached, unless a test says otherwise."""
    client = AsyncMock(spec=RedisStateClient)
    client.hmget.side_effect = lambda key, fields: dict.fromkeys(fields)
    client.hlen.return_value = 0
    monkeypatch.setattr(state_client_module, "_redis_state_client", client)
    return client


@pytest.fixture
def admin_client(monkeypatch):
    """An Admin serving five sources, unless a test says otherwise."""
    client = AsyncMock(spec=AdminClient)
    client.fetch_sources.return_value = [
        SourceConfig(source_name="HKEX", authority_weight=8.0),
        SourceConfig(source_name="MINGPAO", authority_weight=7.0),
        SourceConfig(source_name="AASTOCKS", authority_weight=6.0),
        SourceConfig(source_name="YAHOO_HK", authority_weight=6.0),
        SourceConfig(source_name="NEWSRC", authority_weight=5.0),
    ]
    monkeypatch.setattr(admin_client_module, "_admin_client", client)
    return client


def _queued_commands(redis_state) -> list:
    """The commands get_source_weights() queued on its one transaction."""
    (build,) = redis_state.multi_exec.await_args.args
    pipe = MagicMock()
    build(pipe)
    return pipe.mock_calls


async def get_source_weights_cached(redis_state, admin_client):
    """A cached configuration is served as is; a source it lacks is left out."""
    redis_state.hmget.side_effect = None
    redis_state.hmget.return_value = {"HKEX": "8.0", "UNKNOWN": None}

    result = await rule_score.get_source_weights(CONFIG, ["HKEX", "UNKNOWN"])

    assert result == {"HKEX": 8.0}
    redis_state.hmget.assert_awaited_once_with("source:config", ["HKEX", "UNKNOWN"])
    admin_client.fetch_sources.assert_not_awaited()
    redis_state.multi_exec.assert_not_awaited()


async def get_source_weights_not_cached(redis_state, admin_client):
    """Admin's whole configuration replaces the cached one, with its TTL, and the named sources
    it has are served from it."""
    result = await rule_score.get_source_weights(CONFIG, ["HKEX", "MINGPAO", "UNKNOWN"])

    assert result == {"HKEX": 8.0, "MINGPAO": 7.0}
    admin_client.fetch_sources.assert_awaited_once_with()
    assert _queued_commands(redis_state) == [
        mock.call.delete("source:config"),
        mock.call.hset(
            "source:config",
            mapping={
                "HKEX": "8.0",
                "MINGPAO": "7.0",
                "AASTOCKS": "6.0",
                "YAHOO_HK": "6.0",
                "NEWSRC": "5.0",
            },
        ),
        mock.call.expire("source:config", 60),
    ]


@pytest.mark.parametrize(
    "fetch_sources",
    [
        pytest.param(
            AsyncMock(
                side_effect=ServiceUnavailableError.upstream_unavailable(
                    "Admin request failed", category=ErrorCategory.ADMIN_CLIENT
                )
            ),
            id="admin_unavailable",
        ),
        pytest.param(AsyncMock(return_value=[]), id="admin_empty"),
    ],
)
async def get_source_weights_fallback(redis_state, admin_client, fetch_sources):
    """Without a configuration from Admin, each known source gets its tier's default weight and
    an unknown one 0, and nothing is cached."""
    admin_client.fetch_sources = fetch_sources

    result = await rule_score.get_source_weights(
        CONFIG, ["HKEX", "MINGPAO", "AASTOCKS", "YAHOO_HK", "UNKNOWN"]
    )

    assert result == {"HKEX": 9.0, "MINGPAO": 6.0, "AASTOCKS": 6.0, "YAHOO_HK": 6.0, "UNKNOWN": 0.0}
    redis_state.multi_exec.assert_not_awaited()


async def get_source_weights_admin_unparseable(redis_state, admin_client):
    """A response without the expected shape is not an outage to fall back from."""
    error = ParseError("Admin response shape mismatch", category=ErrorCategory.ADMIN_CLIENT)
    admin_client.fetch_sources.side_effect = error

    with pytest.raises(ParseError) as exc_info:
        await rule_score.get_source_weights(CONFIG, ["HKEX"])

    assert exc_info.value is error
    admin_client.fetch_sources.assert_awaited_once_with()
    redis_state.multi_exec.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(redis.exceptions.ConnectionError(), id="connection_error"),
        pytest.param(redis.exceptions.TimeoutError(), id="timeout"),
    ],
)
@pytest.mark.parametrize("failing_call", ["hmget", "multi_exec"])
async def get_source_weights_redis_unreachable(redis_state, admin_client, failing_call, error):
    """Neither a read nor a write of the cached configuration falls back to default weights."""
    getattr(redis_state, failing_call).side_effect = error

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await rule_score.get_source_weights(CONFIG, ["HKEX"])

    assert exc_info.value.error_code == error_codes.SERVICE_UNAVAILABLE
    assert exc_info.value.category is ErrorCategory.REDIS
    assert exc_info.value.__cause__ is error
    assert admin_client.fetch_sources.await_count == (1 if failing_call == "multi_exec" else 0)


async def count_active_sources_cached(redis_state, admin_client):
    redis_state.hlen.return_value = 5

    assert await rule_score.count_active_sources(CONFIG) == 5
    redis_state.hlen.assert_awaited_once_with("source:config")
    admin_client.fetch_sources.assert_not_awaited()


async def count_active_sources_not_cached(redis_state, admin_client):
    assert await rule_score.count_active_sources(CONFIG) == 3
    admin_client.fetch_sources.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(redis.exceptions.ConnectionError(), id="connection_error"),
        pytest.param(redis.exceptions.TimeoutError(), id="timeout"),
    ],
)
async def count_active_sources_redis_unreachable(redis_state, error):
    redis_state.hlen.side_effect = error

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await rule_score.count_active_sources(CONFIG)

    assert exc_info.value.error_code == error_codes.SERVICE_UNAVAILABLE
    assert exc_info.value.category is ErrorCategory.REDIS
    assert exc_info.value.__cause__ is error
