import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
import redis.asyncio
import redis.exceptions
import structlog

from app import layer_tasks as layer_tasks_module
from tests.integration.conftest import REFUSED_URL, SUMMARY_SHORT, Infra, ScoreCacheProbe

pytestmark = [pytest.mark.live, pytest.mark.timeout(120)]

REQUEST_TIMEOUT_S = 10
POLL_INTERVAL_S = 0.05
CACHE_ENV = {"CACHE_BATCH_TIMEOUT_MS": "200", "NOISE_FILTER_THRESHOLD": "3.0"}
NEW_SUMMARY_SHORT = "騰訊業績再超預期"
CLAIM_TIMEOUT_S = 2
RECLAIM_ENV = {
    **CACHE_ENV,
    "CACHE_BATCH_TIMEOUT_MS": "500",
    "STREAM_CLAIM_TIMEOUT_MS": "2000",
    "CACHE_MAX_RETRY": "3",
}
# Enough retries that an outage of a few claim timeouts can't use them up.
MANY_RETRIES_ENV = {**RECLAIM_ENV, "CACHE_MAX_RETRY": "20"}


class ScoredStreamProbe:
    """The test's own view of stream:event_scored: messages published as Scoring publishes
    them, and the sapi-cache group's pending entries."""

    def __init__(self, stream: redis.asyncio.Redis):
        self._stream = stream

    async def publish(self, *event_ids: uuid.UUID) -> list[str]:
        """XADD one message per Event, in one round trip; returns their message ids."""
        async with self._stream.pipeline(transaction=False) as pipe:
            for event_id in event_ids:
                pipe.xadd("stream:event_scored", {"event_id": str(event_id), "v": "1"})
            message_ids: list[str] = await pipe.execute()
        return message_ids

    async def add_fields(self, fields: dict[str, str]) -> str:
        """XADD a stream:event_scored message with exactly these fields; returns its id."""
        message_id: str = await self._stream.xadd("stream:event_scored", fields)
        return message_id

    async def hold_as_ghost(self, *messages: dict[str, str]) -> list[str]:
        """XADD messages and read them as consumer ghost, so they are left pending the way a
        consumer that died would leave them (delivery count 1). Call before the app starts.
        Returns their stream ids."""
        with contextlib.suppress(redis.exceptions.ResponseError):  # the group already exists
            await self._stream.xgroup_create(
                "stream:event_scored", "sapi-cache", id="0", mkstream=True
            )
        message_ids = [await self.add_fields(fields) for fields in messages]
        await self._stream.xreadgroup("sapi-cache", "ghost", {"stream:event_scored": ">"})
        return message_ids

    async def dead_letters(self) -> list[dict[str, str]]:
        """The fields of every stream:cache_dead_letter entry, oldest first."""
        entries = await self._stream.xrange("stream:cache_dead_letter")
        return [fields for _id, fields in entries]

    async def delivery_counts(self) -> dict[str, int]:
        """{stream id: delivery count} of the sapi-cache group's un-ACKed messages."""
        entries = await self._stream.xpending_range(
            "stream:event_scored", "sapi-cache", min="-", max="+", count=1000
        )
        return {entry["message_id"]: entry["times_delivered"] for entry in entries}

    async def destroy_group(self) -> None:
        await self._stream.xgroup_destroy("stream:event_scored", "sapi-cache")

    async def group_created(self) -> bool:
        try:
            groups = await self._stream.xinfo_groups("stream:event_scored")
        except redis.exceptions.ResponseError:  # the stream does not exist yet
            return False
        return [group["name"] for group in groups] == ["sapi-cache"]

    async def pending_ids(self) -> list[str]:
        """The ids of the sapi-cache group's un-ACKed messages, oldest first."""
        entries = await self._stream.xpending_range(
            "stream:event_scored", "sapi-cache", min="-", max="+", count=1000
        )
        return [entry["message_id"] for entry in entries]


@pytest.fixture
async def scored_stream(
    infra: Infra, cache_probe: ScoreCacheProbe
) -> AsyncIterator[ScoredStreamProbe]:
    """After cache_probe, which empties the stream Redis."""
    stream = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_stream.port}/0", decode_responses=True
    )
    yield ScoredStreamProbe(stream)
    await stream.aclose()


