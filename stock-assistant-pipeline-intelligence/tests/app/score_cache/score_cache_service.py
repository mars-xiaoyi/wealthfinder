import json
from datetime import UTC, datetime, timedelta
from unittest import mock
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.config import ScoreCacheConfig
from app.models.entity_event import EventTypeEnum
from app.models.event import BriefSummary, EntitySource, Event
from app.models.event_score import EventScore, LLMScore, RuleScore
from app.models.versioned_metadata import VersionedMetadata
from app.persistent import event_repository as event_repository_module
from app.persistent import event_score_repository as event_score_repository_module
from app.persistent import score_cache_store as score_cache_store_module
from app.persistent.event_repository import EventRepository
from app.persistent.event_score_repository import EventScoreRepository
from app.persistent.score_cache_store import ScoreCacheStore
from app.score_cache import score_cache_service as score_cache_service_module
from app.score_cache.score_cache_service import (
    ScoreCacheEventDetail,
    ScoreCacheLLMScoreDetail,
    ScoreCacheRecord,
    ScoreCacheScoreDetail,
    ScoreCacheService,
)

CONFIG = ScoreCacheConfig(
    noise_filter_threshold=3.0,
    recency_decay_lambda=0.1,
    retention_days=90,
    full_fetch_page_size=2,
    top_k_default=20,
)
E1 = UUID("00000000-0000-0000-0000-0000000000e1")
E2 = UUID("00000000-0000-0000-0000-0000000000e2")
E3 = UUID("00000000-0000-0000-0000-0000000000e3")
E4 = UUID("00000000-0000-0000-0000-0000000000e4")
FIRST_SEEN_AT = datetime(2026, 9, 8, 1, 0, tzinfo=UTC)
LAST_SEEN_AT = datetime(2026, 9, 8, 3, 0, tzinfo=UTC)
# Long enough ago that recency has decayed to nothing, so display scores are exact, and well
# inside the 90-day retention window.
AGGREGATION_UPDATED_AT = datetime.now(UTC) - timedelta(days=30)
SCORED_AT = datetime(2026, 9, 8, 3, 0, 7, tzinfo=UTC)
RULE_SCORE = RuleScore(
    event_type_score=9.0,
    source_authority_score=9.0,
    sentiment_strength_score=6.4,
    source_heat_score=5.0,
)
SUMMARY = BriefSummary(
    summary_short="騰訊業績超預期",
    summary_full="騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
    key_numbers=["收入增長 12%"],
)


def _event(
    event_id: UUID,
    *,
    summarized: bool = True,
    aggregation_updated_at: datetime = AGGREGATION_UPDATED_AT,
) -> Event:
    """A stored Event; one not yet summarized has no secondary types either."""
    return Event(
        event_id=event_id,
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=EventTypeEnum.EARNINGS,
        first_seen_at=FIRST_SEEN_AT,
        last_seen_at=LAST_SEEN_AT,
        event_type_secondary=[EventTypeEnum.DIVIDEND] if summarized else None,
        source_list=[
            EntitySource("HKEX", "https://example.com/1", FIRST_SEEN_AT),
            EntitySource("MINGPAO", "https://example.com/2", LAST_SEEN_AT),
        ],
        brief_summary=VersionedMetadata("v1.0.0", SUMMARY) if summarized else None,
        aggregation_updated_at=aggregation_updated_at,
    )


def _score(
    event_id: UUID,
    abs_final_score: float,
    base_rule_score: float,
    direction: int,
    stock_impact_score: float,
) -> EventScore:
    return EventScore(
        score_id=UUID(int=event_id.int + 0x100),
        event_id=event_id,
        abs_final_score=abs_final_score,
        base_rule_score=base_rule_score,
        stock_impact_score=stock_impact_score,
        direction=direction,
        llm_fallback=False,
        rule_score_detail=VersionedMetadata("v1.0.0", RULE_SCORE),
        llm_score_detail=VersionedMetadata(
            "v1.2.0",
            LLMScore(stock_impact_score=stock_impact_score, adjustment_reason="業績勝預期"),
        ),
        scored_at=SCORED_AT,
        scored_aggregation_updated_at=AGGREGATION_UPDATED_AT,
        updated_at=SCORED_AT,
        created_at=SCORED_AT,
    )


