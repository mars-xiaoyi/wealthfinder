import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
import redis.asyncio

from app.api.schemas import ErrorResponse, MorningBriefRefreshResponse
from tests.integration.conftest import REFUSED_URL, SUMMARY_SHORT, Infra, ScoreCacheProbe

pytestmark = [pytest.mark.live, pytest.mark.timeout(120)]

REQUEST_TIMEOUT_S = 15
POLL_INTERVAL_S = 0.05
REFRESH_ENV = {"RECENCY_DECAY_LAMBDA": "1.0", "NOISE_FILTER_THRESHOLD": "3.0"}


async def _refresh(client: httpx.AsyncClient) -> httpx.Response:
    return await asyncio.wait_for(client.post("/v1/admin/morning-brief-refresh"), REQUEST_TIMEOUT_S)


async def _execute(infra: Infra, sql: str, *args: object) -> None:
    conn = await asyncpg.connect(infra.env()["DATABASE_URL"])
    try:
        await conn.execute(sql, *args)
    finally:
        await conn.close()


async def _wait_for(condition: Callable[[], Awaitable[bool]], timeout_s: float) -> None:
    """Poll condition until it holds; fails the test after timeout_s."""
    started = time.monotonic()
    while not await condition():
        if time.monotonic() - started > timeout_s:
            pytest.fail(f"condition not met within {timeout_s}s")
        await asyncio.sleep(POLL_INTERVAL_S)


def _ids(records: list[dict[str, object]]) -> list[str]:
    return [str(record["event_id"]) for record in records]


def _expected_scores(record: dict[str, Any], as_of: datetime) -> tuple[float, float]:
    """The record's display base_rule_score and abs_final_score with recency as of as_of, from
    its stored inputs (λ = 1.0 per hour)."""
    aggregated_at = datetime.fromisoformat(record["event"]["aggregation_updated_at"])
    hours = (as_of - aggregated_at).total_seconds() / 3600
    base = (record["score"]["stored_base_rule_score"] + 10 * math.exp(-hours) * 0.2) * record[
        "score"
    ]["direction"]
    return base, abs(base * 0.67 + record["score"]["stock_impact_score"] * 0.66)


@pytest.fixture
async def stream(infra: Infra, cache_probe: ScoreCacheProbe) -> AsyncIterator[redis.asyncio.Redis]:
    """A raw client on the stream Redis; after cache_probe, which empties it."""
    client = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_stream.port}/0", decode_responses=True
    )
    yield client
    await client.aclose()


async def post_morning_brief_refresh_success(start_app, hkex_urls, cache_probe, state_redis, infra):
    """With no new scores, a refresh writes a new version from the cached Events alone: recency
    recomputed as of now from their stored inputs and re-ranked, database changes not read; the
    API serves the new version."""
    hkex_urls(every=REFUSED_URL)
    (x,) = await cache_probe.seed(5.0, aggregated_ago=timedelta(hours=90))
    (y,) = await cache_probe.seed(5.0, aggregated_ago=timedelta(minutes=1))

    async with start_app(**REFRESH_ENV) as client:
        # Stale display scores that rank X first, as a day-old version would.
        built = await cache_probe.version(1)
        stale = {str(x): 9.0, str(y): 1.0}
        for record in built:
            record["abs_final_score"] = record["base_rule_score"] = stale[record["event_id"]]
        await state_redis.set("morning_brief:v1", json.dumps(built, ensure_ascii=False))
        last_updated_before = datetime.fromisoformat(
            await cache_probe.get("morning_brief:last_updated")
        )
        # Changed in the database after the cache was built, and never published.
        await _execute(
            infra, "UPDATE event_scores SET stock_impact_score = 4.0 WHERE event_id = $1", y
        )

        response = await _refresh(client)
        refreshed_at = datetime.now(UTC)
        served = await asyncio.wait_for(
            client.get("/v1/morning-brief?stocks=00700"), REQUEST_TIMEOUT_S
        )

    assert response.status_code == 200
    assert response.json() == {"status": "success", "cache_version": 2}
    MorningBriefRefreshResponse.model_validate(response.json())
    assert await cache_probe.get("morning_brief:current_version") == "2"
    assert await cache_probe.get("morning_brief:version_counter") == "2"
    assert await cache_probe.version_keys() == ["morning_brief:v2"]
    last_updated = datetime.fromisoformat(await cache_probe.get("morning_brief:last_updated"))
    assert last_updated > last_updated_before
    raw = await cache_probe.get("morning_brief:v2")
    records = await cache_probe.version(2)
    assert _ids(records) == [str(y), str(x)]
    built_by_id = {record["event_id"]: record for record in built}
    for record in records:
        before = built_by_id[record["event_id"]]
        base, abs_final = _expected_scores(record, refreshed_at)
        assert record["base_rule_score"] == pytest.approx(base, abs=0.01)
        assert record["abs_final_score"] == pytest.approx(abs_final, abs=0.01)
        assert record["event"] == before["event"]
        assert record["score"] == before["score"]
    assert records[0]["score"]["stock_impact_score"] == 0
    assert SUMMARY_SHORT in raw
    assert "\\u" not in raw
    assert served.status_code == 200
    assert served.json()["cache_version"] == 2
    assert [event["event_id"] for event in served.json()["events"]] == [str(y), str(x)]


