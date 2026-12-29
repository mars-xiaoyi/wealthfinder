import asyncio
from unittest import mock
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import redis.exceptions

from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.config import RedisConfig, ScoreCacheConfig
from app.db.errors import DatabaseError
from app.redis import stream_client as stream_client_module
from app.redis.stream_client import RedisStreamClient, StreamMessage
from app.score_cache import score_cache_service as score_cache_service_module
from app.score_cache.score_cache_consumer import ScoreCacheConsumer
from app.score_cache.score_cache_service import ScoreCacheService

# A loop that never ends shows up as a hang, so fail fast instead.
pytestmark = [pytest.mark.timeout(5)]

CONFIG = ScoreCacheConfig(
    batch_timeout_ms=50,
    noise_filter_threshold=3.0,
    recency_decay_lambda=0.1,
    retention_days=90,
    full_fetch_page_size=1000,
    top_k_default=20,
    consumer_name="pod-1",
)
REDIS_CONFIG = RedisConfig(
    stream_url="redis://localhost/0",
    state_url="redis://localhost/1",
    reconnect_interval_s=3,
    stream_claim_timeout_ms=1500,
)
ID_A = UUID("00000000-0000-0000-0000-0000000000e1")
ID_B = UUID("00000000-0000-0000-0000-0000000000e2")
ID_C = UUID("00000000-0000-0000-0000-0000000000e3")
MESSAGE_A = StreamMessage(id="1-0", fields={"event_id": str(ID_A), "v": "1"})
MESSAGE_B = StreamMessage(id="2-0", fields={"event_id": str(ID_B), "v": "1"})
MESSAGE_C = StreamMessage(id="4-0", fields={"event_id": str(ID_C), "v": "1"})
# A later score of A's Event, as a separate stream entry.
MESSAGE_A2 = StreamMessage(id="3-0", fields={"event_id": str(ID_A), "v": "1"})
INVALID_FIELDS = [
    pytest.param({"v": "1"}, id="missing_event_id"),
    pytest.param({"event_id": "not-a-uuid", "v": "1"}, id="invalid_event_id"),
]
# A read that waits out its whole block time, with nothing to read.
IDLE = "idle"
# Taken before any test patches asyncio.sleep, so an idle read still waits.
_real_sleep = asyncio.sleep


@pytest.fixture
def redis_stream(monkeypatch):
    client = AsyncMock(spec=RedisStreamClient)
    monkeypatch.setattr(stream_client_module, "_redis_stream_client", client)
    return client


@pytest.fixture
def service(monkeypatch):
    score_cache_service = AsyncMock(spec=ScoreCacheService)
    monkeypatch.setattr(score_cache_service_module, "_score_cache_service", score_cache_service)
    return score_cache_service


def _script_reads(redis_stream: AsyncMock, reads: list[object]) -> None:
    """Answer each read_from() with the next of reads (messages, IDLE or an exception to
    raise), then cancel the loop."""
    remaining = iter([*reads, asyncio.CancelledError()])

    async def read_from(*_args: object, block_ms: int, **_kwargs: object) -> object:
        result = next(remaining)
        if result == IDLE:
            await _real_sleep(block_ms / 1000)
            return []
        if isinstance(result, BaseException):
            raise result
        return list(result)  # type: ignore[call-overload]

    redis_stream.read_from.side_effect = read_from


async def _run(redis_stream: AsyncMock, reads: list[object]) -> AsyncMock:
    """Run start() over the scripted reads until the script cancels it. Returns the patched
    asyncio.sleep, so its awaits can be checked."""
    _script_reads(redis_stream, reads)
    with (
        mock.patch("asyncio.sleep", new=AsyncMock()) as sleep,
        pytest.raises(asyncio.CancelledError),
    ):
        await ScoreCacheConsumer(CONFIG, REDIS_CONFIG).start()
    return sleep


def _ack_call(*messages: StreamMessage) -> object:
    return mock.call("stream:event_scored", "sapi-cache", *(message.id for message in messages))


async def start_success(redis_stream, service):
    """One build from every Event of the batch, each once; then every message is ACKed."""
    sleep = await _run(redis_stream, [[MESSAGE_A, MESSAGE_B, MESSAGE_A2], IDLE])

    redis_stream.create_group_if_not_exists.assert_awaited_once_with(
        "stream:event_scored", "sapi-cache"
    )
    first_read = redis_stream.read_from.await_args_list[0]
    assert first_read == mock.call(
        "stream:event_scored", "sapi-cache", "pod-1", count=None, block_ms=50
    )
    service.build_new_version.assert_awaited_once_with([ID_A, ID_B])
    assert redis_stream.ack.await_args_list == [_ack_call(MESSAGE_A, MESSAGE_B, MESSAGE_A2)]
    sleep.assert_not_awaited()


