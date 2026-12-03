from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.common.errors import ServiceUnavailableError
from app.persistent import score_cache_store as score_cache_store_module
from app.persistent.score_cache_store import ScoreCacheStore
from app.redis import state_client as state_client_module
from app.redis.state_client import RedisStateClient

UPDATED_AT = datetime(2026, 9, 8, 3, 0, 5, tzinfo=UTC)


@pytest.fixture(autouse=True)
def reset_singleton(monkeypatch):
    monkeypatch.setattr(score_cache_store_module, "_score_cache_store", None)


@pytest.fixture
def state_client(monkeypatch):
    client = AsyncMock(spec=RedisStateClient)
    monkeypatch.setattr(state_client_module, "_redis_state_client", client)
    return client


async def get_current_version_success(state_client):
    state_client.get.return_value = "7"

    assert await ScoreCacheStore().get_current_version() == 7
    state_client.get.assert_awaited_once_with("morning_brief:current_version")


async def get_current_version_never_built(state_client):
    state_client.get.return_value = None

    assert await ScoreCacheStore().get_current_version() is None


async def incr_version_counter_success(state_client):
    state_client.incr.return_value = 8

    assert await ScoreCacheStore().incr_version_counter() == 8
    state_client.incr.assert_awaited_once_with("morning_brief:version_counter")


@pytest.mark.parametrize(
    ("old_version", "deleted"),
    [
        pytest.param(7, [mock.call.delete("morning_brief:v7")], id="replaces_old_version"),
        pytest.param(None, [], id="first_version"),
    ],
)
async def write_cache_version_success(state_client, old_version, deleted):
    pipe = MagicMock()
    state_client.multi_exec.side_effect = lambda build: build(pipe)

    await ScoreCacheStore().write_cache_version(
        8, '[{"stock_code": "00700"}]', UPDATED_AT, old_version
    )

    state_client.multi_exec.assert_awaited_once()
    assert pipe.mock_calls == [
        mock.call.set("morning_brief:v8", '[{"stock_code": "00700"}]'),
        mock.call.set("morning_brief:current_version", "8"),
        *deleted,
        mock.call.set("morning_brief:last_updated", "2026-09-08T03:00:05+00:00"),
    ]


def get_score_cache_store_not_initialized():
    with pytest.raises(ServiceUnavailableError):
        score_cache_store_module.get_score_cache_store()


def create_score_cache_store_success(state_client):
    store = score_cache_store_module.create_score_cache_store()

    assert score_cache_store_module.get_score_cache_store() is store
