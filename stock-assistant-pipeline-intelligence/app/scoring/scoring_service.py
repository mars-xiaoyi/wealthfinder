import asyncio
import dataclasses
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from app.common.error_categories import ErrorCategory
from app.common.errors import SAPIError, ServiceUnavailableError
from app.common.score_helper import compute_abs_final_score
from app.config import ScoringConfig
from app.llm.errors import LLMError
from app.logger import get_logger
from app.models.event import BriefSummary
from app.models.event_score import EventScore, LLMScore, RuleScore
from app.models.versioned_metadata import VersionedMetadata
from app.persistent.entity_event_repository import get_entity_event_repository
from app.persistent.event_repository import get_event_repository
from app.persistent.event_score_repository import get_event_score_repository
from app.redis.stream_client import get_redis_stream_client
from app.redis.stream_enum import EventScoredStream
from app.scoring.rule_score import (
    SentimentAggregation,
    compute_rule_score,
    compute_sentiment_aggregation,
    count_active_sources,
    get_source_weights,
)
from app.skills.brief_summary_skill import (
    BriefSummaryInput,
    BriefSummaryResult,
    BriefSummarySkill,
)
from app.skills.event_scoring_skill import EventLLMScoringInput, EventLLMScoringSkill

logger = get_logger(__name__)


@dataclass
class _FusedScore:
    direction: int  # 1 or -1
    base_rule_score: float
    abs_final_score: float


def _score_fusion(
    rule_score: RuleScore, llm_score: LLMScore, sentiment_agg: SentimentAggregation
) -> _FusedScore:
    if llm_score.stock_impact_score > 0:
        direction = 1
    elif llm_score.stock_impact_score < 0:
        direction = -1
    else:
        direction = 1 if sentiment_agg.weighted_signed_score >= 0 else -1
    base_rule_score = rule_score.base_rule_score
    abs_final_score = compute_abs_final_score(
        base_rule_score * direction, llm_score.stock_impact_score
    )
    return _FusedScore(direction, base_rule_score, abs_final_score)


