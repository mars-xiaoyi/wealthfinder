from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import redis.asyncio.client

from app.clients.admin_client import get_admin_client
from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.config import ScoringConfig
from app.logger import get_logger
from app.models.entity_event import EntityEvent, EventTypeEnum, SentimentEnum
from app.models.event import Event
from app.models.event_score import RuleScore
from app.models.versioned_metadata import VersionedMetadata
from app.redis.errors import REDIS_UNREACHABLE
from app.redis.state_client import get_redis_state_client

logger = get_logger(__name__)

RULE_SCORE_VERSION = "v1.0.0"

_DIRECTION_COEFFICIENT = {
    SentimentEnum.POSITIVE: 1,
    SentimentEnum.NEUTRAL: 0,
    SentimentEnum.NEGATIVE: -1,
}


@dataclass
class SentimentAggregation:
    """The source-weighted sentiment of an Event's constituent EntityEvents."""

    weighted_signed_score: float  # [-1, 1]
    sentiment_strength_score: float  # [0, 1]


def compute_sentiment_aggregation(
    constituent_entity_events: list[EntityEvent], source_weights: dict[str, float]
) -> SentimentAggregation:
    """Return the source-weighted mean sentiment of the EntityEvents, signed by label and
    unsigned, or zeros when their total weight is 0. A source missing from source_weights has
    weight 0."""
    total_weight = 0.0
    weighted_signed_sum = 0.0
    weighted_strength_sum = 0.0
    for entity_event in constituent_entity_events:
        weight = source_weights.get(entity_event.source_name, 0.0)
        outcome = entity_event.analysis_outcome.output
        weighted_signed_sum += (
            outcome.sentiment_score * _DIRECTION_COEFFICIENT[outcome.sentiment_label] * weight
        )
        weighted_strength_sum += outcome.sentiment_score * weight
        total_weight += weight
    if total_weight == 0:
        return SentimentAggregation(weighted_signed_score=0.0, sentiment_strength_score=0.0)
    return SentimentAggregation(
        weighted_signed_score=weighted_signed_sum / total_weight,
        sentiment_strength_score=weighted_strength_sum / total_weight,
    )


def compute_rule_score(
    event: Event,
    sentiment_agg: SentimentAggregation,
    source_weights: dict[str, float],
    total_active_sources: int,
    config: ScoringConfig,
) -> VersionedMetadata[RuleScore]:
    """Return the persisted Event's versioned Rule Score. A source missing from source_weights
    has weight 0."""
    assert event.source_list is not None and event.source_count is not None
    rule_score = RuleScore(
        event_type_score=_get_event_type_score(event.event_type_primary, config),
        source_authority_score=max(
            source_weights.get(source.source_name, 0.0) for source in event.source_list
        ),
        sentiment_strength_score=sentiment_agg.sentiment_strength_score * 10,
        source_heat_score=min(10.0, event.source_count / total_active_sources * 10),
    )
    return VersionedMetadata(version=RULE_SCORE_VERSION, output=rule_score)


def _get_event_type_score(event_type: EventTypeEnum, config: ScoringConfig) -> float:
    return next(e.score for e in config.event_type_score if e.event_type == event_type)


_SOURCE_CONFIG_KEY = "source:config"
# Default authority weight per tier, and each known source's tier.
_DEFAULT_TIER_WEIGHTS = {"P1": 9.0, "P2": 6.0, "P3": 4.0}
_SOURCE_TIER = {"HKEX": "P1", "MINGPAO": "P2", "AASTOCKS": "P2", "YAHOO_HK": "P2"}


async def get_source_weights(config: ScoringConfig, source_names: list[str]) -> dict[str, float]:
    """
    Return the authority weight of each named source that has one, from Admin's source
    configuration, or each source's default tier weight while Admin has none to give. A source
    missing from the result has weight 0.
    """
    state_client = get_redis_state_client()
    admin_client = get_admin_client()
    with _translated_redis_errors():
        cached = await state_client.hmget(_SOURCE_CONFIG_KEY, source_names)
    weights = {name: float(value) for name, value in cached.items() if value is not None}
    # Nothing cached: the configuration expired or was never fetched. A source missing from a
    # warm configuration is one Admin doesn't know.
    if weights:
        return weights

    try:
        sources = await admin_client.fetch_sources()
    except ServiceUnavailableError as exc:
        logger.log(exc.log_level, exc.dev_message, exc_info=exc)
        return _get_fallback_weights(source_names)
    if not sources:
        logger.warning("Event Source Config: Admin returned no active sources")
        return _get_fallback_weights(source_names)

    admin_weights = {source.source_name: source.authority_weight for source in sources}
    await _cache_source_weights(admin_weights, config.source_config_ttl_s)
    return {name: admin_weights[name] for name in source_names if name in admin_weights}


async def count_active_sources(config: ScoringConfig) -> int:
    """
    Return how many sources are active, or the configured default while Admin's source
    configuration isn't cached.
    """
    with _translated_redis_errors():
        count = await get_redis_state_client().hlen(_SOURCE_CONFIG_KEY)
    return count if count > 0 else config.total_active_sources_default


async def _cache_source_weights(weights: dict[str, float], ttl_s: int) -> None:
    """Replace the cached source configuration with weights, expiring after ttl_s."""

    def queue_replace(pipe: redis.asyncio.client.Pipeline) -> None:
        pipe.delete(_SOURCE_CONFIG_KEY)
        pipe.hset(
            _SOURCE_CONFIG_KEY, mapping={name: str(weight) for name, weight in weights.items()}
        )
        pipe.expire(_SOURCE_CONFIG_KEY, ttl_s)

    with _translated_redis_errors():
        await get_redis_state_client().multi_exec(queue_replace)


def _get_fallback_weights(source_names: list[str]) -> dict[str, float]:
    weights = {}
    for name in source_names:
        tier = _SOURCE_TIER.get(name)
        weights[name] = _DEFAULT_TIER_WEIGHTS[tier] if tier is not None else 0.0
    return weights


@contextmanager
def _translated_redis_errors() -> Iterator[None]:
    """Error raised when the state Redis is unreachable inside the block, as a SAPI error."""
    try:
        yield
    except REDIS_UNREACHABLE as exc:
        raise ServiceUnavailableError(
            f"Redis state connection error: {exc!r}", category=ErrorCategory.REDIS
        ) from exc
