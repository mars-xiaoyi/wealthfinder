import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.config import ScoreCacheConfig
from app.logger import get_logger
from app.models.event import Event
from app.models.event_score import EventScore
from app.models.score_cache_record import (
    ScoreCacheEventDetail,
    ScoreCacheLLMScoreDetail,
    ScoreCacheRecord,
    ScoreCacheScoreDetail,
)
from app.persistent.event_repository import get_event_repository
from app.persistent.event_score_repository import get_event_score_repository
from app.persistent.score_cache_store import get_score_cache_store
from app.score_cache.recency_helper import RecencyScore, apply_recency, ranking_key
from app.score_cache.score_cache_reader import get_score_cache_reader

logger = get_logger(__name__)


@dataclass
class ScoreCacheCandidate:
    """A record to merge into the cache, with the stored score its inclusion is decided on."""

    record: ScoreCacheRecord
    stored_abs_final_score: float  # without recency


def _to_cache_record(event: Event, score: EventScore, recency: RecencyScore) -> ScoreCacheRecord:
    # Set on every stored Event.
    assert event.source_list is not None and event.source_count is not None
    assert event.aggregation_updated_at is not None
    # Scoring stores an Event's brief summary before its score.
    assert event.brief_summary is not None
    brief = event.brief_summary.output
    return ScoreCacheRecord(
        event_id=event.event_id,
        exchange=event.exchange,
        stock_code=event.stock_code,
        event_type_primary=event.event_type_primary,
        abs_final_score=recency.abs_final_score,
        base_rule_score=recency.base_rule_score,
        first_seen_at=event.first_seen_at,
        last_seen_at=event.last_seen_at,
        event=ScoreCacheEventDetail(
            event_type_secondary=event.event_type_secondary or [],
            source_count=event.source_count,
            source_list=event.source_list,
            summary_short=brief.summary_short,
            summary_full=brief.summary_full,
            key_numbers=brief.key_numbers,
            aggregation_updated_at=event.aggregation_updated_at,
        ),
        score=ScoreCacheScoreDetail(
            stock_impact_score=score.stock_impact_score,
            llm_fallback=score.llm_fallback,
            rule_score_detail=score.rule_score_detail.output,
            llm_score_detail=ScoreCacheLLMScoreDetail(
                adjustment_reason=score.llm_score_detail.output.adjustment_reason,
                score_version=score.llm_score_detail.version,
                scored_at=score.scored_at,
            ),
            stored_base_rule_score=score.base_rule_score,
            direction=score.direction,
        ),
    )


def _build_candidate_records(
    scores: list[EventScore], events: dict[UUID, Event], decay_lambda: float
) -> dict[UUID, ScoreCacheCandidate]:
    candidates = {}
    for score in scores:
        event = events[score.event_id]
        # Set on every stored Event.
        assert event.aggregation_updated_at is not None
        recency = apply_recency(
            event.aggregation_updated_at,
            score.base_rule_score,
            score.direction,
            score.stock_impact_score,
            decay_lambda,
        )
        candidates[score.event_id] = ScoreCacheCandidate(
            _to_cache_record(event, score, recency), score.abs_final_score
        )
    return candidates


def _incremental_merge(
    current: dict[UUID, ScoreCacheRecord],
    candidates: dict[UUID, ScoreCacheCandidate],
    threshold: float,
) -> dict[UUID, ScoreCacheRecord]:
    merged = dict(current)
    for event_id, candidate in candidates.items():
        if candidate.stored_abs_final_score >= threshold:
            merged[event_id] = candidate.record
        else:
            merged.pop(event_id, None)
    return merged


def _drop_expired(
    records: dict[UUID, ScoreCacheRecord], cutoff: datetime
) -> dict[UUID, ScoreCacheRecord]:
    return {
        event_id: record
        for event_id, record in records.items()
        if record.event.aggregation_updated_at >= cutoff
    }


class ScoreCacheService:
    """Builds the versions of the Morning Brief cache from the scored Events."""

    def __init__(self, config: ScoreCacheConfig) -> None:
        self._event_repo = get_event_repository()
        self._event_score_repo = get_event_score_repository()
        self._score_cache_store = get_score_cache_store()
        self._score_cache_reader = get_score_cache_reader()
        self._config = config

    async def build_initial_version(self) -> None:
        """
        Build the first cache version from every recent scored Event, unless a version exists.
        """
        if await self._score_cache_store.get_current_version() is not None:
            return
        await self._build_full()

    async def _build_full(self) -> None:
        """
        Write a new version holding every scored Event that clears the noise threshold and is
        inside the retention window.
        """
        started = time.perf_counter()
        cutoff = datetime.now(UTC) - timedelta(days=self._config.retention_days)
        page_size = self._config.full_fetch_page_size
        scores = await self._event_score_repo.fetch_scores(page_size, cutoff)
        events: dict[UUID, Event] = {}
        # In pages, so no single query carries every scored Event's id.
        for start in range(0, len(scores), page_size):
            event_ids = [score.event_id for score in scores[start : start + page_size]]
            for event in await self._event_repo.fetch_events(event_ids):
                events[event.event_id] = event
        candidates = _build_candidate_records(scores, events, self._config.recency_decay_lambda)
        merged = _drop_expired(
            _incremental_merge({}, candidates, self._config.noise_filter_threshold), cutoff
        )
        sorted_records = sorted(merged.values(), key=ranking_key, reverse=True)
        await self._write_new_version(sorted_records, None, started)

    async def _write_new_version(
        self, sorted_records: list[ScoreCacheRecord], old_version: int | None, started: float
    ) -> None:
        """Store the records as a new version that replaces old_version as the current one."""
        new_version = await self._score_cache_store.incr_version_counter()
        events_json = json.dumps(
            [record.to_dict() for record in sorted_records], ensure_ascii=False
        )
        await self._score_cache_store.write_cache_version(
            new_version, events_json, datetime.now(UTC), old_version
        )
        self._score_cache_reader.hold_written_version(new_version, sorted_records)
        logger.info(
            "Cache: build completed",
            cache_version=new_version,
            records=len(sorted_records),
            latency_ms=(time.perf_counter() - started) * 1000,
        )


_score_cache_service: ScoreCacheService | None = None


def create_score_cache_service(config: ScoreCacheConfig) -> ScoreCacheService:
    """Create the ScoreCacheService and register it as this module's singleton."""
    global _score_cache_service
    _score_cache_service = ScoreCacheService(config)
    return _score_cache_service
