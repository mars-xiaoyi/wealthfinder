import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest import mock
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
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
from app.score_cache import score_cache_reader as score_cache_reader_module
from app.score_cache import score_cache_service as score_cache_service_module
from app.score_cache.score_cache_reader import ScoreCacheReader
from app.score_cache.score_cache_service import ScoreCacheService

CONFIG = ScoreCacheConfig(
    batch_timeout_ms=5000,
    max_retry=3,
    orphan_cleanup_interval_s=3600,
    noise_filter_threshold=3.0,
    recency_decay_lambda=0.1,
    retention_days=90,
    full_fetch_page_size=2,
    top_k_default=20,
    consumer_name="sapi-cache-1",
)
E1 = UUID("00000000-0000-0000-0000-0000000000e1")
E2 = UUID("00000000-0000-0000-0000-0000000000e2")
E3 = UUID("00000000-0000-0000-0000-0000000000e3")
E4 = UUID("00000000-0000-0000-0000-0000000000e4")
E5 = UUID("00000000-0000-0000-0000-0000000000e5")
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
    secondary_types: bool = True,
    aggregation_updated_at: datetime = AGGREGATION_UPDATED_AT,
) -> Event:
    return Event(
        event_id=event_id,
        exchange="HKEX",
        stock_code="00700",
        event_type_primary=EventTypeEnum.EARNINGS,
        first_seen_at=FIRST_SEEN_AT,
        last_seen_at=LAST_SEEN_AT,
        event_type_secondary=[EventTypeEnum.DIVIDEND] if secondary_types else None,
        source_list=[
            EntitySource("HKEX", "https://example.com/1", FIRST_SEEN_AT),
            EntitySource("MINGPAO", "https://example.com/2", LAST_SEEN_AT),
        ],
        brief_summary=VersionedMetadata("v1.0.0", SUMMARY),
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
    secondary_types: bool = True,
    aggregation_updated_at: datetime = AGGREGATION_UPDATED_AT,
) -> dict:
    """A record as stored, with its display scores compared approximately."""
    record = _stored_record_json(
        event_id,
        abs_final_score=abs_final_score,
        base_rule_score=base_rule_score,
        stored_base_rule_score=stored_base_rule_score,
        direction=direction,
        stock_impact_score=stock_impact_score,
        secondary_types=secondary_types,
        aggregation_updated_at=aggregation_updated_at,
    )
    record["abs_final_score"] = pytest.approx(abs_final_score)
    record["base_rule_score"] = pytest.approx(base_rule_score)
    return record