async def _execute(infra: Infra, sql: str, *args: object) -> None:
    conn = await asyncpg.connect(infra.env()["DATABASE_URL"])
    try:
        await conn.execute(sql, *args)
    finally:
        await conn.close()


async def _rescore(infra: Infra, event_id: uuid.UUID, abs_final_score: float) -> None:
    """Store a new score for the Event, without publishing it."""
    await _execute(
        infra,
        "UPDATE event_scores SET abs_final_score = $2, base_rule_score = $3 WHERE event_id = $1",
        event_id,
        abs_final_score,
        abs_final_score * 0.8,
    )


async def _set_stock_impact_score(infra: Infra, event_id: uuid.UUID, score: float) -> None:
    await _execute(
        infra,
        "UPDATE event_scores SET stock_impact_score = $2 WHERE event_id = $1",
        event_id,
        score,
    )


async def _set_summary_short(infra: Infra, event_id: uuid.UUID, summary_short: str) -> None:
    await _execute(
        infra,
        "UPDATE events SET brief_summary = jsonb_set(brief_summary, '{output,summary_short}', "
        "to_jsonb($2::text)) WHERE event_id = $1",
        event_id,
        summary_short,
    )


async def _rename_event_scores(infra: Infra, old: str, new: str) -> None:
    await _execute(infra, f"ALTER TABLE {old} RENAME TO {new}")


async def _wait_for(condition: Callable[[], Awaitable[bool]], timeout_s: float) -> None:
    """Poll condition until it holds; fails the test after timeout_s."""
    started = time.monotonic()
    while not await condition():
        if time.monotonic() - started > timeout_s:
            pytest.fail(f"condition not met within {timeout_s}s")
        await asyncio.sleep(POLL_INTERVAL_S)


async def _wait_current_version(probe: ScoreCacheProbe, version: int, timeout_s: float) -> None:
    async def built() -> bool:
        return await probe.get("morning_brief:current_version") == str(version)

    await _wait_for(built, timeout_s)


def _ids(records: list[dict[str, object]]) -> list[str]:
    return [str(record["event_id"]) for record in records]


async def start_one_batch_one_version(
    start_app, hkex_urls, cache_probe, scored_stream, monitor_state, infra
):
    """One batch of four scores is one new version: a rescore above the threshold replaces its
    Event, one below removes it, a new Event above it joins and one below stays out. The API
    serves the new version without reading it from Redis."""
    hkex_urls(every=REFUSED_URL)
    e1, e2 = await cache_probe.seed(6.0, 5.0)

    async with start_app(**CACHE_ENV) as client:
        assert _ids(await cache_probe.version(1)) == [str(e1), str(e2)]
        await _rescore(infra, e1, 1.0)
        await _rescore(infra, e2, 5.5)
        await _set_summary_short(infra, e2, NEW_SUMMARY_SHORT)
        e4, e5 = await cache_probe.seed(4.5, 2.0)

        await scored_stream.publish(e1, e2, e4, e5)
        await _wait_current_version(cache_probe, 2, 5)
        async with monitor_state() as commands:
            response = await asyncio.wait_for(
                client.get("/v1/morning-brief?stocks=00700"), REQUEST_TIMEOUT_S
            )
        # Longer than a batch timeout: no second build follows.
        await asyncio.sleep(0.5)
        pending = await scored_stream.pending_ids()

    assert await cache_probe.get("morning_brief:current_version") == "2"
    assert await cache_probe.get("morning_brief:version_counter") == "2"
    assert await cache_probe.version_keys() == ["morning_brief:v2"]
    records = await cache_probe.version(2)
    assert _ids(records) == [str(e2), str(e4)]
    assert records[0]["score"]["stored_base_rule_score"] == pytest.approx(4.4)
    assert records[0]["event"]["summary_short"] == NEW_SUMMARY_SHORT
    assert pending == []
    assert response.status_code == 200
    body = response.json()
    assert body["cache_version"] == 2
    assert [event["event_id"] for event in body["events"]] == [str(e2), str(e4)]
    assert commands.count("GET morning_brief:v2") == 0


