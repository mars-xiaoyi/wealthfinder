import pytest
import redis.exceptions
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from app.api import main
from app.api.schemas import ErrorResponse
from app.common.exceptions import NotFoundException, ServiceUnavailableException
from app.crawl.exceptions import CrawlBlockedException


async def _send(app: FastAPI, method: str, path: str, **kwargs) -> Response:
    # raise_app_exceptions=False returns the 500 response the catch-all handler builds,
    # instead of re-raising the exception Starlette passes on after building it.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


def create_app_success():
    app = main.create_app()

    paths = {route.path for route in app.routes if route.path.startswith("/v1/")}
    assert paths == {
        "/v1/crawl",
        "/v1/health",
        "/v1/cleaned_news/{cleaned_id}",
        "/v1/cleaned_news/batch",
    }


@pytest.mark.parametrize(
    ("error", "status_code", "error_code"),
    [
        pytest.param(
            NotFoundException("cleaned_id not found"),
            404,
            "COMMON-4004",
            id="not_found",
        ),
        pytest.param(
            ServiceUnavailableException(), 503, "COMMON-5001", id="service_unavailable"
        ),
        pytest.param(
            redis.exceptions.ConnectionError(),
            503,
            "COMMON-5001",
            id="redis_unreachable",
        ),
        pytest.param(
            CrawlBlockedException(), 500, "SADI-6101", id="unmapped_sadi_error"
        ),
        pytest.param(RuntimeError(), 500, "COMMON-5000", id="unexpected"),
    ],
)
async def create_app_error_raised(error, status_code, error_code):
    """An error a route raises reaches the caller as an ErrorResponse with its HTTP status."""
    app = main.create_app()

    @app.get("/raises")
    async def _raise():
        raise error

    response = await _send(app, "GET", "/raises")

    assert response.status_code == status_code
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == error_code
    assert isinstance(body.detail, str)
    assert body.detail != ""


async def create_app_malformed_request():
    """A body that is not JSON is a malformed request, not a field validation failure."""
    response = await _send(
        main.create_app(),
        "POST",
        "/v1/crawl",
        content=b"not json",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-4000"
    assert isinstance(body.detail, str)
    assert body.detail != ""


async def create_app_invalid_request():
    """Every invalid field is listed in the error's detail."""
    app = main.create_app()
    app.state.crawl_service = None  # resolved alongside the body, never called

    response = await _send(app, "POST", "/v1/crawl", json={})

    assert response.status_code == 400
    body = ErrorResponse.model_validate(response.json())
    assert body.error_code == "COMMON-4001"
    assert isinstance(body.detail, dict)
    assert {error["field"] for error in body.detail["errors"]} == {
        "execution_id",
        "source_name",
    }
