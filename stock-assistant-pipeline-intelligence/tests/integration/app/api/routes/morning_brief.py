import asyncio
import contextlib
import copy
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import asyncpg
import httpx
import pytest
import redis.asyncio

from app.api.schemas import MorningBriefResponse
from tests.integration.conftest import REFUSED_URL, SUMMARY_SHORT, Infra

pytestmark = [pytest.mark.live, pytest.mark.timeout(120)]

REQUEST_TIMEOUT_S = 10

# Every key api.md §3.3 gives each level of the body.
BODY_KEYS = {"cache_version", "last_updated", "events"}
EVENT_KEYS = {
    "event_id",
    "exchange",
    "stock_code",
    "event_type_primary",
    "abs_final_score",
    "base_rule_score",
    "first_seen_at",
    "last_seen_at",
    "event",
    "score",
}
EVENT_DETAIL_KEYS = {
    "event_type_secondary",
    "source_count",
    "source_list",
    "summary_short",
    "summary_full",
    "key_numbers",
}
SOURCE_KEYS = {"source_name", "url", "published_at"}
SCORE_KEYS = {"stock_impact_score", "llm_fallback", "rule_score_detail", "llm_score_detail"}
RULE_SCORE_KEYS = {
    "event_type_score",
    "source_authority_score",
    "sentiment_strength_score",
    "source_heat_score",
}
LLM_SCORE_KEYS = {"adjustment_reason", "score_version", "scored_at"}


@pytest.fixture
async def state_redis(infra: Infra) -> AsyncIterator[redis.asyncio.Redis]:
    """A raw client on the state Redis, for writing versions the way a build does."""
    client = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_state.port}/0", decode_responses=True
    )
    yield client
    await client.aclose()


@pytest.fixture
def monitor_state(
    infra: Infra, state_redis: redis.asyncio.Redis
) -> Callable[[], contextlib.AbstractAsyncContextManager[list[str]]]:
    """Record every command the state Redis receives while the context is open."""

    @contextlib.asynccontextmanager
    async def monitor() -> AsyncIterator[list[str]]:
        client = redis.asyncio.Redis.from_url(
            f"redis://127.0.0.1:{infra.redis_state.port}/0", decode_responses=True
        )
        end_marker = f"monitor-end-{uuid.uuid4()}"
        commands: list[str] = []
        try:
            async with client.monitor() as feed:

                async def collect() -> None:
                    async for entry in feed.listen():
                        if entry["command"] == f"ECHO {end_marker}":
                            return
                        commands.append(entry["command"])

                collector = asyncio.create_task(collect())
                yield commands
                # MONITOR output trails the commands; everything before the marker has arrived
                # once the marker has.
                await state_redis.echo(end_marker)
                await asyncio.wait_for(collector, REQUEST_TIMEOUT_S)
        finally:
            await client.aclose()

    return monitor


async def _get(client: httpx.AsyncClient, query: str) -> httpx.Response:
    return await asyncio.wait_for(client.get(f"/v1/morning-brief{query}"), REQUEST_TIMEOUT_S)


def _assert_api_keys(body: dict[str, Any]) -> None:
    assert set(body) == BODY_KEYS
    for event in body["events"]:
        assert set(event) == EVENT_KEYS
        assert set(event["event"]) == EVENT_DETAIL_KEYS
        assert all(set(source) == SOURCE_KEYS for source in event["event"]["source_list"])
        assert set(event["score"]) == SCORE_KEYS
        assert set(event["score"]["rule_score_detail"]) == RULE_SCORE_KEYS
        assert set(event["score"]["llm_score_detail"]) == LLM_SCORE_KEYS