async def start_cached_events_not_reread(start_app, hkex_urls, cache_probe, scored_stream, infra):
    """A cached Event not in the batch keeps its cached values, with recency moved on: a change
    to it in the database that wasn't published isn't read."""
    hkex_urls(every=REFUSED_URL)
    (e2,) = await cache_probe.seed(5.0)

    async with start_app(**CACHE_ENV):
        (before,) = await cache_probe.version(1)
        await _set_stock_impact_score(infra, e2, 4.0)
        await _set_summary_short(infra, e2, NEW_SUMMARY_SHORT)
        (e6,) = await cache_probe.seed(5.5)

        await scored_stream.publish(e6)
        await _wait_current_version(cache_probe, 2, 5)

    records = await cache_probe.version(2)
    assert _ids(records) == [str(e6), str(e2)]
    after = records[1]
    assert after["score"]["stock_impact_score"] == before["score"]["stock_impact_score"] == 0
    assert after["event"]["summary_short"] == before["event"]["summary_short"] == SUMMARY_SHORT
    assert after["abs_final_score"] <= before["abs_final_score"]


async def start_database_down_fails_batch(start_app, hkex_urls, cache_probe, scored_stream, infra):
    """With Postgres down a batch builds nothing and stays pending, and the layer keeps running:
    once Postgres is back the next batch is built and ACKed."""
    hkex_urls(every=REFUSED_URL)

    async with start_app(**CACHE_ENV):
        cache_task = layer_tasks_module.get_layer_tasks()["cache"]
        version_one = await cache_probe.version(1)
        e7, e8 = await cache_probe.seed(5.0, 4.0)
        infra.postgres.stop()
        (e7_message,) = await scored_stream.publish(e7)
        await asyncio.sleep(3)
        current_while_down = await cache_probe.get("morning_brief:current_version")
        pending_while_down = await scored_stream.pending_ids()
        assert layer_tasks_module.get_layer_tasks()["cache"] is cache_task
        assert not cache_task.done()

        infra.postgres.restore()
        (e8_message,) = await scored_stream.publish(e8)
        await _wait_current_version(cache_probe, 2, 15)
        pending_after = await scored_stream.pending_ids()

    assert current_while_down == "1"
    assert pending_while_down == [e7_message]
    assert version_one == []
    # E7 waits for the reclaim; only E8's batch was built.
    assert _ids(await cache_probe.version(2)) == [str(e8)]
    assert pending_after == [e7_message]
    assert e8_message not in pending_after


@pytest.fixture
async def state_redis_full(
    state_redis: redis.asyncio.Redis,
) -> AsyncIterator[Callable[[bool], Awaitable[None]]]:
    """full(True) makes the state Redis refuse every write; the limit is lifted after the
    case whatever happens."""

    async def full(refuse_writes: bool) -> None:
        await state_redis.config_set("maxmemory-policy", "noeviction")
        await state_redis.config_set("maxmemory", "1" if refuse_writes else "0")

    yield full
    await full(False)


async def start_state_redis_write_fails(
    start_app, hkex_urls, cache_probe, scored_stream, state_redis_full
):
    """A version write the state Redis refuses writes nothing and leaves the batch pending; the
    previous version keeps serving."""
    hkex_urls(every=REFUSED_URL)
    (e1,) = await cache_probe.seed(6.0)

    async with start_app(**CACHE_ENV) as client:
        before = await asyncio.wait_for(
            client.get("/v1/morning-brief?stocks=00700"), REQUEST_TIMEOUT_S
        )
        last_updated = await cache_probe.get("morning_brief:last_updated")
        stored = await cache_probe.get("morning_brief:v1")
        (e9,) = await cache_probe.seed(5.0)

        await state_redis_full(True)
        (e9_message,) = await scored_stream.publish(e9)
        await asyncio.sleep(2)
        await state_redis_full(False)
        pending = await scored_stream.pending_ids()
        after = await asyncio.wait_for(
            client.get("/v1/morning-brief?stocks=00700"), REQUEST_TIMEOUT_S
        )

    assert pending == [e9_message]
    assert await cache_probe.get("morning_brief:current_version") == "1"
    assert await cache_probe.get("morning_brief:last_updated") == last_updated
    assert await cache_probe.get("morning_brief:v1") == stored
    assert await cache_probe.version_keys() == ["morning_brief:v1"]
    assert before.status_code == after.status_code == 200
    assert after.json() == before.json()
    assert [event["event_id"] for event in after.json()["events"]] == [str(e1)]


