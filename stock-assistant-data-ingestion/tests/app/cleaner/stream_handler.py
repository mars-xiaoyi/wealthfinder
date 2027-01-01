from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.cleaner import stream_handler
from app.redis.stream_client import StreamClient


@pytest.fixture
def stream_client():
    return AsyncMock(spec=StreamClient)


@pytest.fixture
def handler(stream_client):
    return stream_handler.StreamHandler(stream_client)


async def stream_handler_ensure_consumer_group_success(handler, stream_client):
    await handler.ensure_consumer_group()

    stream_client.create_group_if_not_exists.assert_awaited_once_with(
        "stream:raw_news_inserted", "sadi-cleaner"
    )


async def stream_handler_read_messages_success(handler, stream_client):
    stream_client.read_group.return_value = [
        {"id": "1-0", "fields": {"raw_id": "raw-1"}},
        {"id": "2-0", "fields": {"raw_id": "raw-2"}},
    ]

    messages = await handler.read_messages()

    assert messages == [
        stream_handler.StreamMessage(message_id="1-0", raw_id="raw-1"),
        stream_handler.StreamMessage(message_id="2-0", raw_id="raw-2"),
    ]
    stream_client.read_group.assert_awaited_once_with(
        stream="stream:raw_news_inserted",
        group="sadi-cleaner",
        consumer="sadi-cleaner-1",
        count=10,
        block_ms=5000,
    )


async def stream_handler_read_messages_nothing_read(handler, stream_client):
    """Nothing read gives an empty list; a caller's count is passed through."""
    stream_client.read_group.return_value = []

    messages = await handler.read_messages(count=20)

    assert messages == []
    stream_client.read_group.assert_awaited_once_with(
        stream="stream:raw_news_inserted",
        group="sadi-cleaner",
        consumer="sadi-cleaner-1",
        count=20,
        block_ms=5000,
    )


async def stream_handler_reclaim_pending_success(handler, stream_client):
    stream_client.autoclaim.return_value = [
        {"id": "1-0", "fields": {"raw_id": "raw-1"}},
        {"id": "2-0", "fields": {"raw_id": "raw-2"}},
    ]

    messages = await handler.reclaim_pending(min_idle_ms=60000)

    assert messages == [
        stream_handler.StreamMessage(message_id="1-0", raw_id="raw-1"),
        stream_handler.StreamMessage(message_id="2-0", raw_id="raw-2"),
    ]
    stream_client.autoclaim.assert_awaited_once_with(
        stream="stream:raw_news_inserted",
        group="sadi-cleaner",
        consumer="sadi-cleaner-1",
        min_idle_ms=60000,
        count=10,
    )


async def stream_handler_reclaim_pending_nothing_pending(handler, stream_client):
    """Nothing reclaimed gives an empty list; a caller's count is passed through."""
    stream_client.autoclaim.return_value = []

    messages = await handler.reclaim_pending(min_idle_ms=30000, count=20)

    assert messages == []
    stream_client.autoclaim.assert_awaited_once_with(
        stream="stream:raw_news_inserted",
        group="sadi-cleaner",
        consumer="sadi-cleaner-1",
        min_idle_ms=30000,
        count=20,
    )


async def stream_handler_ack_success(handler, stream_client):
    await handler.ack("1-0")

    stream_client.ack.assert_awaited_once_with(
        "stream:raw_news_inserted", "sadi-cleaner", "1-0"
    )


async def stream_handler_publish_cleaned_success(handler, stream_client):
    await handler.publish_cleaned(UUID("0f8fad5b-d9cb-469f-a165-70867728950e"))

    stream_client.publish.assert_awaited_once_with(
        "stream:raw_news_cleaned",
        {"cleaned_id": "0f8fad5b-d9cb-469f-a165-70867728950e", "v": "1"},
    )