def _stored_record_json(
    event_id: UUID,
    *,
    abs_final_score: float,
    base_rule_score: float,
    stored_base_rule_score: float,
    direction: int,
    stock_impact_score: float,
    secondary_types: bool = True,
    aggregation_updated_at: datetime = AGGREGATION_UPDATED_AT,
) -> dict:
    return {
        "event_id": str(event_id),
        "exchange": "HKEX",
        "stock_code": "00700",
        "event_type_primary": "EARNINGS",
        "abs_final_score": abs_final_score,
        "base_rule_score": base_rule_score,
        "first_seen_at": "2026-09-08T01:00:00+00:00",
        "last_seen_at": "2026-09-08T03:00:00+00:00",
        "event": {
            "event_type_secondary": ["DIVIDEND"] if secondary_types else [],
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


async def _run_cleanup(sweeps: int) -> AsyncMock:
    """Run orphan_cleanup_loop() for the given number of sweeps, then cancel it at the next
    wait. Returns the patched asyncio.sleep, so its awaits can be checked."""
    sleep = AsyncMock(side_effect=[*[None] * sweeps, asyncio.CancelledError()])
    with mock.patch("asyncio.sleep", new=sleep), pytest.raises(asyncio.CancelledError):
        await ScoreCacheService(CONFIG).orphan_cleanup_loop()
    return sleep


@pytest.fixture(autouse=True)
def reset_singleton(monkeypatch):
    monkeypatch.setattr(score_cache_service_module, "_score_cache_service", None)


@pytest.fixture(autouse=True)
def event_repository(monkeypatch):
    """An EventRepository holding every Event it is asked for."""
    repo = AsyncMock(spec=EventRepository)
    repo.fetch_events.side_effect = lambda event_ids: [
        _event(event_id, secondary_types=event_id != E2) for event_id in event_ids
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


@pytest.fixture(autouse=True)
def cache_reader(monkeypatch):
    reader = MagicMock(spec=ScoreCacheReader)
    monkeypatch.setattr(score_cache_reader_module, "_score_cache_reader", reader)
    return reader


async def build_initial_version_success(
    event_repository, event_score_repository, cache_store, cache_reader
):
    """Every scored Event at or above the threshold, by its stored score, ranked by its display
    score; the Events are read a page at a time."""
    event_score_repository.fetch_scores.return_value = [
        _score(E1, 6.0, 6.0, 1, 3.0),
        _score(E2, 3.0, 4.0, 1, 0.0),  # exactly the threshold, no secondary types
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
            secondary_types=False,
        ),
    ]
    assert "騰訊業績超預期" in events_json
    cache_reader.hold_written_version.assert_called_once()
    held_version, held_records = cache_reader.hold_written_version.call_args.args
    assert held_version == 1
    assert [record.to_dict() for record in held_records] == json.loads(events_json)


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


async def build_initial_version_no_scores(
    event_repository, event_score_repository, cache_store, cache_reader
):
    """No scored Event still builds a version, an empty one."""
    event_score_repository.fetch_scores.return_value = []

    await ScoreCacheService(CONFIG).build_initial_version()

    event_repository.fetch_events.assert_not_awaited()
    cache_store.write_cache_version.assert_awaited_once()
    version, events_json, _updated_at, old_version = cache_store.write_cache_version.await_args.args
    assert (version, events_json, old_version) == (1, "[]", None)
    cache_reader.hold_written_version.assert_called_once_with(1, [])


async def build_initial_version_write_failed(event_score_repository, cache_store, cache_reader):
    """A version that failed to be written is never handed to the reader."""
    event_score_repository.fetch_scores.return_value = []
    cache_store.write_cache_version.side_effect = ServiceUnavailableError(
        "Redis state connection error", category=ErrorCategory.REDIS
    )

    with pytest.raises(ServiceUnavailableError):
        await ScoreCacheService(CONFIG).build_initial_version()

    cache_reader.hold_written_version.assert_not_called()


async def build_initial_version_existing_version(
    event_repository, event_score_repository, cache_store, cache_reader
):
    """A version that survived a restart is kept."""
    cache_store.get_current_version.return_value = 3

    await ScoreCacheService(CONFIG).build_initial_version()

    event_score_repository.fetch_scores.assert_not_awaited()
    event_repository.fetch_events.assert_not_awaited()
    cache_store.incr_version_counter.assert_not_awaited()
    cache_store.write_cache_version.assert_not_awaited()
    cache_reader.hold_written_version.assert_not_called()


@pytest.fixture
def current_version(cache_store):
    """Version 4 is current, with E1, E2 and E3 cached; version 5 is handed out next. The
    stored display scores are stale, from an earlier recency."""
    cache_store.get_current_version.return_value = 4
    cache_store.incr_version_counter.return_value = 5
    cache_store.read_cache_version.return_value = json.dumps(
        [
            _stored_record_json(
                E1,
                abs_final_score=9.9,
                base_rule_score=9.9,
                stored_base_rule_score=6.0,
                direction=1,
                stock_impact_score=3.0,
            ),
            _stored_record_json(
                E2,
                abs_final_score=9.8,
                base_rule_score=9.8,
                stored_base_rule_score=4.0,
                direction=1,
                stock_impact_score=0.0,
            ),
            _stored_record_json(
                E3,
                abs_final_score=9.7,
                base_rule_score=9.7,
                stored_base_rule_score=6.0,
                direction=1,
                stock_impact_score=0.0,
            ),
        ]
    )
    return cache_store


async def build_new_version_success(
    event_repository, event_score_repository, current_version, cache_reader
):
    """The batch's Events at or above the threshold replace or join the cached ones, those below
    leave the cache or stay out of it; every other cached Event stays, with its recency
    recomputed from its stored scores; only the batch is read from the database."""
    event_score_repository.fetch_scores_by_ids.return_value = [
        _score(E2, 5.0, 7.0, -1, -1.0),  # cached: replaced
        _score(E3, 2.0, 3.0, 1, 0.0),  # cached, now below the threshold: removed
        _score(E4, 4.5, 6.0, 1, 1.0),  # not cached: inserted
        _score(E5, 2.9, 8.0, 1, 0.0),  # not cached, below the threshold: ignored
    ]
    before = datetime.now(UTC)

    version_written = await ScoreCacheService(CONFIG).build_new_version([E2, E3, E4, E5])

    assert version_written == 5
    current_version.read_cache_version.assert_awaited_once_with(4)
    event_score_repository.fetch_scores_by_ids.assert_awaited_once_with([E2, E3, E4, E5])
    event_score_repository.fetch_scores.assert_not_awaited()
    event_repository.fetch_events.assert_awaited_once_with([E2, E3, E4, E5])
    current_version.write_cache_version.assert_awaited_once()
    version, events_json, updated_at, old_version = (
        current_version.write_cache_version.await_args.args
    )
    assert (version, old_version) == (5, 4)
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
            E2,
            abs_final_score=5.35,
            base_rule_score=-7.0,
            stored_base_rule_score=7.0,
            direction=-1,
            stock_impact_score=-1.0,
            secondary_types=False,
        ),
        _record_json(
            E4,
            abs_final_score=4.68,
            base_rule_score=6.0,
            stored_base_rule_score=6.0,
            direction=1,
            stock_impact_score=1.0,
        ),
    ]
    cache_reader.hold_written_version.assert_called_once()
    held_version, held_records = cache_reader.hold_written_version.call_args.args
    assert held_version == 5
    assert [record.to_dict() for record in held_records] == json.loads(events_json)