async def start_trickle_coalesced(start_app, hkex_urls, cache_probe, scored_stream):
    """Single messages arriving within the batch timeout of the first one share one build."""
    hkex_urls(every=REFUSED_URL)

    async with start_app(CACHE_BATCH_TIMEOUT_MS="2000", NOISE_FILTER_THRESHOLD="3.0"):
        event_ids = await cache_probe.seed(*(4.0 + index / 10 for index in range(10)))
        for event_id in event_ids:
            await scored_stream.publish(event_id)
            await asyncio.sleep(0.1)
        await _wait_current_version(cache_probe, 2, 10)
        # Longer than a batch timeout: no second build follows.
        await asyncio.sleep(2.5)
        pending = await scored_stream.pending_ids()

    assert await cache_probe.get("morning_brief:version_counter") == "2"
    assert sorted(_ids(await cache_probe.version(2))) == sorted(str(e) for e in event_ids)
    assert pending == []


async def start_no_version_full_build(start_app, hkex_urls, cache_probe, scored_stream, infra):
    """With no version built, a batch builds from every scored Event, not only its own; while
    the full build fails, its batch stays pending and the next one tries again."""
    hkex_urls(every=REFUSED_URL)
    e1, e2, e3, _below_threshold = await cache_probe.seed(6.0, 5.0, 4.0, 2.0)
    await _rename_event_scores(infra, "event_scores", "event_scores_away")
    try:
        async with start_app(**CACHE_ENV):
            no_version_at_start = await cache_probe.get("morning_brief:current_version")
            (e1_message,) = await scored_stream.publish(e1)
            await asyncio.sleep(1)
            no_version_after_failure = await cache_probe.get("morning_brief:current_version")
            pending_after_failure = await scored_stream.pending_ids()

            await _rename_event_scores(infra, "event_scores_away", "event_scores")
            (e2_message,) = await scored_stream.publish(e2)
            await _wait_current_version(cache_probe, 1, 5)
            pending = await scored_stream.pending_ids()
    finally:
        conn = await asyncpg.connect(infra.env()["DATABASE_URL"])
        try:
            await conn.execute("ALTER TABLE IF EXISTS event_scores_away RENAME TO event_scores")
        finally:
            await conn.close()

    assert no_version_at_start is None
    assert no_version_after_failure is None
    assert pending_after_failure == [e1_message]
    assert _ids(await cache_probe.version(1)) == [str(e1), str(e2), str(e3)]
    assert pending == [e1_message]
    assert e2_message not in pending


def _dead_lettered(logs: list[MutableMapping[str, Any]]) -> list[tuple[object, ...]]:
    """(log_level, message_id, delivery_count, reason) of each Cache dead-letter record."""
    return [
        (log["log_level"], log["message_id"], log["delivery_count"], log["reason"])
        for log in logs
        if log["event"] == "message_dead_lettered"
        and log["dead_letter_stream"] == "stream:cache_dead_letter"
    ]


def _assert_dead_letter(
    fields: dict[str, str],
    message_id: str,
    original: dict[str, str],
    delivery_count: int,
    not_before: datetime,
) -> None:
    """fields is the dead-letter entry for message_id, whose original fields were original,
    written no earlier than not_before."""
    assert set(fields) == {"message_id", "fields", "delivery_count", "failed_at", "v"}
    assert fields["message_id"] == message_id
    assert json.loads(fields["fields"]) == original
    assert fields["delivery_count"] == str(delivery_count)
    assert fields["v"] == "1"
    failed_at = datetime.fromisoformat(fields["failed_at"])
    assert failed_at.tzinfo == UTC
    assert not_before <= failed_at <= datetime.now(UTC)


