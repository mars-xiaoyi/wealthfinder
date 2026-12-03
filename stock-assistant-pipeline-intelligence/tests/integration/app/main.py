import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
import redis.asyncio
import structlog.testing

from app import logger, main
from app.common import error_codes
from app.common.error_categories import ErrorCategory
from tests.integration.conftest import REFUSED_URL, Infra

pytestmark = [pytest.mark.live, pytest.mark.timeout(120)]

REQUEST_TIMEOUT_S = 10

NOT_READY_BODY = {
    "status": "unhealthy",
    "database": "ok",
    "redis_stream": "ok",
    "redis_state": "ok",
    "hk_stock_list": "not_ready",
    "layers": {
        "entity_analysis": "ok",
        "aggregation": "ok",
        "scoring": "ok",
        "cache": "error",
    },
}


async def lifespan_hk_stock_list_load_failed(start_app, hkex_urls):
    """With HKEX unreachable, startup still completes and GET /v1/health reports not_ready."""
    hkex_urls(every=REFUSED_URL)

    with structlog.testing.capture_logs(processors=[logger.add_sapi_error_fields]) as logs:
        async with start_app() as client:
            response = await asyncio.wait_for(client.get("/v1/health"), REQUEST_TIMEOUT_S)

    failures = [log for log in logs if log["event"] == "hk_stock_list_startup_load_failed"]
    assert len(failures) == 1
    assert failures[0]["log_level"] == "critical"
    assert failures[0]["category"] == ErrorCategory.STOCK_LIST
    assert failures[0]["error_code"] == error_codes.UPSTREAM_UNAVAILABLE
    assert response.status_code == 503
    assert response.json() == NOT_READY_BODY


async def lifespan_shutdown_db_unresponsive(infra, monkeypatch):
    """Closing the pool against a paused Postgres gives up after DB_CLOSE_TIMEOUT_S."""
    monkeypatch.setenv("DB_CLOSE_TIMEOUT_S", "1")

    async with main.app.router.lifespan_context(main.app):
        infra.postgres.pause()
        started = time.monotonic()

    assert 1 <= time.monotonic() - started < 2


# Seeded Events are aggregated an hour ago unless a case says otherwise: inside the retention
# window, and all with the same recency, so the version ranks them by stored score.
SUMMARY_SHORT = "騰訊業績超預期"
_INSERT_EVENT_SQL = """
    INSERT INTO events (
        event_id, exchange, stock_code, event_type_primary, event_type_secondary, source_list,
        first_seen_at, last_seen_at, brief_summary, aggregation_updated_at,
        published_aggregation_updated_at, updated_at, created_at
    )
    VALUES ($1, 'HKEX', '00700', 'EARNINGS', '[]'::jsonb, $2, $3, $3, $4, $3, $3, $3, $3)
"""
_INSERT_EVENT_SCORE_SQL = """
    INSERT INTO event_scores (
        score_id, event_id, abs_final_score, base_rule_score, stock_impact_score, direction,
        llm_fallback, rule_score_detail, llm_score_detail, scored_at,
        scored_aggregation_updated_at, updated_at, created_at
    )
    VALUES ($1, $2, $3, $4, 0, 1, false, $5, $6, $7, $7, $7, $7)
"""
_RULE_SCORE_DETAIL = json.dumps(
    {
        "version": "v1.0.0",
        "output": {
            "event_type_score": 8.0,
            "source_authority_score": 7.0,
            "sentiment_strength_score": 6.0,
            "source_heat_score": 5.0,
        },
    }
)
_LLM_SCORE_DETAIL = json.dumps(
    {"version": "v1.2.0", "output": {"stock_impact_score": 0.0, "adjustment_reason": "業績勝預期"}},
    ensure_ascii=False,
)


class ScoreCacheProbe:
    """The test's own view of the cache's storage: scored Events seeded as Scoring writes them,
    and the morning_brief:* keys read raw."""

    def __init__(self, infra: Infra, state: redis.asyncio.Redis):
        self._database_url = infra.env()["DATABASE_URL"]
        self._state = state

    async def seed(
        self, *abs_final_scores: float, aggregated_ago: timedelta = timedelta(hours=1)
    ) -> list[uuid.UUID]:
        """Store one scored Event per stored abs_final_score, all aggregated aggregated_ago;
        returns their event_ids in the same order."""
        aggregated_at = datetime.now(UTC) - aggregated_ago
        source_list = json.dumps(
            [
                {
                    "source_name": "HKEX",
                    "url": "https://www.hkexnews.hk/a.pdf",
                    "published_at": aggregated_at.isoformat(),
                }
            ]
        )
        brief_summary = json.dumps(
            {
                "version": "v1.0.0",
                "aggregation_updated_at": aggregated_at.isoformat(),
                "fallback": False,
                "output": {
                    "summary_short": SUMMARY_SHORT,
                    "summary_full": "騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
                    "key_numbers": ["收入增長 12%"],
                },
            },
            ensure_ascii=False,
        )
        event_ids = [uuid.uuid4() for _ in abs_final_scores]
        conn = await asyncpg.connect(self._database_url)
        try:
            async with conn.transaction():
                await conn.executemany(
                    _INSERT_EVENT_SQL,
                    [
                        (event_id, source_list, aggregated_at, brief_summary)
                        for event_id in event_ids
                    ],
                )
                await conn.executemany(
                    _INSERT_EVENT_SCORE_SQL,
                    [
                        (
                            uuid.uuid4(),
                            event_id,
                            score,
                            score * 0.8,
                            _RULE_SCORE_DETAIL,
                            _LLM_SCORE_DETAIL,
                            aggregated_at,
                        )
                        for event_id, score in zip(event_ids, abs_final_scores, strict=True)
                    ],
                )
        finally:
            await conn.close()
        return event_ids

    async def aggregation_updated_at(self, event_id: uuid.UUID) -> datetime:
        conn = await asyncpg.connect(self._database_url)
        try:
            value: datetime = await conn.fetchval(
                "SELECT aggregation_updated_at FROM events WHERE event_id = $1", event_id
            )
        finally:
            await conn.close()
        return value

    async def get(self, key: str) -> str | None:
        value: str | None = await self._state.get(key)
        return value

    async def delete(self, *keys: str) -> None:
        await self._state.delete(*keys)

    async def version_keys(self) -> list[str]:
        """Every morning_brief:v<n> key, sorted."""
        keys = await self._state.keys("morning_brief:v*")
        return sorted(key for key in keys if key.removeprefix("morning_brief:v").isdigit())

    async def version(self, version: int) -> list[dict[str, Any]]:
        """The records stored as morning_brief:v<version>."""
        records: list[dict[str, Any]] = json.loads(
            await self._state.get(f"morning_brief:v{version}")
        )
        return records

    async def truncate(self) -> None:
        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute("TRUNCATE event_scores, event_entity_map, events, entity_events")
        finally:
            await conn.close()


