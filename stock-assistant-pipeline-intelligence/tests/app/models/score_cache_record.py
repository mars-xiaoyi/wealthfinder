import json
from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError
from app.models import score_cache_record as score_cache_record_module
from app.models.entity_event import EventTypeEnum
from app.models.event import EntitySource
from app.models.event_score import RuleScore
from app.models.score_cache_record import (
    ScoreCacheEventDetail,
    ScoreCacheLLMScoreDetail,
    ScoreCacheRecord,
    ScoreCacheScoreDetail,
)

FIRST_SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)
LAST_SEEN_AT = datetime(2026, 9, 8, 3, 0, tzinfo=UTC)
AGGREGATION_UPDATED_AT = datetime(2026, 9, 8, 3, 0, 1, tzinfo=UTC)
SCORED_AT = datetime(2026, 9, 8, 3, 0, 7, tzinfo=UTC)

EVENT_DETAIL = ScoreCacheEventDetail(
    event_type_secondary=[EventTypeEnum.DIVIDEND, EventTypeEnum.BUYBACK],
    source_count=2,
    source_list=[
        EntitySource("HKEX", "https://example.com/1", FIRST_SEEN_AT),
        EntitySource("MINGPAO", "https://example.com/2", LAST_SEEN_AT),
    ],
    summary_short="騰訊業績超預期",
    summary_full="騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
    key_numbers=["收入增長 12%"],
    aggregation_updated_at=AGGREGATION_UPDATED_AT,
)
EVENT_DETAIL_VALUES = {
    "event_type_secondary": ["DIVIDEND", "BUYBACK"],
    "source_count": 2,
    "source_list": [
        {
            "source_name": "HKEX",
            "url": "https://example.com/1",
            "published_at": "2026-09-08T01:00:00+00:00",
        },
        {
            "source_name": "MINGPAO",
            "url": "https://example.com/2",
            "published_at": "2026-09-08T03:00:00+00:00",
        },
    ],
    "summary_short": "騰訊業績超預期",
    "summary_full": "騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
    "key_numbers": ["收入增長 12%"],
    "aggregation_updated_at": "2026-09-08T03:00:01+00:00",
}
LLM_SCORE_DETAIL = ScoreCacheLLMScoreDetail(
    adjustment_reason="業績勝預期", score_version="v1.2.0", scored_at=SCORED_AT
)
LLM_SCORE_DETAIL_VALUES = {
    "adjustment_reason": "業績勝預期",
    "score_version": "v1.2.0",
    "scored_at": "2026-09-08T03:00:07+00:00",
}
SCORE_DETAIL = ScoreCacheScoreDetail(
    stock_impact_score=-3.5,
    llm_fallback=True,
    rule_score_detail=RuleScore(
        event_type_score=9.0,
        source_authority_score=9.0,
        sentiment_strength_score=6.4,
        source_heat_score=5.0,
    ),
    llm_score_detail=LLM_SCORE_DETAIL,
    stored_base_rule_score=7.3,
    direction=-1,
)
SCORE_DETAIL_VALUES = {
    "stock_impact_score": -3.5,
    "llm_fallback": True,
    "rule_score_detail": {
        "event_type_score": 9.0,
        "source_authority_score": 9.0,
        "sentiment_strength_score": 6.4,
        "source_heat_score": 5.0,
    },
    "llm_score_detail": LLM_SCORE_DETAIL_VALUES,
    "stored_base_rule_score": 7.3,
    "direction": -1,
}
RECORD = ScoreCacheRecord(
    event_id=UUID("00000000-0000-0000-0000-0000000000e1"),
    exchange="HKEX",
    stock_code="00700",
    event_type_primary=EventTypeEnum.EARNINGS,
    abs_final_score=6.2,
    base_rule_score=-5.1,
    first_seen_at=FIRST_SEEN_AT,
    last_seen_at=LAST_SEEN_AT,
    event=EVENT_DETAIL,
    score=SCORE_DETAIL,
)
RECORD_VALUES = {
    "event_id": "00000000-0000-0000-0000-0000000000e1",
    "exchange": "HKEX",
    "stock_code": "00700",
    "event_type_primary": "EARNINGS",
    "abs_final_score": 6.2,
    "base_rule_score": -5.1,
    "first_seen_at": "2026-09-08T01:00:00+00:00",
    "last_seen_at": "2026-09-08T03:00:00+00:00",
    "event": EVENT_DETAIL_VALUES,
    "score": SCORE_DETAIL_VALUES,
}


def score_cache_event_detail_to_dict_success():
    assert json.loads(json.dumps(EVENT_DETAIL.to_dict(), ensure_ascii=False)) == EVENT_DETAIL_VALUES


def score_cache_event_detail_from_dict_success():
    assert ScoreCacheEventDetail.from_dict(EVENT_DETAIL_VALUES) == EVENT_DETAIL


def score_cache_llm_score_detail_to_dict_success():
    assert (
        json.loads(json.dumps(LLM_SCORE_DETAIL.to_dict(), ensure_ascii=False))
        == LLM_SCORE_DETAIL_VALUES
    )


def score_cache_llm_score_detail_from_dict_success():
    assert ScoreCacheLLMScoreDetail.from_dict(LLM_SCORE_DETAIL_VALUES) == LLM_SCORE_DETAIL


def score_cache_score_detail_to_dict_success():
    assert json.loads(json.dumps(SCORE_DETAIL.to_dict(), ensure_ascii=False)) == SCORE_DETAIL_VALUES


def score_cache_score_detail_from_dict_success():
    assert ScoreCacheScoreDetail.from_dict(SCORE_DETAIL_VALUES) == SCORE_DETAIL


def score_cache_record_to_dict_success():
    assert json.loads(json.dumps(RECORD.to_dict(), ensure_ascii=False)) == RECORD_VALUES


def score_cache_record_from_dict_success():
    assert ScoreCacheRecord.from_dict(RECORD_VALUES) == RECORD


def parse_score_cache_records_success():
    assert score_cache_record_module.parse_score_cache_records(
        7, json.dumps([RECORD_VALUES, RECORD_VALUES])
    ) == [RECORD, RECORD]


@pytest.mark.parametrize(
    ("stored", "cause"),
    [
        pytest.param("[{", json.JSONDecodeError, id="not_json"),
        pytest.param('[{"event_id": "not-a-uuid"}]', ValueError, id="invalid_value"),
        pytest.param(
            '[{"event_id": "00000000-0000-0000-0000-00000000000a"}]', KeyError, id="missing_key"
        ),
        pytest.param("[1]", TypeError, id="not_a_record"),
        pytest.param('[{"event_id": 5}]', AttributeError, id="wrong_type"),
    ],
)
def parse_score_cache_records_unparsable(stored, cause):
    with pytest.raises(ParseError) as exc_info:
        score_cache_record_module.parse_score_cache_records(7, stored)

    assert exc_info.value.error_code == "COMMON-6000"
    assert exc_info.value.category is ErrorCategory.SCORE_CACHE
    assert type(exc_info.value.__cause__) is cause