async def start_failed_batch_reclaimed(start_app, hkex_urls, cache_probe, scored_stream, infra):
    """A batch whose build fails (here Postgres down) stays pending and is reclaimed every claim
    timeout; once Postgres is back the same message is built, in one new version, and ACKed
    without being dead-lettered."""
    hkex_urls(every=REFUSED_URL)

    async with start_app(**MANY_RETRIES_ENV):
        cache_task = layer_tasks_module.get_layer_tasks()["cache"]
        assert await cache_probe.version(1) == []
        (e1,) = await cache_probe.seed(6.0)
        infra.postgres.stop()
        (e1_message,) = await scored_stream.publish(e1)

        async def reclaimed() -> bool:
            return (await scored_stream.delivery_counts()).get(e1_message, 0) >= 2

        await _wait_for(reclaimed, 15)
        current_while_down = await cache_probe.get("morning_brief:current_version")
        infra.postgres.restore()
        await _wait_current_version(cache_probe, 2, CLAIM_TIMEOUT_S + 0.5 + 3)
        # Longer than a claim timeout: no other build follows.
        await asyncio.sleep(CLAIM_TIMEOUT_S + 0.5)
        assert layer_tasks_module.get_layer_tasks()["cache"] is cache_task
        assert not cache_task.done()
        pending = await scored_stream.pending_ids()

    assert current_while_down == "1"
    assert await cache_probe.get("morning_brief:current_version") == "2"
    assert await cache_probe.get("morning_brief:version_counter") == "2"
    # One rebuild is one version, not one per delivery.
    assert await cache_probe.version_keys() == ["morning_brief:v2"]
    assert _ids(await cache_probe.version(2)) == [str(e1)]
    assert pending == []
    assert await scored_stream.dead_letters() == []


async def start_retries_exhausted_dead_lettered(
    start_app, hkex_urls, cache_probe, scored_stream, infra
):
    """A message whose build keeps failing (here Postgres down) is dead-lettered with its
    original fields once delivered CACHE_MAX_RETRY times, then ACKed, and is never built; the
    layer goes on building the next batch."""
    hkex_urls(every=REFUSED_URL)
    started = datetime.now(UTC)

    with structlog.testing.capture_logs() as logs:
        async with start_app(**RECLAIM_ENV):
            cache_task = layer_tasks_module.get_layer_tasks()["cache"]
            e1, e2 = await cache_probe.seed(6.0, 5.0)
            infra.postgres.stop()
            (e1_message,) = await scored_stream.publish(e1)

            async def dead_lettered() -> bool:
                return bool(await scored_stream.dead_letters())

            await _wait_for(dead_lettered, 5 * (CLAIM_TIMEOUT_S + 0.5))
            pending_after_dead_letter = await scored_stream.pending_ids()
            current_while_down = await cache_probe.get("morning_brief:current_version")
            counter_while_down = await cache_probe.get("morning_brief:version_counter")

            infra.postgres.restore()
            await scored_stream.publish(e2)
            await _wait_current_version(cache_probe, 2, 10)
            assert layer_tasks_module.get_layer_tasks()["cache"] is cache_task
            assert not cache_task.done()

    [dead_letter] = await scored_stream.dead_letters()
    _assert_dead_letter(dead_letter, e1_message, {"event_id": str(e1), "v": "1"}, 3, started)
    assert _dead_lettered(logs) == [("warning", e1_message, 3, "retries_exhausted")]
    assert pending_after_dead_letter == []
    assert current_while_down == counter_while_down == "1"
    assert _ids(await cache_probe.version(2)) == [str(e2)]
    assert await scored_stream.pending_ids() == []


