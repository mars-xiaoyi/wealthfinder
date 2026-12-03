import json

import pytest
from fastapi import Request
from fastapi.exceptions import RequestValidationError

from app.api import error_handlers
from app.common import error_codes
from app.common.error_categories import ErrorCategory
from app.common.errors import MorningBriefCacheUnavailableError, ParseError, ServiceUnavailableError
from app.db.errors import DatabaseError


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/v1/any", "headers": []})


@pytest.mark.parametrize(
    ("exc", "status_code", "error_code"),
    [
        pytest.param(
            ServiceUnavailableError.upstream_unavailable(
                "HKEXnews unreachable", category=ErrorCategory.STOCK_LIST
            ),
            503,
            error_codes.UPSTREAM_UNAVAILABLE,
            id="upstream_unavailable",
        ),
        pytest.param(
            ServiceUnavailableError("http client not initialized", category=ErrorCategory.COMMON),
            503,
            error_codes.SERVICE_UNAVAILABLE,
            id="service_unavailable",
        ),
        pytest.param(
            MorningBriefCacheUnavailableError(
                "no cache version has been built", category=ErrorCategory.API
            ),
            503,
            "SAPI-5001",
            id="morning_brief_cache_unavailable",
        ),
        pytest.param(
            ParseError("HK Stock List response shape mismatch", category=ErrorCategory.STOCK_LIST),
            500,
            error_codes.PARSE_ERROR,
            id="parse_error",
        ),
        pytest.param(
            DatabaseError("syntax error", category=ErrorCategory.DB),
            500,
            error_codes.DATABASE_ERROR,
            id="not_in_http_status",
        ),
    ],
)
async def sapi_error_handler_maps_error(exc, status_code, error_code):
    """Each error becomes an ErrorResponse with its HTTP_STATUS status (500 if it has none),
    its own error_code, and an empty detail: dev_message never leaves SAPI."""
    response = await error_handlers.sapi_error_handler(_request(), exc)

    assert response.status_code == status_code
    body = json.loads(bytes(response.body))
    assert body["error_code"] == error_code
    assert body["detail"] == {}


async def request_validation_error_handler_validation_failed():
    """Each invalid field is listed by its name, without where its value came from."""
    exc = RequestValidationError(
        [
            {"type": "missing", "loc": ("query", "stocks"), "msg": "Field required"},
            {
                "type": "less_than_equal",
                "loc": ("query", "k"),
                "msg": "Input should be less than or equal to 50",
            },
        ]
    )

    response = await error_handlers.request_validation_error_handler(_request(), exc)

    assert response.status_code == 400
    body = json.loads(bytes(response.body))
    assert body["error_code"] == "COMMON-4001"
    assert body["detail"] == {
        "errors": [
            {"field": "stocks", "issue": "Field required"},
            {"field": "k", "issue": "Input should be less than or equal to 50"},
        ]
    }


async def request_validation_error_handler_malformed_request():
    exc = RequestValidationError(
        [{"type": "json_invalid", "loc": ("body", 1), "msg": "JSON decode error"}]
    )

    response = await error_handlers.request_validation_error_handler(_request(), exc)

    assert response.status_code == 400
    body = json.loads(bytes(response.body))
    assert body["error_code"] == "COMMON-4000"
    assert body["detail"] == {}


async def unhandled_error_handler_internal_error():
    response = await error_handlers.unhandled_error_handler(_request(), RuntimeError("boom"))

    assert response.status_code == 500
    body = json.loads(bytes(response.body))
    assert body["error_code"] == error_codes.INTERNAL_ERROR
    assert body["detail"] == {}
