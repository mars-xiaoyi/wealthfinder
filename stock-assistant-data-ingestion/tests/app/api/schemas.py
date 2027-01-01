from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.api.schemas import CrawlRequest
from app.crawl.crawlers.base_crawler import CrawlWindow
from app.crawl.source_name import CrawlSourceName


def crawl_request_hkex_with_window():
    """The window arrives under the wire names "from" and "to"."""
    request = CrawlRequest.model_validate(
        {
            "execution_id": "exec-001",
            "source_name": "HKEX",
            "from": "2026-04-14T22:00:00+08:00",
            "to": "2026-04-15T09:00:00+08:00",
        }
    )

    assert request.execution_id == "exec-001"
    assert request.source_name is CrawlSourceName.HKEX
    assert request.window_start == datetime(2026, 4, 14, 14, 0, tzinfo=UTC)
    assert request.window_end == datetime(2026, 4, 15, 1, 0, tzinfo=UTC)


def crawl_request_non_hkex_without_window():
    request = CrawlRequest.model_validate(
        {"execution_id": "exec-002", "source_name": "MINGPAO"}
    )

    assert request.execution_id == "exec-002"
    assert request.source_name is CrawlSourceName.MINGPAO
    assert request.window_start is None
    assert request.window_end is None


@pytest.mark.parametrize(
    "window",
    [
        pytest.param({}, id="no_window"),
        pytest.param({"from": "2026-04-14T22:00:00+08:00"}, id="no_to"),
        pytest.param({"to": "2026-04-15T09:00:00+08:00"}, id="no_from"),
    ],
)
def crawl_request_hkex_window_missing(window):
    with pytest.raises(ValidationError):
        CrawlRequest.model_validate(
            {"execution_id": "exec-003", "source_name": "HKEX", **window}
        )


@pytest.mark.parametrize(
    "window_end",
    [
        pytest.param("2026-04-14T22:00:00+08:00", id="equal"),
        pytest.param("2026-04-14T21:00:00+08:00", id="earlier"),
    ],
)
def crawl_request_window_not_ordered(window_end):
    """A window whose end is not after its start is rejected, for any source."""
    with pytest.raises(ValidationError):
        CrawlRequest.model_validate(
            {
                "execution_id": "exec-004",
                "source_name": "AASTOCKS",
                "from": "2026-04-14T22:00:00+08:00",
                "to": window_end,
            }
        )


def crawl_request_get_window_success():
    request = CrawlRequest.model_validate(
        {
            "execution_id": "exec-005",
            "source_name": "HKEX",
            "from": "2026-04-14T22:00:00+08:00",
            "to": "2026-04-15T09:00:00+08:00",
        }
    )

    assert request.get_window() == CrawlWindow(
        start=datetime(2026, 4, 14, 14, 0, tzinfo=UTC),
        end=datetime(2026, 4, 15, 1, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    "window",
    [
        pytest.param({}, id="no_window"),
        pytest.param({"from": "2026-04-14T22:00:00+08:00"}, id="no_to"),
        pytest.param({"to": "2026-04-15T09:00:00+08:00"}, id="no_from"),
    ],
)
def crawl_request_get_window_incomplete(window):
    request = CrawlRequest.model_validate(
        {"execution_id": "exec-006", "source_name": "YAHOO_HK", **window}
    )

    assert request.get_window() is None
