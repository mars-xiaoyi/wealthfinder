from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from app.common.exceptions import ServiceUnavailableException
from app.config import DatabaseConfig
from app.db import connection
from app.db.exceptions import DatabaseError, UniqueConstraintError


def _make_config() -> DatabaseConfig:
    return DatabaseConfig(
        url="postgresql://user:pass@localhost/sadi",
        pool_size=10,
        max_retry=4,
        retry_base_wait_ms=50,
    )


def _make_client() -> tuple[connection.DatabaseClient, MagicMock, AsyncMock]:
    pool = MagicMock()
    conn = AsyncMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    pool.close = AsyncMock()
    return connection.DatabaseClient(pool, _make_config()), pool, conn


def _make_unique_violation() -> asyncpg.UniqueViolationError:
    error = asyncpg.UniqueViolationError("duplicate key")
    error.constraint_name = "uq_raw_news_raw_hash"
    return error


async def database_client_execute_success():
    client, _, conn = _make_client()

    await client.execute("UPDATE raw_news SET title = $1", "騰訊")

    conn.execute.assert_awaited_once_with("UPDATE raw_news SET title = $1", "騰訊")


async def database_client_execute_retried():
    """A write that fails in a way a fresh attempt can clear is retried with
    exponential backoff."""
    client, _, conn = _make_client()
    conn.execute.side_effect = [
        asyncpg.TooManyConnectionsError("too many"),
        asyncpg.ConnectionDoesNotExistError("lost"),
        asyncpg.ConnectionDoesNotExistError("lost"),
        None,
    ]

    with mock.patch("asyncio.sleep", AsyncMock()) as sleep:
        await client.execute("UPDATE raw_news SET title = $1", "騰訊")

    assert (
        conn.execute.await_args_list
        == [mock.call("UPDATE raw_news SET title = $1", "騰訊")] * 4
    )
    assert sleep.await_args_list == [mock.call(0.05), mock.call(0.1), mock.call(0.2)]


@pytest.mark.parametrize(
    "error, expected_cls, expected_attempts, expected_sleeps",
    [
        pytest.param(
            asyncpg.ConnectionDoesNotExistError("lost"),
            ServiceUnavailableException,
            4,
            [0.05, 0.1, 0.2],
            id="retries_exhausted",
        ),
        pytest.param(
            asyncpg.DataError("bad value"), DatabaseError, 1, [], id="data_error"
        ),
        pytest.param(
            asyncpg.NotNullViolationError("null title"),
            DatabaseError,
            1,
            [],
            id="not_null_violation",
        ),
        pytest.param(
            asyncpg.PostgresConnectionError("lost"),
            ServiceUnavailableException,
            1,
            [],
            id="connection_error",
        ),
        pytest.param(
            asyncpg.InterfaceError("pool closed"),
            ServiceUnavailableException,
            1,
            [],
            id="interface_error",
        ),
        pytest.param(
            asyncpg.InternalServerError("internal"),
            DatabaseError,
            1,
            [],
            id="other_postgres_error",
        ),
    ],
)
async def database_client_execute_failure(
    error, expected_cls, expected_attempts, expected_sleeps
):
    client, _, conn = _make_client()
    conn.execute.side_effect = error

    with (
        mock.patch("asyncio.sleep", AsyncMock()) as sleep,
        pytest.raises(expected_cls) as excinfo,
    ):
        await client.execute("UPDATE raw_news SET title = $1", "騰訊")

    assert type(excinfo.value) is expected_cls
    assert excinfo.value.__cause__ is error
    assert conn.execute.await_count == expected_attempts
    assert sleep.await_args_list == [mock.call(s) for s in expected_sleeps]


async def database_client_execute_unique_violation():
    client, _, conn = _make_client()
    error = _make_unique_violation()
    conn.execute.side_effect = error

    with pytest.raises(UniqueConstraintError) as excinfo:
        await client.execute("INSERT INTO raw_news VALUES ($1)", "騰訊")

    assert excinfo.value.constraint_name == "uq_raw_news_raw_hash"
    assert excinfo.value.__cause__ is error
    conn.execute.assert_awaited_once()


async def database_client_execute_returning_success():
    client, _, conn = _make_client()
    record = MagicMock(spec=asyncpg.Record)
    conn.fetchrow.return_value = record

    row = await client.execute_returning(
        "INSERT INTO raw_news VALUES ($1) RETURNING raw_id", "騰訊"
    )

    assert row is record
    conn.fetchrow.assert_awaited_once_with(
        "INSERT INTO raw_news VALUES ($1) RETURNING raw_id", "騰訊"
    )


async def database_client_execute_returning_retried():
    """A write that fails in a way a fresh attempt can clear is retried with
    exponential backoff."""
    client, _, conn = _make_client()
    record = MagicMock(spec=asyncpg.Record)
    error = asyncpg.ConnectionDoesNotExistError("lost")
    conn.fetchrow.side_effect = [error, error, error, record]

    with mock.patch("asyncio.sleep", AsyncMock()) as sleep:
        row = await client.execute_returning(
            "INSERT INTO raw_news VALUES ($1) RETURNING raw_id", "騰訊"
        )

    assert row is record
    assert (
        conn.fetchrow.await_args_list
        == [mock.call("INSERT INTO raw_news VALUES ($1) RETURNING raw_id", "騰訊")] * 4
    )
    assert sleep.await_args_list == [mock.call(0.05), mock.call(0.1), mock.call(0.2)]


