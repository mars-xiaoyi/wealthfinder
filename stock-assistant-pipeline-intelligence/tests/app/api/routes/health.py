import asyncio
import gc
from typing import Any
from unittest.mock import AsyncMock

import pytest
import redis.exceptions
from fastapi import Response

from app.api.routes import health
from app.api.schemas import (
    ComponentStatus,
    HealthStatus,
    HKStockListStatus,
    LayerStatus,
)
from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.common.hk_stock_list import HKStockListCache
from app.common.stock import Stock
from app.config import (
    AggregationConfig,
    AppConfig,
    DatabaseConfig,
    EntityAnalysisConfig,
    HealthConfig,
    HttpConfig,
    LLMConfig,
    RedisConfig,
    ScoreCacheConfig,
    ScoringConfig,
)
from app.db.connection import DatabaseClient
from app.redis.state_client import RedisStateClient
from app.redis.stream_client import RedisStreamClient

SHORT_TIMEOUT_S = 0.05


COMPONENTS = ("database", "redis_stream", "redis_state")


def _probe(component: str, db: AsyncMock, redis_stream: AsyncMock, redis_state: AsyncMock) -> Any:
    """The mocked client call behind one health field."""
    probes = {
        "database": db.fetch_one,
        "redis_stream": redis_stream.ping,
        "redis_state": redis_state.ping,
    }
    return probes[component]


async def _hang_forever(*_args: object) -> None:
    await asyncio.Event().wait()


@pytest.fixture
def config():
    return AppConfig(
        db=DatabaseConfig(
            url="postgresql://localhost/sapi",
            pool_size=10,
            close_timeout_s=10,
            max_retry=3,
            retry_base_wait_ms=100,
        ),
        http=HttpConfig(timeout_s=120),
        health=HealthConfig(check_timeout_s=2, layer_restart_delay_s=1),
        redis=RedisConfig(
            stream_url="redis://localhost/0",
            state_url="redis://localhost/1",
            reconnect_interval_s=5,
            stream_claim_timeout_ms=300000,
        ),
        llm=LLMConfig(
            vertex_project="wealthfinder",
            vertex_location="global",
            api_timeout_s=30,
            rate_limit_backoff_s=60,
        ),
        entity_analysis=EntityAnalysisConfig(
            batch_size=10,
            batch_timeout_ms=5000,
            max_concurrent=3,
            max_retry=3,
            max_input_chars=30000,
            sadi_api_url="http://sadi:8000",
            consumer_name="sapi-entity-analysis-1",
        ),
        aggregation=AggregationConfig(
            batch_size=10,
            batch_timeout_ms=5000,
            max_concurrent=100,
            group_idle_timeout_s=60,
            db_flush_interval_s=300,
            max_retry=3,
            sliding_window_hours=4,
            event_max_timespan_hours=24,
            consumer_name="sapi-aggregation-1",
        ),
        scoring=ScoringConfig(
            batch_size=10,
            batch_timeout_ms=5000,
            max_concurrent=3,
            max_retry=3,
            consumer_name="sapi-scoring-1",
            source_config_ttl_s=60,
            admin_api_url="http://admin:8080",
            total_active_sources_default=4,
            event_type_score=[],
        ),
        score_cache=ScoreCacheConfig(
            batch_timeout_ms=5000,
            max_retry=3,
            orphan_cleanup_interval_s=3600,
            noise_filter_threshold=3.0,
            recency_decay_lambda=0.1,
            retention_days=90,
            full_fetch_page_size=1000,
            top_k_default=20,
            consumer_name="sapi-cache-1",
        ),
    )


@pytest.fixture
def db():
    client = AsyncMock(spec=DatabaseClient)
    client.fetch_one.return_value = (1,)
    return client


@pytest.fixture
def redis_stream():
    return AsyncMock(spec=RedisStreamClient)


@pytest.fixture
def redis_state():
    return AsyncMock(spec=RedisStateClient)


@pytest.fixture
def hk_stock_list():
    """A loaded HK Stock List."""
    return HKStockListCache(
        {"00700": Stock("00700", "HKEX", company_name_zh="騰訊控股", company_name_en="TENCENT")}
    )


@pytest.fixture
async def layer_tasks():
    """The registered layer Tasks: Entity Analysis running, the other layers not built yet."""
    entity_analysis = asyncio.create_task(_hang_forever())
    yield {"entity_analysis": entity_analysis}
    entity_analysis.cancel()
    await asyncio.gather(entity_analysis, return_exceptions=True)


