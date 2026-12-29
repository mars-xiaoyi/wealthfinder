import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import asyncpg
import pytest
import redis.asyncio

from app import layer_tasks as layer_tasks_module
from tests.integration.conftest import REFUSED_URL, SUMMARY_SHORT, Infra, ScoreCacheProbe

pytestmark = [pytest.mark.live, pytest.mark.timeout(120)]

REQUEST_TIMEOUT_S = 10
POLL_INTERVAL_S = 0.05
CACHE_ENV = {"CACHE_BATCH_TIMEOUT_MS": "200", "NOISE_FILTER_THRESHOLD": "3.0"}
NEW_SUMMARY_SHORT = "騰訊業績再超預期"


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
        version_one = await cache_probe.version(1)
        e7, e8 = await cache_probe.seed(5.0, 4.0)
        infra.postgres.stop()
        (e7_message,) = await scored_stream.publish(e7)
        await asyncio.sleep(3)
        current_while_down = await cache_probe.get("morning_brief:current_version")
        pending_while_down = await scored_stream.pending_ids()
        cache_task_done = layer_tasks_module.get_layer_tasks()["cache"].done()

        infra.postgres.restore()
        (e8_message,) = await scored_stream.publish(e8)
        await _wait_current_version(cache_probe, 2, 15)
        pending_after = await scored_stream.pending_ids()

    assert current_while_down == "1"
    assert pending_while_down == [e7_message]
    assert cache_task_done is False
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