def _record_json(
    event_id: UUID,
    *,
    abs_final_score: float,
    base_rule_score: float,
    stored_base_rule_score: float,
    direction: int,
    stock_impact_score: float,
    summarized: bool = True,
    aggregation_updated_at: datetime = AGGREGATION_UPDATED_AT,
) -> dict:
    return {
        "event_id": str(event_id),
        "exchange": "HKEX",
        "stock_code": "00700",
        "event_type_primary": "EARNINGS",
        "abs_final_score": pytest.approx(abs_final_score),
        "base_rule_score": pytest.approx(base_rule_score),
        "first_seen_at": "2026-09-08T01:00:00+00:00",
        "last_seen_at": "2026-09-08T03:00:00+00:00",
        "event": {
            "event_type_secondary": ["DIVIDEND"] if summarized else [],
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
            "summary_short": "騰訊業績超預期" if summarized else None,
            "summary_full": "騰訊季度收入按年增長，盈利勝預期。" if summarized else None,  # noqa: RUF001
            "key_numbers": ["收入增長 12%"] if summarized else [],
            "aggregation_updated_at": aggregation_updated_at.isoformat(),
        },
        "score": {
            "stock_impact_score": stock_impact_score,
            "llm_fallback": False,
            "rule_score_detail": {
                "event_type_score": 9.0,
                "source_authority_score": 9.0,
                "sentiment_strength_score": 6.4,
                "source_heat_score": 5.0,
            },
            "llm_score_detail": {
                "adjustment_reason": "業績勝預期",
                "score_version": "v1.2.0",
                "scored_at": "2026-09-08T03:00:07+00:00",
            },
            "stored_base_rule_score": stored_base_rule_score,
            "direction": direction,
        },
    }


@pytest.fixture(autouse=True)
def reset_singleton(monkeypatch):
    monkeypatch.setattr(score_cache_service_module, "_score_cache_service", None)


@pytest.fixture(autouse=True)
def event_repository(monkeypatch):
    """An EventRepository holding every Event it is asked for."""
    repo = AsyncMock(spec=EventRepository)
    repo.fetch_events.side_effect = lambda event_ids: [
        _event(event_id, summarized=event_id != E2) for event_id in event_ids
    ]
    monkeypatch.setattr(event_repository_module, "_event_repository", repo)
    return repo


@pytest.fixture(autouse=True)
def event_score_repository(monkeypatch):
    repo = AsyncMock(spec=EventScoreRepository)
    monkeypatch.setattr(event_score_repository_module, "_event_score_repository", repo)
    return repo


@pytest.fixture(autouse=True)
def cache_store(monkeypatch):
    """A ScoreCacheStore with no version built, handing out version 1 next."""
    store = AsyncMock(spec=ScoreCacheStore)
    store.get_current_version.return_value = None
    store.incr_version_counter.return_value = 1
    monkeypatch.setattr(score_cache_store_module, "_score_cache_store", store)
    return store


async def build_initial_version_success(event_repository, event_score_repository, cache_store):
    """Every scored Event at or above the threshold, by its stored score, ranked by its display
    score; the Events are read a page at a time."""
    event_score_repository.fetch_scores.return_value = [
        _score(E1, 6.0, 6.0, 1, 3.0),
        _score(E2, 3.0, 4.0, 1, 0.0),  # exactly the threshold, not summarized yet
        _score(E3, 2.9, 8.0, 1, 0.0),  # below the threshold, though its display score is not
        _score(E4, 4.5, 6.0, -1, -1.0),
    ]
    before = datetime.now(UTC)

    await ScoreCacheService(CONFIG).build_initial_version()

    event_score_repository.fetch_scores.assert_awaited_once()
    page_size, aggregation_updated_since = event_score_repository.fetch_scores.await_args.args
    assert page_size == 2
    window = timedelta(days=90)
    assert before - window <= aggregation_updated_since <= datetime.now(UTC) - window
    assert event_repository.fetch_events.await_args_list == [
        mock.call([E1, E2]),
        mock.call([E3, E4]),
    ]
    cache_store.incr_version_counter.assert_awaited_once_with()
    cache_store.write_cache_version.assert_awaited_once()
    version, events_json, updated_at, old_version = cache_store.write_cache_version.await_args.args
    assert version == 1
    assert old_version is None
    assert before <= updated_at <= datetime.now(UTC)
    assert json.loads(events_json) == [
        _record_json(
            E1,
            abs_final_score=6.0,
            base_rule_score=6.0,
            stored_base_rule_score=6.0,
            direction=1,
            stock_impact_score=3.0,
        ),
        _record_json(
            E4,
            abs_final_score=4.68,
            base_rule_score=-6.0,
            stored_base_rule_score=6.0,
            direction=-1,
            stock_impact_score=-1.0,
        ),
        _record_json(
            E2,
            abs_final_score=2.68,
            base_rule_score=4.0,
            stored_base_rule_score=4.0,
            direction=1,
            stock_impact_score=0.0,
            summarized=False,
        ),
    ]
    assert "騰訊業績超預期" in events_json