@pytest.fixture(autouse=True)
def getters(monkeypatch, config, db, redis_stream, redis_state, hk_stock_list, layer_tasks):
    """Point every getter get_health calls at this test's config and mocks."""
    monkeypatch.setattr(health, "get_config", lambda: config)
    monkeypatch.setattr(health, "get_db_client", lambda: db)
    monkeypatch.setattr(health, "get_redis_stream_client", lambda: redis_stream)
    monkeypatch.setattr(health, "get_redis_state_client", lambda: redis_state)
    monkeypatch.setattr(health, "get_hk_stock_list_cache", lambda: hk_stock_list)
    monkeypatch.setattr(health, "get_layer_tasks", lambda: layer_tasks)


@pytest.fixture
async def unhandled_task_errors():
    """Exceptions asyncio reports as never retrieved ("Task exception was never retrieved").

    asyncio hands those reports to the event loop's exception handler; this replaces the
    handler with one that records them, so a test can assert none were raised.
    """
    reports: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: reports.append(ctx))
    return reports


async def get_health_success(layer_tasks, db, redis_stream, redis_state):
    """Everything up, the list loaded and every layer running: healthy."""
    running = [asyncio.create_task(_hang_forever()) for _ in range(3)]
    layer_tasks["aggregation"], layer_tasks["scoring"], layer_tasks["cache"] = running
    response = Response()

    try:
        body = await health.get_health(response)
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    assert response.status_code == 200
    assert body.status is HealthStatus.HEALTHY
    assert body.database is ComponentStatus.OK
    assert body.redis_stream is ComponentStatus.OK
    assert body.redis_state is ComponentStatus.OK
    assert body.hk_stock_list is HKStockListStatus.OK
    assert body.layers == LayerStatus(
        entity_analysis=ComponentStatus.OK,
        aggregation=ComponentStatus.OK,
        scoring=ComponentStatus.OK,
        cache=ComponentStatus.OK,
    )
    db.fetch_one.assert_awaited_once_with("SELECT 1")
    redis_stream.ping.assert_awaited_once()
    redis_state.ping.assert_awaited_once()


async def get_health_hk_stock_list_ready(db, redis_stream, redis_state):
    """Everything up and the list loaded: degraded, because only Entity Analysis is
    registered."""
    response = Response()

    body = await health.get_health(response)

    assert response.status_code == 200
    assert body.status is HealthStatus.DEGRADED
    assert body.database is ComponentStatus.OK
    assert body.redis_stream is ComponentStatus.OK
    assert body.redis_state is ComponentStatus.OK
    assert body.hk_stock_list is HKStockListStatus.OK
    assert body.layers == LayerStatus(
        entity_analysis=ComponentStatus.OK,
        aggregation=ComponentStatus.ERROR,
        scoring=ComponentStatus.ERROR,
        cache=ComponentStatus.ERROR,
    )
    db.fetch_one.assert_awaited_once_with("SELECT 1")
    redis_stream.ping.assert_awaited_once()
    redis_state.ping.assert_awaited_once()


async def _crash() -> None:
    raise RuntimeError("consumer loop bug")


async def get_health_layer_not_running(layer_tasks):
    """A stopped Entity Analysis Task reports error, which leaves the service degraded."""
    stopped = asyncio.create_task(_crash())
    await asyncio.gather(stopped, return_exceptions=True)
    layer_tasks["entity_analysis"] = stopped
    response = Response()

    body = await health.get_health(response)

    assert response.status_code == 200
    assert body.status is HealthStatus.DEGRADED
    assert body.database is ComponentStatus.OK
    assert body.redis_stream is ComponentStatus.OK
    assert body.redis_state is ComponentStatus.OK
    assert body.hk_stock_list is HKStockListStatus.OK
    assert body.layers == LayerStatus(
        entity_analysis=ComponentStatus.ERROR,
        aggregation=ComponentStatus.ERROR,
        scoring=ComponentStatus.ERROR,
        cache=ComponentStatus.ERROR,
    )


async def get_health_hk_stock_list_not_ready(monkeypatch, db, redis_stream, redis_state):
    monkeypatch.setattr(health, "get_hk_stock_list_cache", lambda: HKStockListCache({}))
    response = Response()

    body = await health.get_health(response)

    assert response.status_code == 503
    assert body.status is HealthStatus.UNHEALTHY
    assert body.database is ComponentStatus.OK
    assert body.redis_stream is ComponentStatus.OK
    assert body.redis_state is ComponentStatus.OK
    assert body.hk_stock_list is HKStockListStatus.NOT_READY
    assert body.layers == LayerStatus(
        entity_analysis=ComponentStatus.OK,
        aggregation=ComponentStatus.ERROR,
        scoring=ComponentStatus.ERROR,
        cache=ComponentStatus.ERROR,
    )
    db.fetch_one.assert_awaited_once_with("SELECT 1")
    redis_stream.ping.assert_awaited_once()
    redis_state.ping.assert_awaited_once()