async def post_morning_brief_refresh_during_build(start_app, hkex_urls, cache_probe, stream, infra):
    """A refresh arriving while a score-triggered build is stalled waits for it, then builds on
    the version it wrote."""
    hkex_urls(every=REFUSED_URL)

    async with start_app(**REFRESH_ENV, CACHE_BATCH_TIMEOUT_MS="1000") as client:
        assert await cache_probe.version(1) == []
        (e1,) = await cache_probe.seed(6.0)
        await stream.xadd("stream:event_scored", {"event_id": str(e1), "v": "1"})
        # Inside the batch window, so the build stalls reading the scores, holding the lock.
        infra.postgres.pause()
        # Past the batch window: the build has taken the lock.
        await asyncio.sleep(1.5)
        refresh = asyncio.create_task(_refresh(client))
        await asyncio.sleep(3)
        refresh_done_while_stalled = refresh.done()
        current_while_stalled = await cache_probe.get("morning_brief:current_version")

        infra.postgres.restore()
        response = await refresh

    assert refresh_done_while_stalled is False
    assert current_while_stalled == "1"
    assert response.status_code == 200
    assert response.json() == {"status": "success", "cache_version": 3}
    assert await cache_probe.get("morning_brief:current_version") == "3"
    assert await cache_probe.get("morning_brief:version_counter") == "3"
    assert await cache_probe.version_keys() == ["morning_brief:v3"]
    assert _ids(await cache_probe.version(3)) == [str(e1)]


async def post_morning_brief_refresh_no_version(start_app, hkex_urls, cache_probe, infra):
    """After a failed startup build, a refresh builds the first version from every scored
    Event."""
    hkex_urls(every=REFUSED_URL)
    await _execute(infra, "ALTER TABLE event_scores RENAME TO event_scores_x")
    try:
        async with start_app(**REFRESH_ENV) as client:
            current_after_startup = await cache_probe.get("morning_brief:current_version")
            await _execute(infra, "ALTER TABLE event_scores_x RENAME TO event_scores")
            e1, e2, _e3 = await cache_probe.seed(6.0, 4.0, 2.0)

            response = await _refresh(client)
    finally:
        await _execute(infra, "ALTER TABLE IF EXISTS event_scores_x RENAME TO event_scores")

    assert current_after_startup is None
    assert response.status_code == 200
    assert response.json() == {"status": "success", "cache_version": 1}
    assert await cache_probe.get("morning_brief:current_version") == "1"
    assert await cache_probe.get("morning_brief:version_counter") == "1"
    assert _ids(await cache_probe.version(1)) == [str(e1), str(e2)]


async def post_morning_brief_refresh_state_redis_down(start_app, hkex_urls, cache_probe, infra):
    """With the state Redis down a refresh fails with 503 and writes nothing; the previous
    version keeps serving, and the next refresh on the same app succeeds."""
    hkex_urls(every=REFUSED_URL)
    (e1,) = await cache_probe.seed(6.0)

    async with start_app(**REFRESH_ENV) as client:
        stored = await cache_probe.get("morning_brief:v1")
        last_updated = await cache_probe.get("morning_brief:last_updated")
        infra.redis_state.stop()
        started = time.monotonic()
        failed = await _refresh(client)
        elapsed = time.monotonic() - started
        infra.redis_state.restore()
        current_after = await cache_probe.get("morning_brief:current_version")
        stored_after = await cache_probe.get("morning_brief:v1")
        last_updated_after = await cache_probe.get("morning_brief:last_updated")
        counter_after = await cache_probe.get("morning_brief:version_counter")
        keys_after = await cache_probe.version_keys()
        served = await asyncio.wait_for(
            client.get("/v1/morning-brief?stocks=00700"), REQUEST_TIMEOUT_S
        )

        succeeded = await _refresh(client)

    assert failed.status_code == 503
    body = ErrorResponse.model_validate(failed.json())
    assert body.error_code == "COMMON-5001"
    assert elapsed < 5
    assert current_after == "1"
    assert stored_after == stored
    assert last_updated_after == last_updated
    assert counter_after == "1"
    assert keys_after == ["morning_brief:v1"]
    assert served.status_code == 200
    assert [event["event_id"] for event in served.json()["events"]] == [str(e1)]
    assert succeeded.status_code == 200
    assert succeeded.json() == {"status": "success", "cache_version": 2}
