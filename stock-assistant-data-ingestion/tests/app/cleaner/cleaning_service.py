import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.cleaner import cleaning_service
from app.cleaner.stream_handler import StreamHandler, StreamMessage
from app.common.exceptions import ServiceUnavailableException
from app.config import CleanConfig
from app.db.connection import DatabaseClient

RAW_ID = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
CLEANED_ID = UUID("7c9e6679-7425-40de-944b-e07fc1f90ae7")
FETCH_RAW_NEWS_SQL = (
    "SELECT raw_id, source_name, source_url, title, body, published_at, "
    "created_at, raw_hash, extra_metadata, is_deleted, deleted_reason "
    "FROM raw_news WHERE raw_id = $1 AND is_deleted = FALSE"
)
ALREADY_CLEANED_SQL = "SELECT 1 FROM cleaned_news WHERE raw_id = $1"
MARK_DELETED_SQL = (
    "UPDATE raw_news SET is_deleted = TRUE, deleted_reason = $1 WHERE raw_id = $2"
)
INSERT_CLEANED_SQL = (
    "INSERT INTO cleaned_news (cleaned_id, raw_id, title_cleaned, body_cleaned, "
    "created_at) VALUES ($1, $2, $3, $4, $5)"
)


@pytest.fixture
def db():
    return AsyncMock(spec=DatabaseClient)


@pytest.fixture
def stream_handler():
    handler = AsyncMock(spec=StreamHandler)
    handler.read_messages.side_effect = _hang_forever
    handler.reclaim_pending.side_effect = _hang_forever
    return handler


@pytest.fixture(autouse=True)
def cleaned_id(monkeypatch):
    """The first generated cleaned id is CLEANED_ID; any later one differs."""
    monkeypatch.setattr(
        cleaning_service,
        "uuid4",
        mock.Mock(
            side_effect=[CLEANED_ID, UUID("11111111-1111-1111-1111-111111111111")]
        ),
    )


def _make_service(
    db, stream_handler, worker_concurrency=1, stream_claim_timeout_ms=60000
) -> cleaning_service.CleaningService:
    config = CleanConfig(
        worker_concurrency=worker_concurrency,
        body_min_length=20,
        stream_claim_timeout_ms=stream_claim_timeout_ms,
    )
    return cleaning_service.CleaningService(db, stream_handler, config)


def _make_row(
    title="騰訊公布業績", body="騰" * 20, extra_metadata: str | None = None
) -> dict:
    return {
        "raw_id": RAW_ID,
        "source_name": "HKEX",
        "source_url": "https://www.hkexnews.hk/1.pdf",
        "title": title,
        "body": body,
        "published_at": datetime(2027, 1, 1, 0, 30, tzinfo=UTC),
        "created_at": datetime(2027, 1, 1, 0, 45, tzinfo=UTC),
        "raw_hash": "a" * 64,
        "extra_metadata": extra_metadata,
        "is_deleted": False,
        "deleted_reason": None,
    }


def _make_message(message_id: str, raw_id: str = str(RAW_ID)) -> StreamMessage:
    return StreamMessage(message_id=message_id, raw_id=raw_id)


async def _hang_forever(*_args: object) -> None:
    await asyncio.Event().wait()


def _deliver_once(
    messages: list[StreamMessage],
) -> Callable[..., Awaitable[list[StreamMessage]]]:
    """A read_messages/reclaim_pending side effect: the messages, then nothing ever."""
    delivered = False

    async def _read(*_args: object) -> list[StreamMessage]:
        nonlocal delivered
        if delivered:
            await asyncio.Event().wait()
        delivered = True
        return messages

    return _read


def _patch_sleep():
    """Patch asyncio.sleep so backoffs and reclaim intervals don't wait; the mock
    records every duration asked for."""
    real_sleep = asyncio.sleep

    async def _no_wait(_seconds: float) -> None:
        await real_sleep(0)

    return mock.patch("asyncio.sleep", AsyncMock(side_effect=_no_wait))


