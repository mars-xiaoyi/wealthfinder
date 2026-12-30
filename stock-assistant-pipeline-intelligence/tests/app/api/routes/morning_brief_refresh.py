from unittest.mock import AsyncMock

import httpx
import pytest

from app.api import main as api_main
from app.api.routes import morning_brief_refresh
from app.api.schemas import ErrorResponse, MorningBriefRefreshResponse
from app.common.error_categories import ErrorCategory
from app.common.errors import ServiceUnavailableError
from app.score_cache.score_cache_service import ScoreCacheService


@pytest.fixture
def service(monkeypatch):
    service = AsyncMock(spec=ScoreCacheService)
    monkeypatch.setattr(morning_brief_refresh, "get_score_cache_service", lambda: service)
    return service


async def post_morning_brief_refresh_success(service):
    """A refresh is a build with no new scores, and returns the version it wrote."""
    service.build_new_version.return_value = 11

    body = await morning_brief_refresh.post_morning_brief_refresh()

    assert body == MorningBriefRefreshResponse(status="success", cache_version=11)
    service.build_new_version.assert_awaited_once_with([])


async def post_morning_brief_refresh_error(service):
    """A failed build reaches the caller as an ErrorResponse with its HTTP status. Sent through
    the app, since the mapping happens in its registered error handler (whose full mapping is
    tested in tests/app/api/error_handlers.py)."""
    service.build_new_version.side_effect = ServiceUnavailableError(
        "Redis state connection error", category=ErrorCategory.REDIS
    )
    transport = httpx.ASGITransport(app=api_main.create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://sapi") as client:
        response = await client.post("/v1/admin/morning-brief-refresh")

    assert response.status_code == 503
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-5001"
    assert body.detail == {}