@pytest.mark.parametrize(
    "reclaimed",
    [pytest.param(False, id="read_path"), pytest.param(True, id="reclaim_path")],
)
async def start_malformed_messages_dead_lettered(
    start_app, hkex_urls, cache_probe, scored_stream, reclaimed
):
    """Messages this layer can never build are dead-lettered with their original fields and
    ACKed, on either path; the valid message in their batch is built into the next version."""
    hkex_urls(every=REFUSED_URL)
    (e1,) = await cache_probe.seed(6.0)
    malformed = [
        {"event_id": "not-a-uuid", "v": "1"},
        {"v": "1"},
        {"event_id": str(uuid.uuid4())},
        {"event_id": str(e1), "v": "2"},
        {"v": "9"},
    ]
    valid = {"event_id": str(e1), "v": "1"}

    with structlog.testing.capture_logs() as logs:
        if reclaimed:
            held_at = datetime.now(UTC)
            *malformed_ids, _valid_id = await scored_stream.hold_as_ghost(*malformed, valid)
            async with start_app(**RECLAIM_ENV):
                cache_task = layer_tasks_module.get_layer_tasks()["cache"]
                await _wait_current_version(cache_probe, 2, CLAIM_TIMEOUT_S + 0.5 + 3)
                assert layer_tasks_module.get_layer_tasks()["cache"] is cache_task
                assert not cache_task.done()
        else:
            async with start_app(**RECLAIM_ENV):
                cache_task = layer_tasks_module.get_layer_tasks()["cache"]
                held_at = datetime.now(UTC)
                malformed_ids = [await scored_stream.add_fields(fields) for fields in malformed]
                await scored_stream.add_fields(valid)
                await _wait_current_version(cache_probe, 2, 5)
                assert layer_tasks_module.get_layer_tasks()["cache"] is cache_task
                assert not cache_task.done()

    delivery_count = 2 if reclaimed else 1
    # A reclaimed message is claimed no earlier than a claim timeout after its last delivery.
    not_before = held_at + timedelta(seconds=CLAIM_TIMEOUT_S) if reclaimed else held_at
    dead_letters = await scored_stream.dead_letters()
    assert len(dead_letters) == len(malformed)
    for fields, message_id, original in zip(dead_letters, malformed_ids, malformed, strict=True):
        _assert_dead_letter(fields, message_id, original, delivery_count, not_before)
    assert _dead_lettered(logs) == [
        ("warning", message_id, delivery_count, "malformed") for message_id in malformed_ids
    ]
    assert await cache_probe.get("morning_brief:version_counter") == "2"
    assert _ids(await cache_probe.version(2)) == [str(e1)]
    assert await scored_stream.pending_ids() == []


ORPHAN_ENV = {
    **CACHE_ENV,
    "CACHE_ORPHAN_CLEANUP_INTERVAL_S": "1",
    "STREAM_CLAIM_TIMEOUT_MS": "60000",
}
SWEEP_INTERVAL_S = 1
# Reads the pointer and whether its version exists, in one atomic step: {} with no pointer,
# {version} when the version is missing, {version, 1} when it exists.
READ_LIVE_VERSION_LUA = """
local version = redis.call('GET', KEYS[1])
if not version then return {} end
if redis.call('EXISTS', 'morning_brief:v' .. version) == 0 then return {version} end
return {version, 1}
"""


async def _plant(state: redis.asyncio.Redis, current: int, counter: int, *orphans: int) -> None:
    """Write a cache the way builds leave it, with version current live and the given older or
    newer versions left behind."""
    await state.mset(
        {
            "morning_brief:current_version": str(current),
            "morning_brief:last_updated": datetime.now(UTC).isoformat(),
            "morning_brief:version_counter": str(counter),
            f"morning_brief:v{current}": "[]",
            **{f"morning_brief:v{version}": "[]" for version in orphans},
        }
    )


async def _wait_gone(probe: ScoreCacheProbe, keys: list[str], timeout_s: float) -> None:
    async def gone() -> bool:
        return all([await probe.get(key) is None for key in keys])

    await _wait_for(gone, timeout_s)