@pytest.fixture
async def cache_probe(infra: Infra) -> AsyncIterator[ScoreCacheProbe]:
    state = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_state.port}/0", decode_responses=True
    )
    await state.flushall()
    probe = ScoreCacheProbe(infra, state)
    await probe.truncate()
    yield probe
    await state.aclose()


def _ids(records: list[dict[str, Any]]) -> list[str]:
    return [record["event_id"] for record in records]


async def lifespan_score_cache_built_ranked(start_app, hkex_urls, cache_probe):
    """The startup build stores every Event at or above the threshold, ranked, as version 1."""
    hkex_urls(every=REFUSED_URL)
    e1, e2, e3, e4 = await cache_probe.seed(6.0, 3.0, 2.9, 4.5)

    async with start_app():
        pass

    raw = await cache_probe.get("morning_brief:v1")
    records = await cache_probe.version(1)
    last_updated = datetime.fromisoformat(await cache_probe.get("morning_brief:last_updated"))
    assert await cache_probe.get("morning_brief:current_version") == "1"
    assert await cache_probe.get("morning_brief:version_counter") == "1"
    assert await cache_probe.version_keys() == ["morning_brief:v1"]
    assert last_updated.utcoffset() == timedelta(0)
    assert _ids(records) == [str(e1), str(e4), str(e2)]
    assert str(e3) not in raw
    assert [record["score"]["stored_base_rule_score"] for record in records] == pytest.approx(
        [4.8, 3.6, 2.4]
    )
    assert [record["score"]["direction"] for record in records] == [1, 1, 1]
    assert [
        datetime.fromisoformat(record["event"]["aggregation_updated_at"]) for record in records
    ] == [await cache_probe.aggregation_updated_at(event_id) for event_id in (e1, e4, e2)]
    assert SUMMARY_SHORT in raw
    assert "\\u" not in raw


@pytest.mark.parametrize(("at_or_above", "below"), [(250, 20), (200, 0)])
async def lifespan_score_cache_built_across_pages(
    start_app, hkex_urls, cache_probe, at_or_above, below
):
    """Every Event at or above the threshold is read once, across 100-row pages."""
    hkex_urls(every=REFUSED_URL)
    kept = await cache_probe.seed(*[3.0 + index / 1000 for index in range(at_or_above)])
    await cache_probe.seed(*[2.0] * below)

    async with start_app(CACHE_FULL_FETCH_PAGE_SIZE="100"):
        pass

    ids = _ids(await cache_probe.version(1))
    assert len(ids) == at_or_above
    assert set(ids) == {str(event_id) for event_id in kept}


async def lifespan_score_cache_existing_version_kept(start_app, hkex_urls, cache_probe):
    """A restart leaves an existing version alone; once it is gone, the next version number
    comes from the counter."""
    hkex_urls(every=REFUSED_URL)
    e1, e2, _, e4 = await cache_probe.seed(6.0, 3.0, 2.9, 4.5)
    async with start_app():
        pass
    built = await cache_probe.get("morning_brief:v1")
    (e5,) = await cache_probe.seed(6.5)

    async with start_app():
        pass

    assert await cache_probe.get("morning_brief:current_version") == "1"
    assert await cache_probe.get("morning_brief:version_counter") == "1"
    assert await cache_probe.get("morning_brief:v1") == built
    assert await cache_probe.version_keys() == ["morning_brief:v1"]

    await cache_probe.delete(
        "morning_brief:current_version", "morning_brief:last_updated", "morning_brief:v1"
    )
    async with start_app():
        pass

    assert await cache_probe.get("morning_brief:current_version") == "2"
    assert await cache_probe.get("morning_brief:version_counter") == "2"
    assert await cache_probe.version_keys() == ["morning_brief:v2"]
    assert _ids(await cache_probe.version(2)) == [str(e5), str(e1), str(e4), str(e2)]


async def lifespan_score_cache_retention_window(start_app, hkex_urls, cache_probe):
    """Events aggregated before the 90-day retention window are left out of the build."""
    hkex_urls(every=REFUSED_URL)
    (e8,) = await cache_probe.seed(9.0, aggregated_ago=timedelta(days=91))
    (e9,) = await cache_probe.seed(4.0, aggregated_ago=timedelta(days=89))

    async with start_app():
        pass

    assert _ids(await cache_probe.version(1)) == [str(e9)]
    assert str(e8) not in await cache_probe.get("morning_brief:v1")