async def _wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(1):
        while not condition():
            await asyncio.sleep(0.001)


async def _stop(task: asyncio.Task) -> None:
    """Cancel the service and check that it stopped, with nothing left running."""
    task.cancel()
    await asyncio.wait({task}, timeout=1)
    assert task.cancelled()
    await asyncio.sleep(0)
    assert asyncio.all_tasks() == {asyncio.current_task()}


def _assert_inserted(
    db: AsyncMock, title_cleaned: str, body_cleaned: str, before: datetime
) -> None:
    """db.execute was awaited once, inserting CLEANED_ID with the given text, created
    between `before` and now."""
    db.execute.assert_awaited_once()
    *args, created_at = db.execute.await_args.args
    assert args == [INSERT_CLEANED_SQL, CLEANED_ID, RAW_ID, title_cleaned, body_cleaned]
    assert before <= created_at <= datetime.now(UTC)


async def cleaning_service_process_record_success(db, stream_handler):
    """Title and body are normalised, and a body normalised down to exactly the
    minimum length is kept."""
    title = "  騰訊公布業績\n"
    body = "騰" * 18 + "  \n 騰"
    db.fetch_one.side_effect = [
        _make_row(title=title, body=body, extra_metadata='{"stock_code": ["00700"]}'),
        None,
    ]
    service = _make_service(db, stream_handler)
    before = datetime.now(UTC)

    await service.process_record(RAW_ID)

    assert db.fetch_one.await_args_list == [
        mock.call(FETCH_RAW_NEWS_SQL, RAW_ID),
        mock.call(ALREADY_CLEANED_SQL, RAW_ID),
    ]
    _assert_inserted(db, "騰訊公布業績", "騰" * 18 + " 騰", before)
    stream_handler.publish_cleaned.assert_awaited_once_with(CLEANED_ID)


async def cleaning_service_process_record_malformed_extra_metadata(db, stream_handler):
    """A record whose extra_metadata isn't valid JSON is still cleaned."""
    db.fetch_one.side_effect = [_make_row(extra_metadata="{not json"), None]
    service = _make_service(db, stream_handler)
    before = datetime.now(UTC)

    await service.process_record(RAW_ID)

    assert db.fetch_one.await_args_list == [
        mock.call(FETCH_RAW_NEWS_SQL, RAW_ID),
        mock.call(ALREADY_CLEANED_SQL, RAW_ID),
    ]
    _assert_inserted(db, "騰訊公布業績", "騰" * 20, before)
    stream_handler.publish_cleaned.assert_awaited_once_with(CLEANED_ID)


async def cleaning_service_process_record_not_found(db, stream_handler):
    db.fetch_one.return_value = None
    service = _make_service(db, stream_handler)

    await service.process_record(RAW_ID)

    db.fetch_one.assert_awaited_once_with(FETCH_RAW_NEWS_SQL, RAW_ID)
    db.execute.assert_not_awaited()
    stream_handler.publish_cleaned.assert_not_awaited()


@pytest.mark.parametrize(
    "title, body",
    [
        pytest.param("", "騰" * 20, id="title_empty"),
        pytest.param("騰訊公布業績", "", id="body_empty"),
    ],
)
async def cleaning_service_process_record_empty_field(db, stream_handler, title, body):
    db.fetch_one.return_value = _make_row(title=title, body=body)
    service = _make_service(db, stream_handler)

    await service.process_record(RAW_ID)

    db.fetch_one.assert_awaited_once_with(FETCH_RAW_NEWS_SQL, RAW_ID)
    db.execute.assert_awaited_once_with(MARK_DELETED_SQL, "EMPTY_FIELD", RAW_ID)
    stream_handler.publish_cleaned.assert_not_awaited()