async def build_initial_version_retention_window(
    event_repository, event_score_repository, cache_store
):
    """An Event last aggregated more than 90 days ago is left out, however high its score."""
    expired_at = datetime.now(UTC) - timedelta(days=91)
    kept_at = datetime.now(UTC) - timedelta(days=89)
    event_score_repository.fetch_scores.return_value = [
        _score(E1, 9.0, 6.0, 1, 3.0),
        _score(E2, 4.0, 6.0, 1, 0.0),
    ]
    event_repository.fetch_events.side_effect = lambda event_ids: [
        _event(E1, aggregation_updated_at=expired_at),
        _event(E2, aggregation_updated_at=kept_at),
    ]

    await ScoreCacheService(CONFIG).build_initial_version()

    _version, events_json, _updated_at, _old_version = (
        cache_store.write_cache_version.await_args.args
    )
    assert json.loads(events_json) == [
        _record_json(
            E2,
            abs_final_score=4.02,
            base_rule_score=6.0,
            stored_base_rule_score=6.0,
            direction=1,
            stock_impact_score=0.0,
            aggregation_updated_at=kept_at,
        )
    ]


async def build_initial_version_no_scores(event_repository, event_score_repository, cache_store):
    """No scored Event still builds a version, an empty one."""
    event_score_repository.fetch_scores.return_value = []

    await ScoreCacheService(CONFIG).build_initial_version()

    event_repository.fetch_events.assert_not_awaited()
    cache_store.write_cache_version.assert_awaited_once()
    version, events_json, _updated_at, old_version = cache_store.write_cache_version.await_args.args
    assert (version, events_json, old_version) == (1, "[]", None)


async def build_initial_version_existing_version(
    event_repository, event_score_repository, cache_store
):
    """A version that survived a restart is kept."""
    cache_store.get_current_version.return_value = 3

    await ScoreCacheService(CONFIG).build_initial_version()

    event_score_repository.fetch_scores.assert_not_awaited()
    event_repository.fetch_events.assert_not_awaited()
    cache_store.incr_version_counter.assert_not_awaited()
    cache_store.write_cache_version.assert_not_awaited()


def score_cache_record_from_dict_round_trip():
    """A record read back from its stored JSON equals the record written."""
    record = ScoreCacheRecord(
        event_id=E1,
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=EventTypeEnum.EARNINGS,
        abs_final_score=6.2,
        base_rule_score=-5.1,
        first_seen_at=FIRST_SEEN_AT,
        last_seen_at=LAST_SEEN_AT,
        event=ScoreCacheEventDetail(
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
        ),
        score=ScoreCacheScoreDetail(
            stock_impact_score=-3.5,
            llm_fallback=True,
            rule_score_detail=RULE_SCORE,
            llm_score_detail=ScoreCacheLLMScoreDetail(
                adjustment_reason="業績勝預期", score_version="v1.2.0", scored_at=SCORED_AT
            ),
            stored_base_rule_score=7.3,
            direction=-1,
        ),
    )

    stored = json.loads(json.dumps(record.to_dict(), ensure_ascii=False))

    assert ScoreCacheRecord.from_dict(stored) == record


def create_score_cache_service_success():
    service = score_cache_service_module.create_score_cache_service(CONFIG)

    assert isinstance(service, ScoreCacheService)
