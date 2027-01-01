from datetime import UTC, datetime
from unittest import mock
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, Response

from app.api import main
from app.api.routes import cleaned_news
from app.api.schemas import (
    CleanedNewsBatchRequest,
    CleanedNewsRecord,
    ErrorResponse,
)
from app.db.connection import DatabaseClient

CLEANED_ID = UUID("00000000-0000-0000-0000-000000000001")
OTHER_CLEANED_ID = UUID("00000000-0000-0000-0000-000000000002")
RAW_ID = UUID("00000000-0000-0000-0000-0000000000a1")


@pytest.fixture
def db():
    return AsyncMock(spec=DatabaseClient)


def _make_row(cleaned_id: UUID) -> dict:
    """A cleaned_news row joined with its raw_news row."""
    return {
        "cleaned_id": cleaned_id,
        "raw_id": RAW_ID,
        "title_cleaned": "騰訊控股業績公告",
        "body_cleaned": "騰訊控股公布全年業績",
        "created_at": datetime(2026, 4, 15, tzinfo=UTC),
        "published_at": datetime(2026, 4, 14, tzinfo=UTC),
        "source_name": "AASTOCKS",
        "source_url": "https://example.com/article",
    }


def _make_record(cleaned_id: UUID) -> CleanedNewsRecord:
    return CleanedNewsRecord(
        cleaned_id=cleaned_id,
        raw_id=RAW_ID,
        title_cleaned="騰訊控股業績公告",
        body_cleaned="騰訊控股公布全年業績",
        created_at=datetime(2026, 4, 15, tzinfo=UTC),
        published_at=datetime(2026, 4, 14, tzinfo=UTC),
        source_name="AASTOCKS",
        source_url="https://example.com/article",
    )


async def _send(db: DatabaseClient, method: str, path: str, **kwargs) -> Response:
    app = main.create_app()
    app.state.db = db
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.request(method, path, **kwargs)


async def get_cleaned_news_success(db):
    db.fetch_one.return_value = _make_row(CLEANED_ID)

    record = await cleaned_news.get_cleaned_news(CLEANED_ID, db)

    assert record == _make_record(CLEANED_ID)
    db.fetch_one.assert_awaited_once_with(mock.ANY, CLEANED_ID)


async def get_cleaned_news_not_found(db):
    """An unknown id reaches the caller as an ErrorResponse with its HTTP status. Sent
    through the app, since the mapping happens in its registered error handler."""
    db.fetch_one.return_value = None

    response = await _send(db, "GET", f"/v1/cleaned_news/{CLEANED_ID}")

    assert response.status_code == 404
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-4004"


async def post_cleaned_news_batch_success(db):
    db.fetch_all.return_value = [_make_row(CLEANED_ID), _make_row(OTHER_CLEANED_ID)]
    request = CleanedNewsBatchRequest(cleaned_ids=[CLEANED_ID, OTHER_CLEANED_ID])

    response = await cleaned_news.post_cleaned_news_batch(request, db)

    assert response.results == [
        _make_record(CLEANED_ID),
        _make_record(OTHER_CLEANED_ID),
    ]
    db.fetch_all.assert_awaited_once_with(mock.ANY, [CLEANED_ID, OTHER_CLEANED_ID])


async def post_cleaned_news_batch_invalid_request(db):
    """An invalid request reaches the caller as an ErrorResponse with its HTTP status. Sent
    through the app, since the mapping happens in its registered error handler."""
    response = await _send(
        db, "POST", "/v1/cleaned_news/batch", json={"cleaned_ids": []}
    )

    assert response.status_code == 400
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-4001"
    assert isinstance(body.detail, dict)
    assert [error["field"] for error in body.detail["errors"]] == ["cleaned_ids"]
    db.fetch_all.assert_not_called()
