from unittest.mock import AsyncMock

import pytest
from fastapi import Response

from app.api.routes import health
from app.api.schemas import ComponentStatus, HealthStatus
from app.db.connection import DatabaseClient
from app.redis.stream_client import StreamClient


@pytest.fixture
def db():
    client = AsyncMock(spec=DatabaseClient)
    client.fetch_one.return_value = (1,)
    return client


@pytest.fixture
def stream_client():
    client = AsyncMock(spec=StreamClient)
    client.ping.return_value = True
    return client


async def get_health_success(db, stream_client):
    response = Response()

    body = await health.get_health(response, db, stream_client)

    assert response.status_code == 200
    assert body.status is HealthStatus.HEALTHY
    assert body.database is ComponentStatus.OK
    assert body.redis is ComponentStatus.OK
    db.fetch_one.assert_awaited_once_with("SELECT 1")
    stream_client.ping.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("failing", "database", "redis"),
    [
        pytest.param(
            "database", ComponentStatus.ERROR, ComponentStatus.OK, id="database"
        ),
        pytest.param("redis", ComponentStatus.OK, ComponentStatus.ERROR, id="redis"),
    ],
)
async def get_health_component_unreachable(db, stream_client, failing, database, redis):
    """One unreachable component reports error and makes the service unhealthy."""
    probes = {"database": db.fetch_one, "redis": stream_client.ping}
    probes[failing].side_effect = ConnectionError()
    response = Response()

    body = await health.get_health(response, db, stream_client)

    assert response.status_code == 503
    assert body.status is HealthStatus.UNHEALTHY
    assert body.database is database
    assert body.redis is redis