@pytest.mark.parametrize(
    "error, expected_cls, expected_attempts, expected_sleeps",
    [
        pytest.param(
            asyncpg.ConnectionDoesNotExistError("lost"),
            ServiceUnavailableException,
            4,
            [0.05, 0.1, 0.2],
            id="retries_exhausted",
        ),
        pytest.param(
            _make_unique_violation(),
            UniqueConstraintError,
            1,
            [],
            id="unique_violation",
        ),
        pytest.param(
            asyncpg.DataError("bad value"), DatabaseError, 1, [], id="data_error"
        ),
    ],
)
async def database_client_execute_returning_failure(
    error, expected_cls, expected_attempts, expected_sleeps
):
    client, _, conn = _make_client()
    conn.fetchrow.side_effect = error

    with (
        mock.patch("asyncio.sleep", AsyncMock()) as sleep,
        pytest.raises(expected_cls) as excinfo,
    ):
        await client.execute_returning(
            "INSERT INTO raw_news VALUES ($1) RETURNING raw_id", "騰訊"
        )

    assert type(excinfo.value) is expected_cls
    assert excinfo.value.__cause__ is error
    assert conn.fetchrow.await_count == expected_attempts
    assert sleep.await_args_list == [mock.call(s) for s in expected_sleeps]


async def database_client_fetch_one_success():
    client, _, conn = _make_client()
    record = MagicMock(spec=asyncpg.Record)
    conn.fetchrow.return_value = record

    row = await client.fetch_one("SELECT * FROM raw_news WHERE raw_id = $1", 1)

    assert row is record
    conn.fetchrow.assert_awaited_once_with(
        "SELECT * FROM raw_news WHERE raw_id = $1", 1
    )


@pytest.mark.parametrize(
    "error, expected_cls",
    [
        pytest.param(
            asyncpg.PostgresConnectionError("lost"),
            ServiceUnavailableException,
            id="connection_error",
        ),
        pytest.param(
            asyncpg.InterfaceError("pool closed"),
            ServiceUnavailableException,
            id="interface_error",
        ),
        pytest.param(
            asyncpg.TooManyConnectionsError("too many"),
            ServiceUnavailableException,
            id="too_many_connections",
        ),
        pytest.param(
            asyncpg.InternalServerError("internal"),
            DatabaseError,
            id="postgres_error",
        ),
    ],
)
async def database_client_fetch_one_failure(error, expected_cls):
    """A failed read is raised on the first attempt, never retried."""
    client, _, conn = _make_client()
    conn.fetchrow.side_effect = error

    with pytest.raises(expected_cls) as excinfo:
        await client.fetch_one("SELECT * FROM raw_news WHERE raw_id = $1", 1)

    assert type(excinfo.value) is expected_cls
    assert excinfo.value.__cause__ is error
    conn.fetchrow.assert_awaited_once()


async def database_client_fetch_all_success():
    client, _, conn = _make_client()
    records = [MagicMock(spec=asyncpg.Record), MagicMock(spec=asyncpg.Record)]
    conn.fetch.return_value = records

    rows = await client.fetch_all(
        "SELECT * FROM raw_news WHERE source_name = $1", "HKEX"
    )

    assert rows == records
    conn.fetch.assert_awaited_once_with(
        "SELECT * FROM raw_news WHERE source_name = $1", "HKEX"
    )


@pytest.mark.parametrize(
    "error, expected_cls",
    [
        pytest.param(
            asyncpg.ConnectionDoesNotExistError("lost"),
            ServiceUnavailableException,
            id="connection_lost",
        ),
        pytest.param(
            asyncpg.InternalServerError("internal"),
            DatabaseError,
            id="postgres_error",
        ),
    ],
)
async def database_client_fetch_all_failure(error, expected_cls):
    """A failed read is raised on the first attempt, never retried."""
    client, _, conn = _make_client()
    conn.fetch.side_effect = error

    with pytest.raises(expected_cls) as excinfo:
        await client.fetch_all("SELECT * FROM raw_news")

    assert type(excinfo.value) is expected_cls
    assert excinfo.value.__cause__ is error
    conn.fetch.assert_awaited_once()


async def database_client_close_success():
    client, pool, _ = _make_client()

    await client.close()

    pool.close.assert_awaited_once_with()


async def create_db_client_success():
    """The pool is sized from the config, and the client it returns uses the same
    config: with max_retry=1 a lost connection is not retried."""
    config = DatabaseConfig(
        url="postgresql://user:pass@localhost/sadi",
        pool_size=5,
        max_retry=1,
        retry_base_wait_ms=100,
    )
    pool = MagicMock()
    conn = AsyncMock()
    conn.execute.side_effect = asyncpg.ConnectionDoesNotExistError("lost")
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    with mock.patch.object(
        asyncpg, "create_pool", AsyncMock(return_value=pool)
    ) as create_pool:
        client = await connection.create_db_client(config)

    create_pool.assert_awaited_once_with(
        dsn="postgresql://user:pass@localhost/sadi", min_size=2, max_size=5
    )
    with pytest.raises(ServiceUnavailableException):
        await client.execute("UPDATE raw_news SET title = $1", "騰訊")
    conn.execute.assert_awaited_once_with("UPDATE raw_news SET title = $1", "騰訊")