async def start_orphaned_versions_deleted(
    start_app, hkex_urls, cache_probe, scored_stream, state_redis
):
    """The versions older than the current one are deleted; the current version, its pointer,
    the counter and keys that aren't versions are left as they were, so the next build carries
    on from the counter."""
    hkex_urls(every=REFUSED_URL)
    await _plant(state_redis, 5, 5, 1, 2, 3, 4)
    await state_redis.mset({"morning_brief:vabc": "kept", "other:v1": "kept"})
    kept = ["morning_brief:current_version", "morning_brief:last_updated", "morning_brief:v5"]
    before = {key: await cache_probe.get(key) for key in kept}

    async with start_app(**ORPHAN_ENV):
        await _wait_gone(cache_probe, [f"morning_brief:v{v}" for v in range(1, 5)], 5)
        after = {key: await cache_probe.get(key) for key in kept}
        counter_after_sweep = await cache_probe.get("morning_brief:version_counter")
        (e1,) = await cache_probe.seed(5.0)
        await scored_stream.publish(e1)
        await _wait_current_version(cache_probe, 6, 5)
        # Longer than a sweep interval.
        await asyncio.sleep(SWEEP_INTERVAL_S + 0.5)
        version_keys = await cache_probe.version_keys()

    assert after == before
    assert counter_after_sweep == "5"
    assert await cache_probe.get("morning_brief:vabc") == "kept"
    assert await cache_probe.get("other:v1") == "kept"
    assert await cache_probe.get("morning_brief:version_counter") == "6"
    assert version_keys == ["morning_brief:v6"]
    assert _ids(await cache_probe.version(6)) == [str(e1)]


async def start_newer_versions_kept(start_app, hkex_urls, cache_probe, state_redis):
    """Versions at or above the current one are never deleted; once the pointer has moved past
    them, the next sweep deletes the ones now older."""
    hkex_urls(every=REFUSED_URL)
    await _plant(state_redis, 5, 7, 6, 7)

    async with start_app(**ORPHAN_ENV):
        # Three sweeps.
        await asyncio.sleep(3 * SWEEP_INTERVAL_S + 0.5)
        while_behind = await cache_probe.version_keys()
        await state_redis.set("morning_brief:current_version", "7")
        await _wait_gone(cache_probe, ["morning_brief:v5", "morning_brief:v6"], 3)
        after_move = await cache_probe.version_keys()

    assert while_behind == ["morning_brief:v5", "morning_brief:v6", "morning_brief:v7"]
    assert after_move == ["morning_brief:v7"]
    assert await cache_probe.get("morning_brief:version_counter") == "7"


async def start_builds_racing_sweeps(start_app, hkex_urls, cache_probe, scored_stream, state_redis):
    """With builds and sweeps interleaving for 10 s, the current version always exists, and in
    the end it is the only version left."""
    hkex_urls(every=REFUSED_URL)
    missing: list[str] = []
    reads = 0
    stop = asyncio.Event()

    async def read_live_version() -> None:
        nonlocal reads
        while not stop.is_set():
            result = await state_redis.eval(
                READ_LIVE_VERSION_LUA, 1, "morning_brief:current_version"
            )
            if len(result) == 1:
                missing.append(result[0])
            reads += 1

    async with start_app(**ORPHAN_ENV):
        reader = asyncio.create_task(read_live_version())
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                (event_id,) = await cache_probe.seed(5.0)
                await scored_stream.publish(event_id)
                await asyncio.sleep(0.3)

            async def all_built() -> bool:
                return await scored_stream.pending_ids() == []

            await _wait_for(all_built, 5)
            # Longer than a sweep interval.
            await asyncio.sleep(SWEEP_INTERVAL_S + 0.5)
        finally:
            stop.set()
            await reader
        current = await cache_probe.get("morning_brief:current_version")

    assert missing == []
    assert reads > 0
    assert current is not None
    # Enough builds that they interleaved with every sweep.
    assert int(current) > 10
    assert await cache_probe.get("morning_brief:version_counter") == current
    assert await cache_probe.version_keys() == [f"morning_brief:v{current}"]


