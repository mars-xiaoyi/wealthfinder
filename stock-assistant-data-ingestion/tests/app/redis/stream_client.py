from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis.asyncio

from app.redis import stream_client


@pytest.fixture
def redis_mock():
    client = MagicMock()
    client.ping = AsyncMock(return_value=True)
    client.aclose = AsyncMock()
    client.xadd = AsyncMock()
    client.xreadgroup = AsyncMock()
    client.xack = AsyncMock(return_value=1)
    client.xautoclaim = AsyncMock()
    client.xgroup_create = AsyncMock(return_value=True)
    return client


@pytest.fixture
def client(redis_mock):
    return stream_client.StreamClient(redis_mock, 10000)


async def stream_client_publish_success(client, redis_mock):
    redis_mock.xadd.return_value = "1712345678901-0"

    message_id = await client.publish("stream:raw_news_inserted", {"raw_id": "raw-1"})

    assert message_id == "1712345678901-0"
    redis_mock.xadd.assert_awaited_once_with(
        "stream:raw_news_inserted", {"raw_id": "raw-1"}, maxlen=10000, approximate=True
    )


async def stream_client_read_group_success(client, redis_mock):
    redis_mock.xreadgroup.return_value = [
        [
            "stream:raw_news_inserted",
            [("1-0", {"raw_id": "raw-1"}), ("2-0", {"raw_id": "raw-2"})],
        ]
    ]

    messages = await client.read_group(
        "stream:raw_news_inserted", "sadi-cleaner", "sadi-cleaner-1", 10, 5000
    )

    assert messages == [
        {"id": "1-0", "fields": {"raw_id": "raw-1"}},
        {"id": "2-0", "fields": {"raw_id": "raw-2"}},
    ]
    redis_mock.xreadgroup.assert_awaited_once_with(
        groupname="sadi-cleaner",
        consumername="sadi-cleaner-1",
        streams={"stream:raw_news_inserted": ">"},
        count=10,
        block=5000,
    )


async def stream_client_read_group_nothing_read(client, redis_mock):
    redis_mock.xreadgroup.return_value = []

    messages = await client.read_group(
        "stream:raw_news_inserted", "sadi-cleaner", "sadi-cleaner-1", 10, 5000
    )

    assert messages == []
    redis_mock.xreadgroup.assert_awaited_once_with(
        groupname="sadi-cleaner",
        consumername="sadi-cleaner-1",
        streams={"stream:raw_news_inserted": ">"},
        count=10,
        block=5000,
    )


async def stream_client_ack_success(client, redis_mock):
    await client.ack("stream:raw_news_inserted", "sadi-cleaner", "1-0")

    redis_mock.xack.assert_awaited_once_with(
        "stream:raw_news_inserted", "sadi-cleaner", "1-0"
    )


async def stream_client_autoclaim_success(client, redis_mock):
    redis_mock.xautoclaim.return_value = [
        "0-0",
        [("3-0", {"raw_id": "raw-3"}), ("4-0", {"raw_id": "raw-4"})],
        [],
    ]

    messages = await client.autoclaim(
        "stream:raw_news_inserted", "sadi-cleaner", "sadi-cleaner-1", 30000, 10
    )

    assert messages == [
        {"id": "3-0", "fields": {"raw_id": "raw-3"}},
        {"id": "4-0", "fields": {"raw_id": "raw-4"}},
    ]
    redis_mock.xautoclaim.assert_awaited_once_with(
        "stream:raw_news_inserted",
        "sadi-cleaner",
        "sadi-cleaner-1",
        min_idle_time=30000,
        count=10,
    )


async def stream_client_autoclaim_nothing_pending(client, redis_mock):
    redis_mock.xautoclaim.return_value = ["0-0", [], []]

    messages = await client.autoclaim(
        "stream:raw_news_inserted", "sadi-cleaner", "sadi-cleaner-1", 30000, 10
    )

    assert messages == []


async def stream_client_create_group_if_not_exists_success(client, redis_mock):
    await client.create_group_if_not_exists("stream:raw_news_inserted", "sadi-cleaner")

    redis_mock.xgroup_create.assert_awaited_once_with(
        "stream:raw_news_inserted", "sadi-cleaner", id="0", mkstream=True
    )


async def stream_client_create_group_if_not_exists_already_exists(client, redis_mock):
    redis_mock.xgroup_create.side_effect = redis.asyncio.ResponseError(
        "BUSYGROUP Consumer Group name already exists"
    )

    await client.create_group_if_not_exists("stream:raw_news_inserted", "sadi-cleaner")

    redis_mock.xgroup_create.assert_awaited_once_with(
        "stream:raw_news_inserted", "sadi-cleaner", id="0", mkstream=True
    )


async def stream_client_create_group_if_not_exists_other_response_error(
    client, redis_mock
):
    redis_mock.xgroup_create.side_effect = redis.asyncio.ResponseError("WRONGTYPE")

    with pytest.raises(redis.asyncio.ResponseError):
        await client.create_group_if_not_exists(
            "stream:raw_news_inserted", "sadi-cleaner"
        )


async def stream_client_ping_success(client, redis_mock):
    assert await client.ping() is True

    redis_mock.ping.assert_awaited_once_with()


async def stream_client_close_success(client, redis_mock):
    await client.close()

    redis_mock.aclose.assert_awaited_once_with()


async def create_stream_client_success(redis_mock):
    with mock.patch.object(
        redis.asyncio.Redis, "from_url", return_value=redis_mock
    ) as from_url:
        client = await stream_client.create_stream_client("redis://localhost/0", 500)

    from_url.assert_called_once_with("redis://localhost/0", decode_responses=True)
    redis_mock.ping.assert_awaited_once_with()
    redis_mock.xadd.return_value = "1-0"
    await client.publish("stream:raw_news_inserted", {"raw_id": "raw-1"})
    redis_mock.xadd.assert_awaited_once_with(
        "stream:raw_news_inserted", {"raw_id": "raw-1"}, maxlen=500, approximate=True
    )


async def create_stream_client_unreachable(redis_mock):
    redis_mock.ping.side_effect = redis.asyncio.ConnectionError("down")

    with (
        mock.patch.object(redis.asyncio.Redis, "from_url", return_value=redis_mock),
        pytest.raises(redis.asyncio.ConnectionError),
    ):
        await stream_client.create_stream_client("redis://localhost/0", 10000)