async def cleaning_service_process_record_body_too_short(db, stream_handler):
    """The length checked is the normalised body's, not the raw body's."""
    db.fetch_one.return_value = _make_row(body="騰" * 17 + "  \n 騰")
    service = _make_service(db, stream_handler)

    await service.process_record(RAW_ID)

    db.fetch_one.assert_awaited_once_with(FETCH_RAW_NEWS_SQL, RAW_ID)
    db.execute.assert_awaited_once_with(MARK_DELETED_SQL, "BODY_TOO_SHORT", RAW_ID)
    stream_handler.publish_cleaned.assert_not_awaited()


async def cleaning_service_process_record_already_cleaned(db, stream_handler):
    db.fetch_one.side_effect = [_make_row(), {"?column?": 1}]
    service = _make_service(db, stream_handler)

    await service.process_record(RAW_ID)

    assert db.fetch_one.await_args_list == [
        mock.call(FETCH_RAW_NEWS_SQL, RAW_ID),
        mock.call(ALREADY_CLEANED_SQL, RAW_ID),
    ]
    db.execute.assert_not_awaited()
    stream_handler.publish_cleaned.assert_not_awaited()


async def cleaning_service_process_record_insert_failed(db, stream_handler):
    db.fetch_one.side_effect = [_make_row(), None]
    db.execute.side_effect = ServiceUnavailableException()
    service = _make_service(db, stream_handler)
    before = datetime.now(UTC)

    with pytest.raises(ServiceUnavailableException):
        await service.process_record(RAW_ID)

    assert db.fetch_one.await_args_list == [
        mock.call(FETCH_RAW_NEWS_SQL, RAW_ID),
        mock.call(ALREADY_CLEANED_SQL, RAW_ID),
    ]
    _assert_inserted(db, "騰訊公布業績", "騰" * 20, before)
    stream_handler.publish_cleaned.assert_not_awaited()


async def cleaning_service_start_success(db, stream_handler):
    """Workers process read messages concurrently, up to the configured count, and
    ack each one once it is processed; nothing is reclaimed before the claim
    timeout."""
    release = asyncio.Event()

    async def _fetch_one(*_args: object) -> None:
        await release.wait()

    db.fetch_one.side_effect = _fetch_one  # raw_news not found: acked, not cleaned
    stream_handler.read_messages.side_effect = _deliver_once(
        [_make_message("1-0"), _make_message("2-0"), _make_message("3-0")]
    )
    service = _make_service(db, stream_handler, worker_concurrency=2)

    task = asyncio.create_task(service.start())
    await _wait_until(lambda: db.fetch_one.await_count == 2)
    for _ in range(10):
        await asyncio.sleep(0)
    assert db.fetch_one.await_count == 2
    stream_handler.ack.assert_not_awaited()
    release.set()
    await _wait_until(lambda: stream_handler.ack.await_count == 3)
    await _stop(task)

    assert stream_handler.ack.await_count == 3
    stream_handler.ack.assert_has_awaits(
        [mock.call("1-0"), mock.call("2-0"), mock.call("3-0")], any_order=True
    )
    assert db.fetch_one.await_args_list == [mock.call(FETCH_RAW_NEWS_SQL, RAW_ID)] * 3
    stream_handler.read_messages.assert_awaited_with()
    stream_handler.reclaim_pending.assert_not_awaited()  # claim timeout not reached


async def cleaning_service_start_reclaimed(db, stream_handler):
    """Every claim timeout, messages pending longer than it are reclaimed and
    processed."""
    db.fetch_one.return_value = None
    stream_handler.reclaim_pending.side_effect = _deliver_once(
        [_make_message("1-0"), _make_message("2-0")]
    )
    service = _make_service(db, stream_handler, stream_claim_timeout_ms=10)

    with _patch_sleep() as sleep:
        task = asyncio.create_task(service.start())
        await _wait_until(lambda: stream_handler.ack.await_count == 2)
        await _stop(task)

    assert sleep.await_args_list.count(mock.call(0.01)) == 2
    stream_handler.reclaim_pending.assert_awaited_with(10)
    assert stream_handler.ack.await_args_list == [mock.call("1-0"), mock.call("2-0")]
    assert db.fetch_one.await_args_list == [mock.call(FETCH_RAW_NEWS_SQL, RAW_ID)] * 2


