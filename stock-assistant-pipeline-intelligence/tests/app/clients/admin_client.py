from collections.abc import Callable

import httpx
import pytest

from app.clients import admin_client as admin_client_module
from app.clients.admin_client import AdminClient, SourceConfig
from app.common import error_codes
from app.common.error_categories import ErrorCategory
from app.common.errors import ParseError, ServiceUnavailableError

BASE_URL = "http://admin:8080"
BODY = {
    "sources": [
        {
            "source_id": "550e8400-e29b-41d4-a716-446655440000",
            "source_name": "HKEX",
            "authority_weight": 9.0,
            "is_active": True,
            "updated_at": "2025-01-15T00:00:00Z",
        },
        {
            "source_id": "550e8400-e29b-41d4-a716-446655440001",
            "source_name": "MINGPAO",
            "authority_weight": 6.5,
            "is_active": True,
            "updated_at": "2025-01-15T00:00:00Z",
        },
    ]
}


@pytest.fixture(autouse=True)
def reset_singleton(monkeypatch):
    monkeypatch.setattr(admin_client_module, "_admin_client", None)


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> AdminClient:
    return AdminClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)), BASE_URL)


async def fetch_sources_success():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=BODY)

    sources = await _client(handler).fetch_sources()

    assert sources == [
        SourceConfig(source_name="HKEX", authority_weight=9.0),
        SourceConfig(source_name="MINGPAO", authority_weight=6.5),
    ]
    assert [(r.method, str(r.url)) for r in requests] == [("GET", f"{BASE_URL}/v1/sources")]


async def fetch_sources_empty():
    sources = await _client(lambda _r: httpx.Response(200, json={"sources": []})).fetch_sources()

    assert sources == []


async def fetch_sources_error_status():
    body = {"error_code": "COMMON-5001", "message": "Service unavailable", "detail": {}}

    with pytest.raises(ServiceUnavailableError) as exc_info:
        await _client(lambda _r: httpx.Response(503, json=body)).fetch_sources()

    assert exc_info.value.error_code == error_codes.UPSTREAM_UNAVAILABLE
    assert exc_info.value.category is ErrorCategory.ADMIN_CLIENT
    assert isinstance(exc_info.value.__cause__, httpx.HTTPStatusError)


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(200, text="<html>"), id="not_json"),
        pytest.param(httpx.Response(200, json=[]), id="no_sources_field"),
        pytest.param(
            httpx.Response(
                200, json={"sources": [{**BODY["sources"][0], "authority_weight": None}]}
            ),
            id="null_weight",
        ),
    ],
)
async def fetch_sources_unparseable(response):
    with pytest.raises(ParseError) as exc_info:
        await _client(lambda _r: response).fetch_sources()

    assert exc_info.value.error_code == error_codes.PARSE_ERROR
    assert exc_info.value.category is ErrorCategory.ADMIN_CLIENT


def get_admin_client_not_initialized():
    with pytest.raises(ServiceUnavailableError):
        admin_client_module.get_admin_client()


def create_admin_client_success():
    http_client = httpx.AsyncClient()

    client = admin_client_module.create_admin_client(http_client, BASE_URL)

    assert admin_client_module.get_admin_client() is client