class ScoringService:
    """Scores the Events aggregated from EntityEvents."""

    def __init__(self, config: ScoringConfig) -> None:
        self._event_repo = get_event_repository()
        self._entity_event_repo = get_entity_event_repository()
        self._event_score_repo = get_event_score_repository()
        self._redis_stream = get_redis_stream_client()
        self._config = config

    async def score_event(self, event_id: UUID) -> None:
        """
        Summarize and score the stored Event with this id, and announce its new score. An
        Event no longer stored is skipped, and so is one re-aggregated since it was read. A
        version already scored is announced again without being scored, and a version already
        summarized keeps its summary.
        Error raised when the active sources can't be counted, or the score fails to generate.
        """
        event = await self._event_repo.fetch_event(event_id)
        if event is None:
            logger.warning("scoring_event_missing", event_id=str(event_id))
            return
        # Set on every persisted Event.
        assert event.aggregation_updated_at is not None and event.source_list is not None
        expected = event.aggregation_updated_at
        if await self._event_score_repo.fetch_scored_aggregation_updated_at(event_id) == expected:
            await self._publish_event_scored(event_id)
            logger.info("scoring_already_scored", event_id=str(event_id))
            return
        constituent_entity_events = await self._entity_event_repo.fetch_entity_events_for_event(
            event_id
        )
        source_weights = await get_source_weights(
            self._config, [source.source_name for source in event.source_list]
        )
        brief_task = None
        if (
            event.brief_summary is not None
            and event.brief_summary_aggregation_updated_at == expected
        ):
            logger.info("Brief Summary: reused the stored summary", event_id=str(event_id))
        else:
            brief_task = asyncio.create_task(
                BriefSummarySkill(
                    BriefSummaryInput(event, constituent_entity_events, source_weights)
                ).run()
            )

        try:
            total_active_sources = await count_active_sources(self._config)
            sentiment_agg = compute_sentiment_aggregation(constituent_entity_events, source_weights)
            rule_score_detail = compute_rule_score(
                event, sentiment_agg, source_weights, total_active_sources, self._config
            )
        except asyncio.CancelledError:
            if brief_task is not None:
                brief_task.cancel()
            raise
        except Exception:
            if brief_task is not None:
                await self._salvage_brief_summary(event_id, expected, brief_task)
            raise

        if brief_task is None:
            # Stored together with the summary.
            assert event.brief_summary is not None and event.brief_summary_fallback is not None
            brief_summary = event.brief_summary
            brief_from_fallback = event.brief_summary_fallback
        else:
            brief_result = await brief_task
            brief_summary = await self._store_brief_summary(event_id, expected, brief_result)
            brief_from_fallback = brief_result.skill_log.fallback

        if await self._is_stale(event_id, expected):
            logger.info(
                "Event Scoring: Event changed before scoring, score skipped",
                event_id=str(event_id),
            )
            return
        scoring_result = await EventLLMScoringSkill(
            EventLLMScoringInput(
                event, constituent_entity_events[0].stock, brief_summary, brief_from_fallback
            )
        ).run()
        scored_at = datetime.now(UTC)
        logger.info(
            "Event Scoring: score generation completed",
            **dataclasses.asdict(scoring_result.skill_log) | {"event_id": str(event_id)},
        )
        if scoring_result.failure_reason is not None:
            raise scoring_result.failure_reason
        # Set whenever failure_reason is not.
        assert scoring_result.output is not None

        if await self._is_stale(event_id, expected):
            logger.info(
                "Event Scoring: Event changed while scoring, score not stored",
                event_id=str(event_id),
            )
            return
        llm_score_detail = VersionedMetadata(
            scoring_result.skill_log.skill_version, scoring_result.output
        )
        fused = _score_fusion(rule_score_detail.output, llm_score_detail.output, sentiment_agg)
        score = EventScore(
            score_id=uuid.uuid4(),
            event_id=event_id,
            abs_final_score=fused.abs_final_score,
            base_rule_score=fused.base_rule_score,
            stock_impact_score=llm_score_detail.output.stock_impact_score,
            direction=fused.direction,
            llm_fallback=scoring_result.skill_log.fallback,
            rule_score_detail=rule_score_detail,
            llm_score_detail=llm_score_detail,
            scored_at=scored_at,
            scored_aggregation_updated_at=expected,
            # Not written: the database sets both.
            updated_at=scored_at,
            created_at=scored_at,
        )
        if await self._event_score_repo.persist_score_if_not_stale(score, expected) is None:
            logger.info(
                "Event Scoring: Event changed as the score was written, score not stored",
                event_id=str(event_id),
            )
            return
        await self._publish_event_scored(event_id)

    async def _store_brief_summary(
        self, event_id: UUID, expected: datetime, brief_result: BriefSummaryResult
    ) -> VersionedMetadata[BriefSummary]:
        """
        Store and return the brief summary generated for the expected version of the Event.
        Error raised when the brief summary failed to generate.
        """
        logger.info(
            "Brief Summary: summary generation completed",
            **dataclasses.asdict(brief_result.skill_log) | {"event_id": str(event_id)},
        )
        if brief_result.failure_reason is not None:
            raise brief_result.failure_reason
        # Set whenever failure_reason is not.
        assert brief_result.output is not None
        brief_summary = VersionedMetadata(brief_result.skill_log.skill_version, brief_result.output)
        await self._event_repo.update_brief_summary(
            event_id, brief_summary, expected, brief_result.skill_log.fallback
        )
        return brief_summary

    async def _salvage_brief_summary(
        self, event_id: UUID, expected: datetime, brief_task: asyncio.Task[BriefSummaryResult]
    ) -> None:
        """Store the brief summary still being generated, so a retry can reuse it."""
        try:
            await self._store_brief_summary(event_id, expected, await brief_task)
        except LLMError as exc:
            # The summary failed to generate, so there is nothing to store.
            logger.log(
                exc.log_level,
                f"Brief Summary: failed to generate the salvaged summary: {exc.dev_message}",
                event_id=str(event_id),
                exc_info=exc,
            )
        except SAPIError as exc:
            logger.log(
                exc.log_level,
                f"Brief Summary: failed to store the salvaged summary: {exc.dev_message}",
                event_id=str(event_id),
                exc_info=exc,
            )
        except Exception as exc:
            logger.error(
                f"Brief Summary: failed to store the salvaged summary: {exc!r}",
                event_id=str(event_id),
                exc_info=exc,
            )

    async def _is_stale(self, event_id: UUID, expected_aggregation_updated_at: datetime) -> bool:
        """Return whether the Event is gone or re-aggregated since the expected version."""
        current = await self._event_repo.fetch_aggregation_updated_at(event_id)
        return current is None or current != expected_aggregation_updated_at

    async def _publish_event_scored(self, event_id: UUID) -> None:
        """Announce that the Event's current score is stored."""
        await self._redis_stream.publish(
            EventScoredStream.NAME,
            {"event_id": str(event_id), "v": EventScoredStream.VERSION},
        )


_scoring_service: ScoringService | None = None


def get_scoring_service() -> ScoringService:
    """
    Return the process's one ScoringService instance.
    Error raised when called before create_scoring_service() has run.
    """
    if _scoring_service is None:
        raise ServiceUnavailableError(
            "scoring service is not initialized", category=ErrorCategory.SCORING
        )
    return _scoring_service


def create_scoring_service(config: ScoringConfig) -> ScoringService:
    """Create the ScoringService and register it as this module's singleton."""
    global _scoring_service
    _scoring_service = ScoringService(config)
    return _scoring_service
