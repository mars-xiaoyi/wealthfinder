import dataclasses
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError
from app.models.entity_event import EventTypeEnum
from app.models.event import EntitySource
from app.models.event_score import RuleScore


@dataclass
class ScoreCacheEventDetail:
    event_type_secondary: list[EventTypeEnum]
    source_count: int
    source_list: list[EntitySource]
    summary_short: str
    summary_full: str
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


def parse_score_cache_records(version: int, raw: str) -> list[ScoreCacheRecord]:
    """
    Return the records of the cache version stored as raw JSON.
    Error raised when the stored version isn't in the form the build writes.
    """
    try:
        return [ScoreCacheRecord.from_dict(values) for values in json.loads(raw)]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ParseError(
            f"cache version {version} could not be parsed: {exc!r}",
            category=ErrorCategory.SCORE_CACHE,
        ) from exc