async def build_new_version_retention_window(event_score_repository, current_version):
    """Every cached Event last aggregated more than 90 days ago leaves the cache, whether or not
    it is in the batch."""
    expired_at = datetime.now(UTC) - timedelta(days=91)
    current_version.read_cache_version.return_value = json.dumps(
        [
            _stored_record_json(
                E1,
                abs_final_score=6.0,
                base_rule_score=6.0,
                stored_base_rule_score=6.0,
                direction=1,
                stock_impact_score=3.0,
                aggregation_updated_at=expired_at,
            ),
            _stored_record_json(
                E2,
                abs_final_score=2.68,
                base_rule_score=4.0,
                stored_base_rule_score=4.0,
                direction=1,
                stock_impact_score=0.0,
            ),
        ]
    )
    event_score_repository.fetch_scores_by_ids.return_value = []

    await ScoreCacheService(CONFIG).build_new_version([E3])

    _version, events_json, _updated_at, _old_version = (
        current_version.write_cache_version.await_args.args
    )
    assert json.loads(events_json) == [
        _record_json(
            E2,
            abs_final_score=2.68,
            base_rule_score=4.0,
            stored_base_rule_score=4.0,
            direction=1,
            stock_impact_score=0.0,
        )
    ]


@pytest.mark.parametrize(
    ("current", "stored"),
    [
        pytest.param(None, None, id="never_built"),
        pytest.param(4, None, id="current_version_missing"),
        pytest.param(4, '[{"event_id": "not-a-uuid"}]', id="current_version_unparsable"),
    ],
)
async def build_new_version_no_current_version(
    event_repository, event_score_repository, cache_store, cache_reader, current, stored
):
    """Without a current version to merge into, every scored Event is read, not only the
    batch's."""
    cache_store.get_current_version.return_value = current
    cache_store.read_cache_version.return_value = stored
    event_score_repository.fetch_scores.return_value = [
        _score(E1, 6.0, 6.0, 1, 3.0),
        _score(E2, 3.0, 4.0, 1, 0.0),
    ]

    version_written = await ScoreCacheService(CONFIG).build_new_version([E2])

    assert version_written == 1
    event_score_repository.fetch_scores.assert_awaited_once()
    event_score_repository.fetch_scores_by_ids.assert_not_awaited()
    event_repository.fetch_events.assert_awaited_once_with([E1, E2])
    version, events_json, _updated_at, old_version = cache_store.write_cache_version.await_args.args
    assert (version, old_version) == (1, None)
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
            E2,
            abs_final_score=2.68,
            base_rule_score=4.0,
            stored_base_rule_score=4.0,
            direction=1,
            stock_impact_score=0.0,
            secondary_types=False,
        ),
    ]
    cache_reader.hold_written_version.assert_called_once()


async def build_new_version_no_new_scores(
    event_repository, event_score_repository, current_version, cache_reader
):
    """With no Events, the daily refresh: nothing is read from the database, and every cached
    Event stays, with its recency recomputed and re-ranked."""
    before = datetime.now(UTC)

    version_written = await ScoreCacheService(CONFIG).build_new_version([])

    assert version_written == 5
    current_version.read_cache_version.assert_awaited_once_with(4)
    event_score_repository.fetch_scores_by_ids.assert_not_awaited()
    event_score_repository.fetch_scores.assert_not_awaited()
    event_repository.fetch_events.assert_not_awaited()
    current_version.write_cache_version.assert_awaited_once()
    version, events_json, updated_at, old_version = (
        current_version.write_cache_version.await_args.args
    )
    assert (version, old_version) == (5, 4)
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
            E3,
            abs_final_score=4.02,
            base_rule_score=6.0,
            stored_base_rule_score=6.0,
            direction=1,
            stock_impact_score=0.0,
        ),
        _record_json(
            E2,
            abs_final_score=2.68,
            base_rule_score=4.0,
            stored_base_rule_score=4.0,
            direction=1,
            stock_impact_score=0.0,
        ),
    ]
    cache_reader.hold_written_version.assert_called_once()
    held_version, held_records = cache_reader.hold_written_version.call_args.args
    assert held_version == 5
    assert [record.to_dict() for record in held_records] == json.loads(events_json)


