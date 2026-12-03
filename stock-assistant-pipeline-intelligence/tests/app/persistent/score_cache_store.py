from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis.exceptions

from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.persistent import score_cache_store as score_cache_store_module
from app.persistent.score_cache_store import ScoreCachePointer, ScoreCacheStore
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


async def get_current_pointer_success(state_client):
    state_client.mget.return_value = ["7", "2026-09-08T03:00:05+00:00"]

    pointer = await ScoreCacheStore().get_current_pointer()

    assert pointer == ScoreCachePointer(version=7, last_updated=UPDATED_AT)
    state_client.mget.assert_awaited_once_with(
        ["morning_brief:current_version", "morning_brief:last_updated"]
    )


async def get_current_pointer_never_built(state_client):
    state_client.mget.return_value = [None, None]

    assert await ScoreCacheStore().get_current_pointer() is None


async def read_cache_version_success(state_client):
    state_client.get.return_value = '[{"stock_code": "00700"}]'

    assert await ScoreCacheStore().read_cache_version(7) == '[{"stock_code": "00700"}]'
    state_client.get.assert_awaited_once_with("morning_brief:v7")


async def read_cache_version_missing(state_client):
    state_client.get.return_value = None

    assert await ScoreCacheStore().read_cache_version(7) is None


REDIS_UNREACHABLE_ERRORS = [
    pytest.param(redis.exceptions.ConnectionError("refused"), id="connection_error"),
    pytest.param(redis.exceptions.TimeoutError("timed out"), id="timeout"),
]


def _assert_redis_unreachable(exc_info, error):
    assert exc_info.value.error_code == "COMMON-5001"
    assert exc_info.value.category is ErrorCategory.REDIS
    assert exc_info.value.__cause__ is error


@pytest.mark.parametrize("error", REDIS_UNREACHABLE_ERRORS)
async def get_current_version_redis_unreachable(state_client, error):
    state_client.get.side_effect = error

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await ScoreCacheStore().get_current_version()

    _assert_redis_unreachable(exc_info, error)


@pytest.mark.parametrize("error", REDIS_UNREACHABLE_ERRORS)
async def get_current_pointer_redis_unreachable(state_client, error):
    state_client.mget.side_effect = error

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await ScoreCacheStore().get_current_pointer()

    _assert_redis_unreachable(exc_info, error)


@pytest.mark.parametrize("error", REDIS_UNREACHABLE_ERRORS)
async def read_cache_version_redis_unreachable(state_client, error):
    state_client.get.side_effect = error

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await ScoreCacheStore().read_cache_version(7)

    _assert_redis_unreachable(exc_info, error)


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