async def get_morning_brief_watchlist_then_backfill(start_app, hkex_urls, cache_probe):
    """Watchlist Events come first, then the best of the rest, each as the startup build
    stored it."""
    hkex_urls(every=REFUSED_URL)
    (a,) = await cache_probe.seed(9.5, stock_code="00005")
    b, c = await cache_probe.seed(8.0, 7.6, stock_code="00700")
    (d,) = await cache_probe.seed(7.4, stock_code="09988")
    (e,) = await cache_probe.seed(6.0, stock_code="03690")

    async with start_app() as client:
        response = await _get(client, "?stocks=00700&stocks=09988&k=5")
        no_match = await _get(client, "?stocks=99999&k=2")

    stored = {record["event_id"]: record for record in await cache_probe.version(1)}
    last_updated = await cache_probe.get("morning_brief:last_updated")
    assert response.status_code == 200
    body = response.json()
    _assert_api_keys(body)
    assert [event["event_id"] for event in body["events"]] == [
        str(b),
        str(c),
        str(d),
        str(a),
        str(e),
    ]
    assert [event["stock_code"] for event in body["events"]] == [
        "00700",
        "00700",
        "09988",
        "00005",
        "03690",
    ]
    # Served exactly as the build stored them, without the internal fields.
    assert MorningBriefResponse.model_validate(body) == MorningBriefResponse.model_validate(
        {
            "cache_version": 1,
            "last_updated": last_updated,
            "events": [stored[str(event_id)] for event_id in (b, c, d, a, e)],
        }
    )
    for event in body["events"]:
        assert event["event"]["summary_short"] == SUMMARY_SHORT
        assert event["event"]["source_list"][0]["url"] == "https://www.hkexnews.hk/a.pdf"
        assert event["score"]["llm_score_detail"]["adjustment_reason"] == "業績勝預期"
        assert event["score"]["llm_score_detail"]["score_version"] == "v1.2.0"
        assert event["score"]["rule_score_detail"]["event_type_score"] == 8.0
    assert no_match.status_code == 200
    assert [event["event_id"] for event in no_match.json()["events"]] == [str(a), str(b)]


async def get_morning_brief_built_but_empty(start_app, hkex_urls, cache_probe):
    hkex_urls(every=REFUSED_URL)

    async with start_app() as client:
        response = await _get(client, "?stocks=00700")

    assert response.status_code == 200
    body = response.json()
    assert body["cache_version"] == 1
    assert datetime.fromisoformat(body["last_updated"]) == datetime.fromisoformat(
        await cache_probe.get("morning_brief:last_updated")
    )
    assert body["events"] == []


@pytest.fixture
async def event_scores_missing(infra: Infra) -> AsyncIterator[None]:
    """The event_scores table renamed away, so the startup build fails."""
    conn = await asyncpg.connect(infra.env()["DATABASE_URL"])
    try:
        await conn.execute("ALTER TABLE event_scores RENAME TO event_scores_away")
        yield
    finally:
        await conn.execute("ALTER TABLE event_scores_away RENAME TO event_scores")
        await conn.close()


async def get_morning_brief_never_built(start_app, hkex_urls, cache_probe, event_scores_missing):
    hkex_urls(every=REFUSED_URL)

    async with start_app() as client:
        response = await _get(client, "?stocks=00700")

    assert await cache_probe.get("morning_brief:current_version") is None
    assert response.status_code == 503
    assert response.json() == {
        "error_code": "COMMON-5001",
        "message": "Service unavailable",
        "detail": {},
    }


async def _switch_versions(
    state_redis: redis.asyncio.Redis, template: dict[str, Any], recorded: dict[int, datetime]
) -> None:
    """Replace version n with n + 1, 300 times about 2 ms apart, each in one MULTI/EXEC as a
    build writes it; each version's record says its number in summary_short."""
    for version in range(2, 302):
        record = copy.deepcopy(template)
        record["event"]["summary_short"] = f"版本{version}"
        updated_at = datetime.now(UTC)
        recorded[version] = updated_at
        async with state_redis.pipeline(transaction=True) as pipe:
            pipe.set(f"morning_brief:v{version}", json.dumps([record], ensure_ascii=False))
            pipe.set("morning_brief:current_version", str(version))
            pipe.delete(f"morning_brief:v{version - 1}")
            pipe.set("morning_brief:last_updated", updated_at.isoformat())
            await pipe.execute()
        await asyncio.sleep(0.002)