async def build_new_version_concurrent_builds(current_version):
    """A build started while another is running waits for it, then builds on the version it
    wrote."""
    state = {"current": 4}
    first_write_released = asyncio.Event()

    async def write(version, _events_json, _updated_at, _old_version):
        if version == 5:
            await first_write_released.wait()
        state["current"] = version

    current_version.get_current_version.side_effect = lambda: state["current"]
    current_version.incr_version_counter.side_effect = [5, 6]
    current_version.write_cache_version.side_effect = write
    service = ScoreCacheService(CONFIG)

    first = asyncio.create_task(service.build_new_version([]))
    second = asyncio.create_task(service.build_new_version([]))
    await asyncio.sleep(0.01)
    awaited_while_first_ran = current_version.get_current_version.await_count
    first_write_released.set()
    versions = await asyncio.gather(first, second)

    assert awaited_while_first_ran == 1
    assert versions == [5, 6]
    assert [call.args[0] for call in current_version.write_cache_version.await_args_list] == [5, 6]
    assert [call.args[3] for call in current_version.write_cache_version.await_args_list] == [4, 5]
    assert current_version.read_cache_version.await_args_list == [mock.call(4), mock.call(5)]


async def build_new_version_write_failed(event_score_repository, current_version, cache_reader):
    """A version that failed to be written is never handed to the reader."""
    event_score_repository.fetch_scores_by_ids.return_value = []
    current_version.write_cache_version.side_effect = ServiceUnavailableError(
        "Redis state connection error", category=ErrorCategory.REDIS
    )

    with pytest.raises(ServiceUnavailableError):
        await ScoreCacheService(CONFIG).build_new_version([E4])

    cache_reader.hold_written_version.assert_not_called()


async def orphan_cleanup_loop_success(cache_store):
    """Every interval, the versions older than the current one are deleted."""
    cache_store.get_current_version.side_effect = [5, 7]
    cache_store.scan_orphaned_versions.side_effect = [[3, 4], [5, 6]]

    sleep = await _run_cleanup(2)

    assert sleep.await_args_list == [mock.call(3600)] * 3
    assert cache_store.scan_orphaned_versions.await_args_list == [mock.call(5), mock.call(7)]
    assert cache_store.delete_cache_versions.await_args_list == [
        mock.call([3, 4]),
        mock.call([5, 6]),
    ]


async def orphan_cleanup_loop_no_current_version(cache_store):
    """Before the first version is built, nothing is scanned or deleted."""
    await _run_cleanup(1)

    cache_store.scan_orphaned_versions.assert_not_awaited()
    cache_store.delete_cache_versions.assert_not_awaited()


async def orphan_cleanup_loop_no_orphans(cache_store):
    cache_store.get_current_version.return_value = 5
    cache_store.scan_orphaned_versions.return_value = []

    await _run_cleanup(1)

    cache_store.scan_orphaned_versions.assert_awaited_once_with(5)
    cache_store.delete_cache_versions.assert_not_awaited()


async def orphan_cleanup_loop_sweep_failed(cache_store):
    """A failed sweep is retried at the next interval, not raised."""
    cache_store.get_current_version.return_value = 5
    cache_store.scan_orphaned_versions.side_effect = [
        ServiceUnavailableError("Redis state connection error", category=ErrorCategory.REDIS),
        [3],
    ]

    sleep = await _run_cleanup(2)

    assert sleep.await_args_list == [mock.call(3600)] * 3
    assert cache_store.scan_orphaned_versions.await_args_list == [mock.call(5)] * 2
    cache_store.delete_cache_versions.assert_awaited_once_with([3])


def get_score_cache_service_success():
    service = score_cache_service_module.create_score_cache_service(CONFIG)

    assert score_cache_service_module.get_score_cache_service() is service


def get_score_cache_service_not_initialized():
    with pytest.raises(ServiceUnavailableError):
        score_cache_service_module.get_score_cache_service()


def create_score_cache_service_success():
    service = score_cache_service_module.create_score_cache_service(CONFIG)

    assert isinstance(service, ScoreCacheService)
