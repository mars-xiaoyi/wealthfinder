# HK Stock AI Research Assistant
## API Specification — v0.2

| Field | Detail |
|---|---|
| Document Version | v0.2 |
| Parent System | HK Stock AI Research Assistant |
| Document Status | DRAFT — Work in progress |
| API Versioning | All endpoints prefixed with `/v1` |
| Authentication | None (MVP single-user mode) |

---

## Table of Contents

1. [Error Response Standard](#1-error-response-standard)
2. [SADI — Stock Assistant Data Ingestion](#2-sadi--stock-assistant-data-ingestion)
3. [SAPI — Stock Assistant Pipeline Intelligence](#3-sapi--stock-assistant-pipeline-intelligence)
4. [Admin — MWP Admin Service](#4-admin--mwp-admin-service)

---

## 1. Error Response Standard

### 1.1 Error Response Structure

All services return a unified error response body on non-2xx responses:

```json
{
    "error_code": "COMMON-4001",
    "message": "Human-readable description of the error",
    "detail": {}
}
```

| Field | Type | Description |
|---|---|---|
| `error_code` | String | Structured error code; format `{SERVICE}-{CODE}` |
| `message` | String | Human-readable error description |
| `detail` | String or Object | Optional additional context; a string for simple messages, an object for structured data (e.g. field validation failures); empty object `{}` if not applicable |

### 1.2 Error Code Format

```
{SERVICE_PREFIX}-{CODE}

SERVICE_PREFIX:
    SADI    Stock Assistant Data Ingestion
    SAPI    Stock Assistant Pipeline Intelligence
    ADMIN   MWP Admin Service
    COMMON  Errors applicable across all services

CODE:
    4xxx    Client errors (bad request, not found, validation)
    5xxx    Server errors (internal, dependency unavailable)
    6xxx    Content parsing errors
    7xxx    LLM call errors (internal only — never returned by an endpoint)
```

### 1.3 Common Error Codes

Applicable across all services. Use `COMMON` prefix.

| Error Code | HTTP Status | Description |
|---|---|---|
| `COMMON-4000` | 400 | Malformed request — unparseable JSON or missing Content-Type |
| `COMMON-4001` | 400 | Request validation failed — one or more fields failed validation; see `detail` |
| `COMMON-4004` | 404 | Resource not found |
| `COMMON-4005` | 405 | Method not allowed |
| `COMMON-5000` | 500 | Internal server error — unexpected condition |
| `COMMON-5001` | 503 | Service unavailable — tools or services this service controls (e.g. its DB or Redis) unreachable, or not initialized yet |
| `COMMON-5002` | 503 | Service unavailable — third-party tools or outside services unavailable |
| `COMMON-6000` | 500 | Structured or unstructured content cannot be parsed |
| `COMMON-7000` | — | LLM call failed (internal only) |
| `COMMON-7001` | — | LLM provider rate limit hit (internal only) |
| `COMMON-7002` | — | LLM provider error, network error or timeout (internal only) |
| `COMMON-7003` | — | LLM provider rejected the credentials (internal only) |
| `COMMON-7004` | — | LLM response did not match the output schema (internal only) |
| `COMMON-7005` | — | LLM provider rejected the request itself (internal only) |
| `COMMON-8000` | 500 | Database failure other than an unreachable database |
| `COMMON-8001` | 500 | A write violated a unique constraint |

### 1.4 Validation Error Detail

When `COMMON-4001` is returned, `detail` contains a list of field-level errors:

```json
{
    "error_code": "COMMON-4001",
    "message": "Request validation failed",
    "detail": {
        "errors": [
            {
                "field": "source_name",
                "issue": "must be one of: HKEX, MINGPAO, AASTOCKS, YAHOO_HK"
            },
            {
                "field": "k",
                "issue": "must be between 1 and 50"
            }
        ]
    }
}
```

---

## 2. SADI — Stock Assistant Data Ingestion

Base URL: `http://sadi/v1`

### 2.1 Endpoints Overview

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Service health check |
| `POST` | `/crawl` | Trigger a crawl execution |
| `GET` | `/cleaned_news/{cleaned_id}` | Fetch a single cleaned article by ID |
| `POST` | `/cleaned_news/batch` | Fetch multiple cleaned articles by ID list |

---

### 2.2 `GET /v1/health`

Returns service health status.

**Response `HTTP 200`:**

```json
{
    "status": "healthy",
    "database": "ok",
    "redis": "ok"
}
```

| Field | Values | Description |
|---|---|---|
| `status` | `healthy` / `degraded` / `unhealthy` | Overall service status |
| `database` | `ok` / `error` | PostgreSQL connectivity |
| `redis` | `ok` / `error` | Redis connectivity |

**HTTP status codes:**
- All components healthy → `200` with `status: healthy`
- Any component degraded → `200` with `status: degraded`
- Database or Redis unreachable → `503` with `status: unhealthy`

> **`degraded` is not implemented by SADI's MVP.** `database`/`redis` are currently
> binary (`ok`/`error` only — there is no component-level `degraded` value yet
> either), so today's health check only ever reports `healthy` or `unhealthy`. A
> meaningful `degraded` signal needs something a binary connectivity ping can't
> provide — the leading candidate is consumer-group lag on
> `stream:raw_news_inserted` (Redis reachable, but the cleaning pipeline is falling
> behind), not an arbitrary resource-saturation threshold with no load data to
> calibrate it against. Planned future enhancement, not a bug.

---

### 2.3 `POST /v1/crawl`

Triggers a crawl execution for a single source asynchronously. SADI begins crawling immediately and signals completion via `stream:crawl_completed` when done.

**Request body:**

```json
{
    "execution_id": "550e8400-e29b-41d4-a716-446655440000",
    "source_name": "HKEX",
    "from": "2026-04-06T22:00:00+08:00",
    "to": "2026-04-07T09:00:00+08:00"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `execution_id` | String | Yes | Correlation ID from Admin Scheduler; echoed back in `stream:crawl_completed` |
| `source_name` | String | Yes | Source identifier: `HKEX`, `MINGPAO`, `AASTOCKS`, `YAHOO_HK`. Must match a known Crawler class in SADI |
| `from` | String (ISO 8601 datetime with timezone) | HKEX only | Start of the time window to crawl, inclusive: HKEX filings released at or after it. Required for HKEX, ignored for other sources |
| `to` | String (ISO 8601 datetime with timezone) | HKEX only | End of the time window, exclusive: HKEX filings released before it. Required for HKEX, must be after `from`; ignored for other sources |

**Response `HTTP 202 Accepted`:**

```json
{
    "execution_id": "550e8400-e29b-41d4-a716-446655440000",
    "status": "accepted"
}
```

| Field | Type | Description |
|---|---|---|
| `execution_id` | String | Echoed from request; used to match `stream:crawl_completed` signal |
| `status` | String | Always `accepted` on HTTP 202 |

**Error codes:**

| Error Code | HTTP Status | Trigger |
|---|---|---|
| `COMMON-4000` | 400 | Malformed JSON body |
| `COMMON-4001` | 400 | Validation failed: `execution_id` missing, `source_name` missing or unknown, `from`/`to` invalid format or without a timezone, HKEX without both `from` and `to`, or `from` not before `to` |
| `COMMON-5001` | 503 | Database or Redis unavailable |

---

### 2.4 `GET /v1/cleaned_news/{cleaned_id}`

Fetches a single cleaned article record by `cleaned_id`. Called by SAPI Entity Analysis Layer when processing individual articles.

**Path parameter:**

| Parameter | Type | Description |
|---|---|---|
| `cleaned_id` | UUID | Primary key of the `cleaned_news` record |

**Response `HTTP 200`:**

```json
{
    "cleaned_id": "550e8400-e29b-41d4-a716-446655440000",
    "raw_id": "660e8400-e29b-41d4-a716-446655440001",
    "title_cleaned": "騰訊控股公佈第四季業績",
    "body_cleaned": "騰訊控股（00700.HK）第四季廣告收入錄得強勁增長...",
    "published_at": "2025-01-15T00:00:00Z",
    "source_name": "MINGPAO",
    "source_url": "https://finance.mingpao.com/...",
    "created_at": "2025-01-15T00:05:00Z"
}
```

| Field | Type | Description |
|---|---|---|
| `cleaned_id` | UUID | Primary key |
| `raw_id` | UUID | FK to `raw_news` record for traceability |
| `title_cleaned` | String | Normalised article title |
| `body_cleaned` | String | Normalised plain text body |
| `published_at` | ISO 8601 datetime (UTC) / null | Article publish time; null if unavailable in source |
| `source_name` | String | Source identifier, e.g. `MINGPAO` |
| `source_url` | String | Original article URL |
| `created_at` | ISO 8601 datetime (UTC) | Record creation time |

**Error codes:**

| Error Code | HTTP Status | Trigger |
|---|---|---|
| `COMMON-4004` | 404 | `cleaned_id` not found |
| `COMMON-5001` | 503 | Database unavailable |

---

### 2.5 `POST /v1/cleaned_news/batch`

Fetches multiple cleaned article records by ID list. Called by SAPI Entity Analysis Layer for batch article content retrieval.

**Request body:**

```json
{
    "cleaned_ids": [
        "550e8400-e29b-41d4-a716-446655440000",
        "660e8400-e29b-41d4-a716-446655440001"
    ]
}
```

| Field | Type | Required | Constraints | Description |
|---|---|---|---|---|
| `cleaned_ids` | Array of UUID | Yes | Min 1, max 50 | List of `cleaned_news` primary keys |

**Response `HTTP 200`:**

```json
{
    "results": [
        {
            "cleaned_id": "550e8400-e29b-41d4-a716-446655440000",
            "raw_id": "660e8400-e29b-41d4-a716-446655440001",
            "title_cleaned": "騰訊控股公佈第四季業績",
            "body_cleaned": "騰訊控股（00700.HK）第四季廣告收入錄得強勁增長...",
            "published_at": "2025-01-15T00:00:00Z",
            "source_name": "MINGPAO",
            "source_url": "https://finance.mingpao.com/...",
            "created_at": "2025-01-15T00:05:00Z"
        }
    ]
}
```

| Field | Type | Description |
|---|---|---|
| `results` | Array | Found records; same schema as `GET /cleaned_news/{cleaned_id}` response. IDs not found are silently omitted |

**Error codes:**

| Error Code | HTTP Status | Trigger |
|---|---|---|
| `COMMON-4000` | 400 | Malformed JSON body |
| `COMMON-4001` | 400 | Validation failed: `cleaned_ids` empty or exceeds 50 items, invalid UUID format |
| `COMMON-5001` | 503 | Database unavailable |

---

## 3. SAPI — Stock Assistant Pipeline Intelligence

Base URL: `http://sapi/v1`

### 3.1 Endpoints Overview

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Service health check |
| `GET` | `/morning-brief` | Fetch scored Morning Brief events |
| `POST` | `/admin/hk-stock-list-sync` | Trigger a refresh of the HK Stock List cache; called by Admin on a schedule |
| `POST` | `/admin/morning-brief-refresh` | Rebuild the Morning Brief cache with fresh recency; called by Admin on a schedule |

---

### 3.2 `GET /v1/health`

Returns service health status.

**Response `HTTP 200`:**

```json
{
    "status": "healthy",
    "database": "ok",
    "redis_stream": "ok",
    "redis_state": "ok",
    "hk_stock_list": "ok",
    "layers": {
        "entity_analysis": "ok",
        "aggregation": "ok",
        "scoring": "ok",
        "cache": "ok"
    }
}
```

| Field | Values | Description |
|---|---|---|
| `status` | `healthy` / `degraded` / `unhealthy` | Overall service status |
| `database` | `ok` / `error` | PostgreSQL connectivity |
| `redis_stream` | `ok` / `error` | `RedisStreamClient` connectivity |
| `redis_state` | `ok` / `error` | `RedisStateClient` connectivity |
| `hk_stock_list` | `ok` / `not_ready` | `ok` once loaded (entries > 0); `not_ready` at 0 entries — covers both "still loading" and "fetch failed," which aren't distinguished from cache state alone |
| `layers.entity_analysis` | `ok` / `error` | Entity Analysis Layer consumer coroutine status |
| `layers.aggregation` | `ok` / `error` | Aggregation Layer consumer coroutine status |
| `layers.scoring` | `ok` / `error` | Scoring Layer consumer coroutine status |
| `layers.cache` | `ok` / `error` | Cache Layer consumer coroutine status |

**HTTP status codes:**
- All components healthy → `200` with `status: healthy`
- `database`/`redis_stream`/`redis_state`/`hk_stock_list` all healthy, but any `layers.*` is `error` → `200` with `status: degraded` (a layer's consumer coroutine crashed but hasn't yet been auto-restarted; self-healing and transient — SAPI TAD §12.1)
- Database or Redis unreachable, or `hk_stock_list` is `not_ready` → `503` with `status: unhealthy`

---

### 3.3 `GET /v1/morning-brief`

Returns a ranked list of scored Entity-Event Pairs for the Morning Brief. The server returns the top `k` pairs prioritising watchlist-matching stocks; the client applies `POOL_MATCH_BOOST` and re-ranks locally.

**Query parameters:**

| Parameter | Type | Required | Constraints | Description |
|---|---|---|---|---|
| `stocks` | Array of String | Yes | At least one; each a 5-digit HK stock code. Repeated parameter: `?stocks=00700&stocks=09988` | Client watchlist stock codes, bare (no exchange suffix) e.g. `00700` — same canonical form as `events[].stock_code`, no conversion needed either direction |
| `k` | Integer | No | 1–50; default `TOP_K_DEFAULT` (20) | Number of events to return |

**Response `HTTP 200` — normal:**

```json
{
    "cache_version": 43,
    "last_updated": "2025-01-15T00:28:00Z",
    "events": [
        {
            "event_id": "550e8400-e29b-41d4-a716-446655440000",
            "exchange": "HKEX",
            "stock_code": "00700",
            "event_type_primary": "EARNINGS",
            "abs_final_score": 7.43,
            "base_rule_score": 8.95,
            "first_seen_at": "2025-01-15T00:00:00Z",
            "last_seen_at": "2025-01-15T06:00:00Z",
            "event": {
                "event_type_secondary": ["BUYBACK"],
                "source_count": 3,
                "source_list": [
                    {
                        "source_name": "MINGPAO",
                        "url": "https://finance.mingpao.com/...",
                        "published_at": "2025-01-15T00:00:00Z"
                    }
                ],
                "summary_short": "騰訊Q4廣告收入超預期",
                "summary_full": "騰訊第四季廣告收入按年增長32%，主要受惠於微信視頻號廣告業務強勁增長...",
                "key_numbers": [
                    "廣告收入+32% YoY",
                    "總收入HK$1,722億",
                    "回購計劃HK$1,000億"
                ]
            },
            "score": {
                "stock_impact_score": 3.8,
                "llm_fallback": false,
                "rule_score_detail": {
                    "event_type_score": 9.0,
                    "source_authority_score": 8.5,
                    "sentiment_strength_score": 8.5,
                    "source_heat_score": 7.0
                },
                "llm_score_detail": {
                    "adjustment_reason": "業績顯著超預期，回購規模反映管理層對前景高度信心，對股價具明確正面催化作用",
                    "score_version": "v1.0.0",
                    "scored_at": "2025-01-15T00:28:00Z"
                }
            }
        }
    ]
}
```

| Field | Type | Description |
|---|---|---|
| `cache_version` | Integer | Current cache version number |
| `last_updated` | ISO 8601 datetime (UTC) | Time of last successful cache build |
| `events` | Array | Watchlist-matching events first, then non-watchlist events backfilling up to `k`; each group sorted by `abs_final_score` DESC server-side (ties: `\|base_rule_score\|`, then `last_seen_at`, then `first_seen_at`, all DESC) |
| `events[].event_id` | UUID | Primary key |
| `events[].exchange` | String | Exchange identifier, e.g. `HKEX` |
| `events[].stock_code` | String | Bare HK stock code, e.g. `00700` — no exchange suffix; `events[].exchange` already carries that |
| `events[].event_type_primary` | String | Primary event classification |
| `events[].abs_final_score` | Float | Final score including recency as of the cache version's build (new scores, or the daily refresh, §3.5); primary sort key |
| `events[].base_rule_score` | Float | Signed rule score including recency as of the cache version's build; magnitude (`\|base_rule_score\|`) is the secondary sort key; sign indicates direction — positive (利好) / negative (利空) — for client display |
| `events[].first_seen_at` | ISO 8601 datetime (UTC) | Earliest constituent article publish time |
| `events[].last_seen_at` | ISO 8601 datetime (UTC) | Most recent constituent article publish time |
| `events[].event.event_type_secondary` | Array of String | Up to 2 secondary event types; empty array if none |
| `events[].event.source_count` | Integer | Number of distinct sources reporting this event |
| `events[].event.source_list` | Array | Source attribution list |
| `events[].event.summary_short` | String | Short summary ≤30 Chinese characters |
| `events[].event.summary_full` | String | Full summary ≤150 Chinese characters |
| `events[].event.key_numbers` | Array of String | Up to 3 extracted numeric data points; empty array if none |
| `events[].score.stock_impact_score` | Float | EventScoringSkill output [-5, +5] |
| `events[].score.llm_fallback` | Boolean | True if EventScoringSkill failed and rule score only was used |
| `events[].score.rule_score_detail` | Object | Per-dimension rule score breakdown |
| `events[].score.llm_score_detail.adjustment_reason` | String | Plain-language AI explanation (Traditional Chinese) |
| `events[].score.llm_score_detail.score_version` | String | Skill version that produced this score |
| `events[].score.llm_score_detail.scored_at` | ISO 8601 datetime (UTC) | Score computation time |

**Response `HTTP 200` — cache built, no events match the filter:** once a cache version has ever been built, `cache_version`/`last_updated` are always non-null — a query matching nothing just returns an empty `events` array against the current version.

```json
{
    "cache_version": 43,
    "last_updated": "2025-01-15T00:28:00Z",
    "events": []
}
```

"Pipeline not yet run" (no successful cache build has ever completed) is a `COMMON-5001` `503`, not a `200` — `cache_version`/`last_updated` are never null on a `200` response.

**Error codes:**

| Error Code | HTTP Status | Trigger |
|---|---|---|
| `COMMON-4001` | 400 | Validation failed: `stocks` missing, or an item not a 5-digit code; `k` out of range |
| `COMMON-5001` | 503 | Redis unavailable, or no successful cache build has ever completed |
| `COMMON-6000` | 500 | The stored cache version could not be parsed |

---

### 3.4 `POST /v1/admin/hk-stock-list-sync`

Triggers a synchronous refresh of the HK Stock List cache used by `lookup_stock` (SAPI TAD §9.2.1). Fetches HKEXnews's bilingual stock-list JSON endpoints, cross-checks against the official "List of Securities" for equity filtering, and replaces the cache on success. Called by Admin's `HK_STOCK_LIST_SYNC` job on a daily schedule (`admin/docs/system-design.md`); not required for SAPI's own startup, which performs this same fetch eagerly and independently.

**Request:** no body.

**Response `HTTP 200`:**

```json
{
    "status": "success",
    "entries_loaded": 2431
}
```

| Field | Type | Description |
|---|---|---|
| `status` | String | Always `success` on `HTTP 200` |
| `entries_loaded` | Integer | Number of equity entries written to the cache after filtering |

**Error codes:**

| Error Code | HTTP Status | Trigger |
|---|---|---|
| `COMMON-5002` | 503 | HKEXnews JSON endpoints or the official "List of Securities" download unreachable/timed out/erroring — a resource/availability issue; existing cache left untouched |
| `COMMON-6000` | 500 | Fetch succeeded, but the response could not be parsed into the expected shape, or yielded zero equities (HKEX changed its files, or a SAPI-side parsing bug) — a code issue, not an availability one; existing cache left untouched |

---

### 3.5 `POST /v1/admin/morning-brief-refresh`

Rebuilds the Morning Brief cache so its rankings reflect recency as of now. The cache is otherwise rebuilt only when new scores arrive, so on a quiet day its recency would stay as of the last build (SAPI TAD §6.9). Called by Admin's `MORNING_BRIEF_REFRESH` job on a daily schedule (`admin/docs/system-design.md` §3.6); the time of day is Admin's configuration.

Synchronous: the response is returned once the new cache version has been written. If a cache build triggered by new scores is already running, the refresh waits for it to finish first.

**Request:** no body.

**Response `HTTP 200`:**

```json
{
    "status": "success",
    "cache_version": 44
}
```

| Field | Type | Description |
|---|---|---|
| `status` | String | Always `success` on `HTTP 200` |
| `cache_version` | Integer | The cache version the refresh wrote — `GET /v1/morning-brief` serves it from now on |

**Error codes:**

| Error Code | HTTP Status | Trigger |
|---|---|---|
| `COMMON-5001` | 503 | Redis or the database unavailable — no new version written; the previous one keeps serving |

---|---|---|
| `COMMON-5001` | 503 | Redis unavailable — the request could not be queued |

---

## 4. Admin — MWP Admin Service

Base URL: `http://admin/v1`

### 4.1 Endpoints Overview

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Service health check |
| `GET` | `/sources` | Fetch all active source configurations |

---

### 4.2 `GET /v1/health`

Returns service health status.

**Response `HTTP 200`:**

```json
{
    "status": "healthy",
    "database": "ok",
    "redis": "ok",
    "scheduler": "ok"
}
```

| Field | Values | Description |
|---|---|---|
| `status` | `healthy` / `degraded` / `unhealthy` | Overall service status |
| `database` | `ok` / `error` | PostgreSQL connectivity |
| `redis` | `ok` / `error` | Redis connectivity |
| `scheduler` | `ok` / `error` | Scheduler main loop thread status |

**HTTP status codes:**
- All components healthy → `200` with `status: healthy`
- Any component degraded → `200` with `status: degraded`
- Database or Redis unreachable → `503` with `status: unhealthy`

---

### 4.3 `GET /v1/sources`

Returns all currently active source configurations. Consumed by SAPI for `authority_weight` lookup on startup and TTL-based cache refresh.

**Response `HTTP 200`:**

```json
{
    "sources": [
        {
            "source_id": "550e8400-e29b-41d4-a716-446655440000",
            "source_name": "HKEX",
            "authority_weight": 9.0,
            "is_active": true,
            "updated_at": "2025-01-15T00:00:00Z"
        }
    ]
}
```

| Field | Type | Description |
|---|---|---|
| `source_id` | UUID | Primary key |
| `source_name` | String | Canonical source identifier, e.g. `HKEX`, `MINGPAO` |
| `authority_weight` | Float | Source authority score for SAPI Rule Score |
| `is_active` | Boolean | Always `true` — only active sources are returned |
| `updated_at` | ISO 8601 datetime (UTC) | Last configuration update time |

**Error codes:**

| Error Code | HTTP Status | Trigger |
|---|---|---|
| `COMMON-5001` | 503 | Database unavailable |

---

## Appendix: Error Code Registry

### SADI Error Codes

No service-specific error codes defined in MVP.

### SAPI Error Codes

No service-specific error codes defined in MVP.

### ADMIN Error Codes

No service-specific error codes defined in MVP.

### COMMON Error Codes

| Error Code | HTTP Status | Description |
|---|---|---|
| `COMMON-4000` | 400 | Malformed request |
| `COMMON-4001` | 400 | Request validation failed |
| `COMMON-4004` | 404 | Resource not found |
| `COMMON-4005` | 405 | Method not allowed |
| `COMMON-5000` | 500 | Internal server error |
| `COMMON-5001` | 503 | Service unavailable — tools or services this service controls unreachable, or not initialized yet |
| `COMMON-5002` | 503 | Service unavailable — third-party tools or outside services unavailable |
| `COMMON-6000` | 500 | Content cannot be parsed |
| `COMMON-7000` | — | LLM call failed |
| `COMMON-7001` | — | LLM rate limit hit |
| `COMMON-7002` | — | LLM provider error |
| `COMMON-7003` | — | LLM authentication failed |
| `COMMON-7004` | — | LLM schema violation |
| `COMMON-7005` | — | LLM request rejected |
| `COMMON-8000` | 500 | Database error |
| `COMMON-8001` | 500 | Unique constraint violated |

---

*— End of Document | API Specification v0.2 | Work in progress —*