async def get_morning_brief_version_replaced_mid_request(
    start_app, hkex_urls, cache_probe, state_redis
):
    """While builds keep replacing the version, every response is a version's own records
    with its own last_updated, or a 503 once the version was replaced on every read; never
    an empty brief."""
    hkex_urls(every=REFUSED_URL)
    await cache_probe.seed(6.0)

    async with start_app() as client:
        (template,) = await cache_probe.version(1)
        recorded = {1: datetime.fromisoformat(await cache_probe.get("morning_brief:last_updated"))}

        async def request(index: int) -> httpx.Response:
            await asyncio.sleep(index * 0.003)
            return await _get(client, "?stocks=00700")

        writer = asyncio.create_task(_switch_versions(state_redis, template, recorded))
        responses = await asyncio.gather(*(request(index) for index in range(200)))
        await writer

    served_versions = {
        response.json()["cache_version"] for response in responses if response.status_code == 200
    }
    # The requests overlapped the switches.
    assert len(served_versions) > 1
    for response in responses:
        body = response.json()
        if response.status_code == 503:
            assert body["error_code"] == "COMMON-5001"
            continue
        assert response.status_code == 200
        version = body["cache_version"]
        assert len(body["events"]) == 1
        expected_summary = SUMMARY_SHORT if version == 1 else f"版本{version}"
        assert body["events"][0]["event"]["summary_short"] == expected_summary
        assert datetime.fromisoformat(body["last_updated"]) == recorded[version]


async def get_morning_brief_state_redis_down_then_recovered(
    start_app, hkex_urls, cache_probe, infra
):
    """With the state Redis stopped the request is a 503, and it is served again once Redis
    is back, without a restart. The stream Redis being down doesn't affect it."""
    hkex_urls(every=REFUSED_URL)
    await cache_probe.seed(6.0, 4.5)

    async with start_app() as client:
        before = await _get(client, "?stocks=00700")

        infra.redis_state.stop()
        started = time.monotonic()
        down = await _get(client, "?stocks=00700")
        elapsed = time.monotonic() - started
        infra.redis_state.restore()
        recovered = await _get(client, "?stocks=00700")

        infra.redis_stream.stop()
        stream_down = await _get(client, "?stocks=00700")
        infra.redis_stream.restore()

    assert before.status_code == 200
    assert len(before.json()["events"]) == 2
    assert down.status_code == 503
    assert down.json()["error_code"] == "COMMON-5001"
    assert elapsed < 5
    assert recovered.status_code == 200
    assert recovered.json() == before.json()
    assert stream_down.status_code == 200
    assert stream_down.json() == before.json()


async def get_morning_brief_held_version_not_read(start_app, hkex_urls, cache_probe, monitor_state):
    """The version the startup build wrote is served from memory: each request reads only the
    pointer."""
    hkex_urls(every=REFUSED_URL)
    await cache_probe.seed(9.0, 7.5, 6.0)

    async with start_app() as client, monitor_state() as commands:
        responses = [await _get(client, "?stocks=00700") for _ in range(5)]

    assert [response.status_code for response in responses] == [200] * 5
    bodies = [response.json() for response in responses]
    assert all(body == bodies[0] for body in bodies)
    assert bodies[0]["cache_version"] == 1
    assert len(bodies[0]["events"]) == 3
    assert commands.count("GET morning_brief:v1") == 0
    assert commands.count("MGET morning_brief:current_version morning_brief:last_updated") == 5


async def get_morning_brief_version_read_once_after_restart(
    start_app, hkex_urls, cache_probe, monitor_state
):
    """After a restart the existing version isn't held: it is read once, then served from
    memory."""
    hkex_urls(every=REFUSED_URL)
    await cache_probe.seed(9.0, 7.5, 6.0)
    async with start_app() as client:
        before_restart = await _get(client, "?stocks=00700")

    async with start_app() as client, monitor_state() as commands:
        responses = [await _get(client, "?stocks=00700") for _ in range(5)]

    assert await cache_probe.version_keys() == ["morning_brief:v1"]
    assert before_restart.status_code == 200
    assert [response.status_code for response in responses] == [200] * 5
    assert all(response.json() == before_restart.json() for response in responses)
    assert commands.count("GET morning_brief:v1") == 1
    assert commands.count("MGET morning_brief:current_version morning_brief:last_updated") == 5