async def cleaning_service_start_read_failed(db, stream_handler):
    """A failed read is retried after a 5 s backoff."""
    db.fetch_one.return_value = None
    deliver = _deliver_once([_make_message("1-0")])

    async def _read() -> list[StreamMessage]:
        if stream_handler.read_messages.await_count == 1:
            raise ServiceUnavailableException()
        return await deliver()

    stream_handler.read_messages.side_effect = _read
    service = _make_service(db, stream_handler)

    with _patch_sleep() as sleep:
        task = asyncio.create_task(service.start())
        await _wait_until(lambda: stream_handler.ack.await_count == 1)
        await _stop(task)

    assert sleep.await_args_list.count(mock.call(5)) == 1
    stream_handler.ack.assert_awaited_once_with("1-0")
    db.fetch_one.assert_awaited_once_with(FETCH_RAW_NEWS_SQL, RAW_ID)


async def cleaning_service_start_reclaim_failed(db, stream_handler):
    """A failed reclaim is retried on the next cycle."""
    db.fetch_one.return_value = None
    deliver = _deliver_once([_make_message("1-0")])

    async def _reclaim(*args: object) -> list[StreamMessage]:
        if stream_handler.reclaim_pending.await_count == 1:
            raise ServiceUnavailableException()
        return await deliver(*args)

    stream_handler.reclaim_pending.side_effect = _reclaim
    service = _make_service(db, stream_handler, stream_claim_timeout_ms=10)

    task = asyncio.create_task(service.start())
    await _wait_until(lambda: stream_handler.ack.await_count == 1)
    await _stop(task)

    reclaims = stream_handler.reclaim_pending.await_args_list
    assert len(reclaims) >= 2
    assert reclaims == [mock.call(10)] * len(reclaims)
    stream_handler.ack.assert_awaited_once_with("1-0")
    db.fetch_one.assert_awaited_once_with(FETCH_RAW_NEWS_SQL, RAW_ID)


@pytest.mark.parametrize(
    "raw_id, fetch_one_side_effect, expected_fetches",
    [
        pytest.param(
            str(RAW_ID),
            [ServiceUnavailableException(), None],
            2,
            id="db_unavailable",
        ),
        pytest.param("not-a-uuid", [None], 1, id="invalid_raw_id"),
    ],
)
async def cleaning_service_start_clean_failed(
    db, stream_handler, raw_id, fetch_one_side_effect, expected_fetches
):
    """A message that fails to be processed stays unacked, and its worker goes on to
    the next message."""
    db.fetch_one.side_effect = fetch_one_side_effect
    stream_handler.read_messages.side_effect = _deliver_once(
        [_make_message("1-0", raw_id=raw_id), _make_message("2-0")]
    )
    service = _make_service(db, stream_handler)

    task = asyncio.create_task(service.start())
    await _wait_until(lambda: stream_handler.ack.await_count == 1)
    await _stop(task)

    stream_handler.ack.assert_awaited_once_with("2-0")
    assert (
        db.fetch_one.await_args_list
        == [mock.call(FETCH_RAW_NEWS_SQL, RAW_ID)] * expected_fetches
    )


async def cleaning_service_start_cancelled(db, stream_handler):
    """A message being processed when the service stops stays unacked."""
    db.fetch_one.side_effect = _hang_forever
    stream_handler.read_messages.side_effect = _deliver_once([_make_message("1-0")])
    service = _make_service(db, stream_handler)

    task = asyncio.create_task(service.start())
    await _wait_until(lambda: db.fetch_one.await_count == 1)
    await _stop(task)

    stream_handler.ack.assert_not_awaited()
    db.fetch_one.assert_awaited_once_with(FETCH_RAW_NEWS_SQL, RAW_ID)