@pytest.mark.parametrize(
    ("component", "error"),
    [
        pytest.param(
            "database",
            ServiceUnavailableError("DB unreachable", category=ErrorCategory.DB),
            id="database",
        ),
        pytest.param("redis_stream", redis.exceptions.ConnectionError("down"), id="redis_stream"),
        pytest.param("redis_state", redis.exceptions.TimeoutError("slow"), id="redis_state"),
    ],
)
async def get_health_dependency_error(db, redis_stream, redis_state, component, error):
    _probe(component, db, redis_stream, redis_state).side_effect = error
    response = Response()

    body = await health.get_health(response)

    assert response.status_code == 503
    assert body.status is HealthStatus.UNHEALTHY
    assert getattr(body, component) is ComponentStatus.ERROR
    for other in COMPONENTS:
        if other != component:
            assert getattr(body, other) is ComponentStatus.OK


@pytest.mark.parametrize("component", COMPONENTS)
async def get_health_dependency_timeout(config, db, redis_stream, redis_state, component):
    config.health.check_timeout_s = SHORT_TIMEOUT_S
    _probe(component, db, redis_stream, redis_state).side_effect = _hang_forever
    response = Response()

    body = await health.get_health(response)

    assert response.status_code == 503
    assert body.status is HealthStatus.UNHEALTHY
    assert getattr(body, component) is ComponentStatus.ERROR
    for other in COMPONENTS:
        if other != component:
            assert getattr(body, other) is ComponentStatus.OK


async def get_health_all_dependencies_timeout(config, db, redis_stream, redis_state):
    """The three checks run concurrently, so three hanging dependencies cost one timeout, not
    three."""
    config.health.check_timeout_s = 0.2
    for component in COMPONENTS:
        _probe(component, db, redis_stream, redis_state).side_effect = _hang_forever
    response = Response()
    loop = asyncio.get_running_loop()

    started = loop.time()
    body = await health.get_health(response)
    elapsed_s = loop.time() - started

    assert response.status_code == 503
    assert body.status is HealthStatus.UNHEALTHY
    for component in COMPONENTS:
        assert getattr(body, component) is ComponentStatus.ERROR
    assert 0.2 <= elapsed_s < 0.4


async def get_health_database_timeout_cleanup_blocks(config, db):
    """A paused Postgres: the timed-out query's cancellation cleanup never finishes.

    get_health must still answer once the timeout fires instead of waiting for that cleanup.
    """
    config.health.check_timeout_s = SHORT_TIMEOUT_S
    server_answers = asyncio.Event()

    async def query_on_paused_server(*_args: object) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await server_answers.wait()  # e.g. asyncpg's cancel request, unanswered
            raise

    db.fetch_one.side_effect = query_on_paused_server

    body = await asyncio.wait_for(
        health.get_health(Response()),
        timeout=1,
    )

    assert body.status is HealthStatus.UNHEALTHY
    assert body.database is ComponentStatus.ERROR
    assert body.redis_stream is ComponentStatus.OK
    assert body.redis_state is ComponentStatus.OK
    server_answers.set()


async def get_health_check_cancelled_itself(db):
    db.fetch_one.side_effect = asyncio.CancelledError
    response = Response()

    body = await health.get_health(response)

    assert response.status_code == 503
    assert body.status is HealthStatus.UNHEALTHY
    assert body.database is ComponentStatus.ERROR
    assert body.redis_stream is ComponentStatus.OK
    assert body.redis_state is ComponentStatus.OK


async def get_health_abandoned_check_fails_during_cleanup(config, db, unhandled_task_errors):
    """A timed-out check whose cleanup later fails must not surface as an unhandled error."""
    config.health.check_timeout_s = SHORT_TIMEOUT_S
    server_answers = asyncio.Event()

    async def query_failing_during_cleanup(*_args: object) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await server_answers.wait()
            raise ConnectionError("cancel request failed") from None

    db.fetch_one.side_effect = query_failing_during_cleanup

    body = await health.get_health(Response())
    server_answers.set()
    await asyncio.sleep(0.01)
    gc.collect()

    assert body.status is HealthStatus.UNHEALTHY
    assert body.database is ComponentStatus.ERROR
    assert body.redis_stream is ComponentStatus.OK
    assert body.redis_state is ComponentStatus.OK
    assert unhandled_task_errors == []


async def get_health_cancelled(db, unhandled_task_errors):
    """Cancelling the request stops its running checks, without unhandled errors from them."""
    server_answers = asyncio.Event()
    cleanup_ran = asyncio.Event()

    async def query_failing_during_cleanup(*_args: object) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await server_answers.wait()
            cleanup_ran.set()
            raise ConnectionError("cancel request failed") from None

    db.fetch_one.side_effect = query_failing_during_cleanup
    request = asyncio.create_task(health.get_health(Response()))
    await asyncio.sleep(0.01)

    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    server_answers.set()
    await asyncio.wait_for(cleanup_ran.wait(), timeout=1)
    await asyncio.sleep(0.01)
    gc.collect()

    assert unhandled_task_errors == []
