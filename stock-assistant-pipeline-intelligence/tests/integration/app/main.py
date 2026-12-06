import asyncio
import time
from datetime import datetime, timedelta
from typing import Any

import pytest
import structlog.testing

from app import logger, main
from app.common import error_codes
from app.common.error_categories import ErrorCategory
from tests.integration.conftest import REFUSED_URL, SUMMARY_SHORT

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
