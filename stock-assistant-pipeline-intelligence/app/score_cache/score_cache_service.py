import dataclasses
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from app.config import ScoreCacheConfig
from app.logger import get_logger
from app.models.entity_event import EventTypeEnum
from app.models.event import EntitySource, Event
from app.models.event_score import EventScore, RuleScore
from app.persistent.event_repository import get_event_repository
from app.persistent.event_score_repository import get_event_score_repository
from app.persistent.score_cache_store import get_score_cache_store
from app.score_cache.recency_helper import RecencyScore, apply_recency, ranking_key

logger = get_logger(__name__)


@dataclass
class ScoreCacheEventDetail:
    event_type_secondary: list[EventTypeEnum]
    source_count: int
    source_list: list[EntitySource]
    summary_short: str | None
    summary_full: str | None
    key_numbers: list[str]
    aggregation_updated_at: datetime  # internal: input to recompute recency

    def to_dict(self) -> dict[str, object]:
        """Return the detail as JSON-ready values."""
        return {
            "event_type_secondary": self.event_type_secondary,
            "source_count": self.source_count,
            "source_list": [
                {
                    "source_name": source.source_name,
                    "url": source.url,
                    "published_at": source.published_at.isoformat(),
                }
                for source in self.source_list
            ],
            "summary_short": self.summary_short,
            "summary_full": self.summary_full,
            "key_numbers": self.key_numbers,
            "aggregation_updated_at": self.aggregation_updated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, values: dict[str, Any]) -> "ScoreCacheEventDetail":
        """Return the detail from values in the form to_dict() returns."""
        return cls(
            event_type_secondary=[EventTypeEnum(value) for value in values["event_type_secondary"]],
            source_count=values["source_count"],
            source_list=[
                EntitySource(
                    source_name=source["source_name"],
                    url=source["url"],
                    published_at=datetime.fromisoformat(source["published_at"]),
                )
                for source in values["source_list"]
            ],
            summary_short=values["summary_short"],
            summary_full=values["summary_full"],
            key_numbers=values["key_numbers"],
            aggregation_updated_at=datetime.fromisoformat(values["aggregation_updated_at"]),
        )


@dataclass
class ScoreCacheLLMScoreDetail:
    adjustment_reason: str
    score_version: str
    scored_at: datetime

    def to_dict(self) -> dict[str, object]:
        """Return the detail as JSON-ready values."""
        return {
            "adjustment_reason": self.adjustment_reason,
            "score_version": self.score_version,
            "scored_at": self.scored_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, values: dict[str, Any]) -> "ScoreCacheLLMScoreDetail":
        """Return the detail from values in the form to_dict() returns."""
        return cls(
            adjustment_reason=values["adjustment_reason"],
            score_version=values["score_version"],
            scored_at=datetime.fromisoformat(values["scored_at"]),
        )


@dataclass
class ScoreCacheScoreDetail:
    stock_impact_score: float
    llm_fallback: bool
    rule_score_detail: RuleScore
    llm_score_detail: ScoreCacheLLMScoreDetail
    stored_base_rule_score: float  # internal: unsigned, without recency
    direction: int  # internal: input to recompute recency

    def to_dict(self) -> dict[str, object]:
        """Return the detail as JSON-ready values."""
        return {
            "stock_impact_score": self.stock_impact_score,
            "llm_fallback": self.llm_fallback,
            "rule_score_detail": dataclasses.asdict(self.rule_score_detail),
            "llm_score_detail": self.llm_score_detail.to_dict(),
            "stored_base_rule_score": self.stored_base_rule_score,
            "direction": self.direction,
        }

    @classmethod
    def from_dict(cls, values: dict[str, Any]) -> "ScoreCacheScoreDetail":
        """Return the detail from values in the form to_dict() returns."""
        return cls(
            stock_impact_score=values["stock_impact_score"],
            llm_fallback=values["llm_fallback"],
            rule_score_detail=RuleScore(**values["rule_score_detail"]),
            llm_score_detail=ScoreCacheLLMScoreDetail.from_dict(values["llm_score_detail"]),
            stored_base_rule_score=values["stored_base_rule_score"],
            direction=values["direction"],
        )


@dataclass
class ScoreCacheRecord:
    """One Event in the Morning Brief cache, with its display scores and the stored inputs
    their recency is recomputed from."""

    event_id: UUID
    exchange: str
    stock_code: str
    event_type_primary: EventTypeEnum
    abs_final_score: float  # with recency
    base_rule_score: float  # signed, with recency
    first_seen_at: datetime
    last_seen_at: datetime
    event: ScoreCacheEventDetail
    score: ScoreCacheScoreDetail

    def to_dict(self) -> dict[str, object]:
        """Return the record as JSON-ready values."""
        return {
            "event_id": str(self.event_id),
            "exchange": self.exchange,
            "stock_code": self.stock_code,
            "event_type_primary": self.event_type_primary,
            "abs_final_score": self.abs_final_score,
            "base_rule_score": self.base_rule_score,
            "first_seen_at": self.first_seen_at.isoformat(),
            "last_seen_at": self.last_seen_at.isoformat(),
            "event": self.event.to_dict(),
            "score": self.score.to_dict(),
        }

    @classmethod
    def from_dict(cls, values: dict[str, Any]) -> "ScoreCacheRecord":
        """Return the record from values in the form to_dict() returns."""
        return cls(
            event_id=UUID(values["event_id"]),
            exchange=values["exchange"],
            stock_code=values["stock_code"],
            event_type_primary=EventTypeEnum(values["event_type_primary"]),
            abs_final_score=values["abs_final_score"],
            base_rule_score=values["base_rule_score"],
            first_seen_at=datetime.fromisoformat(values["first_seen_at"]),
            last_seen_at=datetime.fromisoformat(values["last_seen_at"]),
            event=ScoreCacheEventDetail.from_dict(values["event"]),
            score=ScoreCacheScoreDetail.from_dict(values["score"]),
        )


@dataclass
class ScoreCacheCandidate:
    """A record to merge into the cache, with the stored score its inclusion is decided on."""

    record: ScoreCacheRecord
    stored_abs_final_score: float  # without recency


def _to_cache_record(event: Event, score: EventScore, recency: RecencyScore) -> ScoreCacheRecord:
    # Set on every stored Event.
    assert event.source_list is not None and event.source_count is not None
    assert event.aggregation_updated_at is not None
    brief = event.brief_summary.output if event.brief_summary is not None else None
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
            summary_short=brief.summary_short if brief is not None else None,
            summary_full=brief.summary_full if brief is not None else None,
            key_numbers=brief.key_numbers if brief is not None else [],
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