async def start_coalesces_batch(redis_stream, service):
    """Messages arriving within the batch timeout of the first one share its build; a message
    after it starts the next batch."""
    await _run(redis_stream, [[MESSAGE_A], [MESSAGE_B], IDLE, [MESSAGE_C], IDLE])

    assert service.build_new_version.await_args_list == [
        mock.call([ID_A, ID_B]),
        mock.call([ID_C]),
    ]
    assert redis_stream.ack.await_args_list == [
        _ack_call(MESSAGE_A, MESSAGE_B),
        _ack_call(MESSAGE_C),
    ]
    blocks_ms = [call.kwargs["block_ms"] for call in redis_stream.read_from.await_args_list]
    # A batch's first read blocks the whole timeout, every other one only what is left of it.
    assert len(blocks_ms) == 6
    assert blocks_ms[0] == blocks_ms[3] == blocks_ms[5] == 50
    assert all(0 < blocks_ms[i] < 50 for i in (1, 2, 4))
    assert blocks_ms[1] >= blocks_ms[2]
    assert all(call.kwargs["count"] is None for call in redis_stream.read_from.await_args_list)


async def start_nothing_to_read(redis_stream, service):
    await _run(redis_stream, [IDLE, IDLE])

    service.build_new_version.assert_not_awaited()
    redis_stream.ack.assert_not_awaited()


@pytest.mark.parametrize("fields", INVALID_FIELDS)
async def start_invalid_event_id(redis_stream, service, fields):
    """A message without a valid event_id is left out of the build and left un-ACKed; the rest
    of its batch is built and ACKed."""
    invalid = StreamMessage(id="5-0", fields=fields)

    await _run(redis_stream, [[invalid, MESSAGE_A], IDLE])

    service.build_new_version.assert_awaited_once_with([ID_A])
    assert redis_stream.ack.await_args_list == [_ack_call(MESSAGE_A)]


@pytest.mark.parametrize("fields", INVALID_FIELDS)
async def start_only_invalid_event_ids(redis_stream, service, fields):
    """A batch with no valid event_id builds nothing and ACKs nothing."""
    await _run(redis_stream, [[StreamMessage(id="5-0", fields=fields)], IDLE])

    service.build_new_version.assert_not_awaited()
    redis_stream.ack.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(DatabaseError("connection refused", category=ErrorCategory.DB), id="database"),
        pytest.param(
            ServiceUnavailableError("Redis state connection error", category=ErrorCategory.REDIS),
            id="redis_state",
        ),
        pytest.param(RuntimeError("bug"), id="unexpected"),
    ],
)
async def start_build_failed(redis_stream, service, error):
    """A failed build leaves its batch un-ACKed, and the next batch is still built."""
    service.build_new_version.side_effect = [error, None]

    sleep = await _run(redis_stream, [[MESSAGE_A], IDLE, [MESSAGE_B], IDLE])

    assert service.build_new_version.await_args_list == [mock.call([ID_A]), mock.call([ID_B])]
    assert redis_stream.ack.await_args_list == [_ack_call(MESSAGE_B)]
    sleep.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(redis.exceptions.ConnectionError("refused"), id="connection_error"),
        pytest.param(redis.exceptions.TimeoutError("timed out"), id="timeout"),
    ],
)
async def start_read_redis_unreachable(redis_stream, service, error):
    """An unreachable stream Redis drops the batch being read, waits the reconnect interval,
    and reading goes on."""
    sleep = await _run(redis_stream, [[MESSAGE_A], error, [MESSAGE_B], IDLE])

    sleep.assert_awaited_once_with(3)
    service.build_new_version.assert_awaited_once_with([ID_B])
    assert redis_stream.ack.await_args_list == [_ack_call(MESSAGE_B)]


async def start_ack_redis_unreachable(redis_stream, service):
    """A failed ACK waits the reconnect interval, and reading goes on."""
    redis_stream.ack.side_effect = [redis.exceptions.ConnectionError("refused"), None]

    sleep = await _run(redis_stream, [[MESSAGE_A], IDLE, [MESSAGE_B], IDLE])

    sleep.assert_awaited_once_with(3)
    assert service.build_new_version.await_args_list == [mock.call([ID_A]), mock.call([ID_B])]
    assert redis_stream.ack.await_args_list == [_ack_call(MESSAGE_A), _ack_call(MESSAGE_B)]
