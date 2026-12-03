from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.models.entity_event import EventTypeEnum
from app.models.event_score import RuleScore
from app.score_cache import recency_helper
from app.score_cache.recency_helper import RecencyScore
from app.score_cache.score_cache_service import (
    ScoreCacheEventDetail,
    ScoreCacheLLMScoreDetail,
    ScoreCacheRecord,
    ScoreCacheScoreDetail,
)

SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("direction", "stock_impact_score", "expected"),
    [
        # recency 10 * e^-1 = 3.678794, 20% of it added: 6.735759
        pytest.param(1, 2.0, RecencyScore(6.735759, 5.832958), id="positive"),
        pytest.param(-1, -2.0, RecencyScore(-6.735759, 5.832958), id="negative"),
        pytest.param(-1, 2.0, RecencyScore(-6.735759, 3.192958), id="opposite_impact"),
    ],
)
def apply_recency_success(direction, stock_impact_score, expected):
    """Ten hours old at a decay rate of 0.1 per hour."""
    updated_at = datetime.now(UTC) - timedelta(hours=10)

    result = recency_helper.apply_recency(updated_at, 6.0, direction, stock_impact_score, 0.1)

    assert result.base_rule_score == pytest.approx(expected.base_rule_score, abs=1e-5)
    assert result.abs_final_score == pytest.approx(expected.abs_final_score, abs=1e-5)


def apply_recency_just_updated():
    """A just-updated Event gets the full recency share: 20% of 10."""
    result = recency_helper.apply_recency(datetime.now(UTC), 5.0, 1, 0.0, 0.1)

    assert result.base_rule_score == pytest.approx(7.0, abs=1e-5)
    assert result.abs_final_score == pytest.approx(4.69, abs=1e-5)


def apply_recency_long_ago():
    """Recency decays away: only the stored score is left."""
    result = recency_helper.apply_recency(datetime.now(UTC) - timedelta(days=30), 5.0, -1, 0.0, 0.1)

    assert result.base_rule_score == pytest.approx(-5.0, abs=1e-5)
    assert result.abs_final_score == pytest.approx(3.35, abs=1e-5)


def _record(
    abs_final_score: float = 5.0,
    base_rule_score: float = 6.0,
    last_seen_at: datetime = SEEN_AT,
    first_seen_at: datetime = SEEN_AT,
) -> ScoreCacheRecord:
    return ScoreCacheRecord(
        event_id=UUID(int=1),
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=EventTypeEnum.EARNINGS,
        abs_final_score=abs_final_score,
        base_rule_score=base_rule_score,
        first_seen_at=first_seen_at,
        last_seen_at=last_seen_at,
        event=ScoreCacheEventDetail(
            event_type_secondary=[],
            source_count=1,
            source_list=[],
            summary_short=None,
            summary_full=None,
            key_numbers=[],
            aggregation_updated_at=SEEN_AT,
        ),
        score=ScoreCacheScoreDetail(
            stock_impact_score=0.0,
            llm_fallback=False,
            rule_score_detail=RuleScore(9.0, 9.0, 6.4, 5.0),
            llm_score_detail=ScoreCacheLLMScoreDetail("業績勝預期", "v1.2.0", SEEN_AT),
            stored_base_rule_score=6.0,
            direction=1,
        ),
    )


@pytest.mark.parametrize(
    ("higher", "lower"),
    [
        pytest.param({"abs_final_score": 5.1}, {"abs_final_score": 5.0}, id="abs_final_score"),
        pytest.param(
            {"abs_final_score": 5.0, "base_rule_score": 6.1},
            {"abs_final_score": 5.0, "base_rule_score": 6.0},
            id="base_rule_score",
        ),
        pytest.param(
            {"base_rule_score": -6.1},
            {"base_rule_score": 6.0},
            id="base_rule_score_magnitude",
        ),
        pytest.param(
            {"last_seen_at": SEEN_AT + timedelta(minutes=1)},
            {"last_seen_at": SEEN_AT},
            id="last_seen_at",
        ),
        pytest.param(
            {"first_seen_at": SEEN_AT + timedelta(minutes=1)},
            {"first_seen_at": SEEN_AT},
            id="first_seen_at",
        ),
    ],
)
def ranking_key_success(higher, lower):
    """Each key decides only when every key before it ties."""
    first, second = _record(**higher), _record(**lower)

    ranked = sorted([second, first], key=recency_helper.ranking_key, reverse=True)

    assert ranked == [first, second]


def ranking_key_earlier_keys_win():
    """A higher abs_final_score ranks first, whatever the later keys say."""
    first = _record(abs_final_score=5.1)
    second = _record(
        abs_final_score=5.0,
        base_rule_score=9.0,
        last_seen_at=SEEN_AT + timedelta(days=1),
        first_seen_at=SEEN_AT + timedelta(days=1),
    )

    ranked = sorted([second, first], key=recency_helper.ranking_key, reverse=True)

    assert ranked == [first, second]
