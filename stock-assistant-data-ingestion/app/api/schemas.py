from datetime import datetime
from enum import Enum
from typing import List, Optional, Union
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from app.crawl.crawlers.base_crawler import CrawlWindow
from app.crawl.source_name import CrawlSourceName


# -- Enums --------------------------------------------------------------------

class CrawlStatus(str, Enum):
    ACCEPTED = "accepted"


class HealthStatus(str, Enum):
    HEALTHY = "healthy"
    # Not produced by app/api/routes/health.py yet — _ping_db/_ping_redis are
    # binary connectivity probes with no "reachable but impaired" signal to
    # derive this from. Planned future enhancement (consumer-group lag on
    # stream:raw_news_inserted is the leading candidate), see docs/spikes.md §4.
    # Kept here so this stays a 1:1 match with the documented API contract
    # (docs/api.md §2.2) rather than silently dropping a value the spec defines.
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class ComponentStatus(str, Enum):
    OK = "ok"
    ERROR = "error"


# -- POST /v1/crawl -----------------------------------------------------------

class CrawlRequest(BaseModel):
    execution_id: str
    source_name: CrawlSourceName
    # ISO 8601 datetimes with a timezone; required for HKEX, ignored by the other sources
    window_start: Optional[AwareDatetime] = Field(default=None, alias="from")
    window_end: Optional[AwareDatetime] = Field(default=None, alias="to")

    @model_validator(mode="after")
    def _check_window(self) -> "CrawlRequest":
        if self.source_name is CrawlSourceName.HKEX and (
            self.window_start is None or self.window_end is None
        ):
            raise ValueError("an HKEX crawl needs both from and to")
        if (
            self.window_start is not None
            and self.window_end is not None
            and self.window_start >= self.window_end
        ):
            raise ValueError("from must be before to")
        return self

    def get_window(self) -> Optional[CrawlWindow]:
        """The requested time window, or None if the request has none."""
        if self.window_start is None or self.window_end is None:
            return None
        return CrawlWindow(start=self.window_start, end=self.window_end)


class CrawlResponse(BaseModel):
    execution_id: str
    status: CrawlStatus = CrawlStatus.ACCEPTED


# -- GET /v1/health ------------------------------------------------------------

class HealthResponse(BaseModel):
    status: HealthStatus
    database: ComponentStatus
    redis: ComponentStatus


# -- GET /v1/cleaned_news/{cleaned_id} and POST /v1/cleaned_news/batch ---------

class CleanedNewsRecord(BaseModel):
    cleaned_id: UUID
    raw_id: UUID
    title_cleaned: str
    body_cleaned: str
    published_at: Optional[datetime]    # From raw_news; null if unavailable
    source_name: str                    # From raw_news
    source_url: str                     # From raw_news
    created_at: datetime                # cleaned_news.created_at


class CleanedNewsBatchRequest(BaseModel):
    cleaned_ids: List[UUID] = Field(..., min_length=1, max_length=50)


class CleanedNewsBatchResponse(BaseModel):
    results: List[CleanedNewsRecord]


# -- Error Response (used by all routes) ---------------------------------------

class ErrorResponse(BaseModel):
    error_code: str
    message: str
    detail: Union[str, dict] = {}