async def start_orphan_cleanup_state_redis_down(
    start_app, hkex_urls, cache_probe, scored_stream, state_redis, infra
):
    """With the state Redis down, each sweep fails and the layer keeps running; once it is back
    the next sweep deletes the orphan, and a new score is built."""
    hkex_urls(every=REFUSED_URL)
    await _plant(state_redis, 5, 5)

    with structlog.testing.capture_logs() as logs:
        async with start_app(**ORPHAN_ENV):
            cache_task = layer_tasks_module.get_layer_tasks()["cache"]
            infra.redis_state.stop()
            # Two sweeps.
            await asyncio.sleep(2 * SWEEP_INTERVAL_S + 0.5)
            assert layer_tasks_module.get_layer_tasks()["cache"] is cache_task
            assert not cache_task.done()
            infra.redis_state.restore()
            # Whatever the restart kept, the same cache plus one orphan.
            await _plant(state_redis, 5, 5, 1)
            await _wait_gone(cache_probe, ["morning_brief:v1"], 3)
            (e1,) = await cache_probe.seed(5.0)
            await scored_stream.publish(e1)
            await _wait_current_version(cache_probe, 6, 5)
            assert layer_tasks_module.get_layer_tasks()["cache"] is cache_task
            assert not cache_task.done()

    sweep_failures = [log for log in logs if log["event"] == "Cache: orphan cleanup sweep failed"]
    assert sweep_failures
    assert all(log["log_level"] == "warning" and log["exc_info"] for log in sweep_failures)
    assert await cache_probe.version_keys() == ["morning_brief:v6"]
    assert _ids(await cache_probe.version(6)) == [str(e1)]


async def start_crash_restarted(start_app, cache_probe, scored_stream):
    """A consumer that crashes on a real Redis error is reported by GET /v1/health until it
    restarts on its own, on the same consumer, and only the restarted consumer builds."""
    with structlog.testing.capture_logs() as logs:
        async with start_app(**CACHE_ENV, LAYER_RESTART_DELAY_S="2") as client:
            await _wait_for(scored_stream.group_created, 5)
            crashed_task = layer_tasks_module.get_layer_tasks()["cache"]
            consumer = crashed_task.get_coro().cr_frame.f_locals["self"]
            await scored_stream.destroy_group()

            async def crashed() -> bool:
                return any(log["event"] == "layer_task_crashed" for log in logs)

            await _wait_for(crashed, 5)
            while_crashed = await asyncio.wait_for(client.get("/v1/health"), REQUEST_TIMEOUT_S)

            await _wait_for(scored_stream.group_created, 5)
            restarted = await asyncio.wait_for(client.get("/v1/health"), REQUEST_TIMEOUT_S)
            restarted_task = layer_tasks_module.get_layer_tasks()["cache"]
            (e1,) = await cache_probe.seed(5.0)
            await scored_stream.publish(e1)
            await _wait_current_version(cache_probe, 2, 5)
            # Longer than a batch timeout: a second consumer loop would build a third version.
            await asyncio.sleep(0.5)

            assert not restarted_task.done()
            assert restarted_task.get_coro().cr_frame.f_locals["self"] is consumer

    crash_logs = [log for log in logs if log["event"] == "layer_task_crashed"]
    assert len(crash_logs) == 1
    assert crash_logs[0]["log_level"] == "critical"
    assert crash_logs[0]["layer"] == "cache"
    crash = crash_logs[0]["exc_info"]
    assert isinstance(crash, ExceptionGroup)
    assert [type(exc) for exc in crash.exceptions] == [redis.exceptions.ResponseError]
    assert crashed_task.done()
    assert not crashed_task.cancelled()
    assert restarted_task is not crashed_task
    assert await cache_probe.get("morning_brief:version_counter") == "2"
    assert _ids(await cache_probe.version(2)) == [str(e1)]
    assert await scored_stream.pending_ids() == []
    other_layers = {"entity_analysis": "ok", "aggregation": "ok", "scoring": "ok"}
    assert while_crashed.status_code == 200
    assert while_crashed.json() == {
        "status": "degraded",
        "database": "ok",
        "redis_stream": "ok",
        "redis_state": "ok",
        "hk_stock_list": "ok",
        "layers": {"cache": "error", **other_layers},
    }
    assert restarted.status_code == 200
    assert restarted.json() == {
        **while_crashed.json(),
        "status": "healthy",
        "layers": {"cache": "ok", **other_layers},
    }
