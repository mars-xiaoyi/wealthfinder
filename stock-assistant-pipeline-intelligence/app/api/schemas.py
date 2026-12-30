from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel

from app.models.entity_event import EventTypeEnum


class HealthStatus(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class ComponentStatus(StrEnum):
    OK = "ok"
    ERROR = "error"


class HKStockListStatus(StrEnum):
    OK = "ok"
    NOT_READY = "not_ready"


# ── GET /v1/health ────────────────────────────────────────────────────────────


class LayerStatus(BaseModel):
    entity_analysis: ComponentStatus
    aggregation: ComponentStatus
    scoring: ComponentStatus
    cache: ComponentStatus


class HealthResponse(BaseModel):
    status: HealthStatus
    database: ComponentStatus
    redis_stream: ComponentStatus
    redis_state: ComponentStatus
    hk_stock_list: HKStockListStatus
    layers: LayerStatus


# ── GET /v1/morning-brief ─────────────────────────────────────────────────────


class SourceListEntry(BaseModel):
    source_name: str
    url: str
    published_at: datetime


class EventDetail(BaseModel):
    event_type_secondary: list[EventTypeEnum]  # empty list if none
    source_count: int
    source_list: list[SourceListEntry]
    summary_short: str
    summary_full: str
    key_numbers: list[str]  # empty list if none


class RuleScoreDetail(BaseModel):
    event_type_score: float
    source_authority_score: float
    sentiment_strength_score: float
    source_heat_score: float


class LLMScoreDetail(BaseModel):
    adjustment_reason: str
    score_version: str
    scored_at: datetime


class ScoreDetail(BaseModel):
    stock_impact_score: float
    llm_fallback: bool
    rule_score_detail: RuleScoreDetail
    llm_score_detail: LLMScoreDetail


class ScoredEventRecord(BaseModel):
    event_id: UUID
    exchange: str
    stock_code: str
    event_type_primary: EventTypeEnum
    abs_final_score: float  # with recency as of the cache version's build
    base_rule_score: float  # signed, with recency as of the cache version's build
    first_seen_at: datetime
    last_seen_at: datetime
    event: EventDetail
    score: ScoreDetail


class MorningBriefResponse(BaseModel):
    cache_version: int
    last_updated: datetime
    events: list[ScoredEventRecord]


# ── POST /v1/admin/morning-brief-refresh ──────────────────────────────────────


class MorningBriefRefreshResponse(BaseModel):
    status: str = "success"
    cache_version: int


# ── POST /v1/admin/hk-stock-list-sync ─────────────────────────────────────────


class HKStockListSyncResponse(BaseModel):
    status: str = "success"
    entries_loaded: int


# ── Error Response (used by all routes) ───────────────────────────────────────


class ErrorResponse(BaseModel):
    error_code: str
    message: str
    detail: str | dict[str, object] = {}
