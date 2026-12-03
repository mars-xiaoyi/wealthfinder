import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.common.score_helper import compute_abs_final_score

if TYPE_CHECKING:
    # score_cache_service imports this module, so the record type is imported for typing only.
    from app.score_cache.score_cache_service import ScoreCacheRecord


@dataclass(frozen=True)
class RecencyScore:
    """An Event's display scores, with recency applied as of now."""

    base_rule_score: float  # signed
    abs_final_score: float


def apply_recency(
    aggregation_updated_at: datetime,
    stored_base_rule_score: float,
    direction: int,
    stock_impact_score: float,
    decay_lambda: float,
) -> RecencyScore:
    """Return the Event's scores with recency applied as of now, from its stored scores."""
    hours_elapsed = (datetime.now(UTC) - aggregation_updated_at).total_seconds() / 3600
    recency_score = 10 * math.exp(-decay_lambda * hours_elapsed)
    base_rule_score = (stored_base_rule_score + recency_score * 0.20) * direction
    return RecencyScore(
        base_rule_score, compute_abs_final_score(base_rule_score, stock_impact_score)
    )


@dataclass(frozen=True, order=True)
class ScoreSortKey:
    """A record's Morning Brief rank: compared field by field, in this order."""

    abs_final_score: float
    abs_base_rule_score: float
    last_seen_at: datetime
    first_seen_at: datetime


def ranking_key(record: "ScoreCacheRecord") -> ScoreSortKey:
    """Return the record's Morning Brief sort key, to be sorted in descending order."""
    return ScoreSortKey(
        abs_final_score=record.abs_final_score,
        abs_base_rule_score=abs(record.base_rule_score),
        last_seen_at=record.last_seen_at,
        first_seen_at=record.first_seen_at,
    )
