# MWP Admin Service
## Technical Architecture Document — v0.2

| Field | Detail |
|---|---|
| Service Name | MWP Admin Service |
| Document Version | TAD v0.2 |
| Parent System | HK Stock AI Research Assistant |
| Service Responsibility | System configuration, source management, and job scheduling |
| Tech Stack | Java 21 + Spring Boot 3 |
| Dependencies | PostgreSQL 16, Redis, SADI (via API + Redis Streams) |
| Document Status | DRAFT — Work in progress |

---

## Table of Contents

1. [Scheduler Framework](#1-scheduler-framework)
2. [CrawlHandler](#2-crawlhandler)
3. [HkStockListSyncHandler](#3-hkstocklistsynchandler)
4. [Source API](#4-source-api)
5. [Redis Stream Signal Specification](#5-redis-stream-signal-specification)
6. [API](#6-api)
7. [Deployment](#7-deployment)
8. [Open Questions](#8-open-questions)

---

## 1. Scheduler Framework

### 1.1 Overview

The Scheduler Framework is a module within MWP Admin Service responsible for time-based job triggering. It reads job configurations from the database, generates scheduled trigger records, and dispatches execution to dynamically loaded handler implementations.

> **Core Principle:** The framework is generic — it has no knowledge of business logic. All business behaviour is encapsulated in handler implementations that conform to the JobHandler contract.

### 1.2 Database Design

#### `scheduled_jobs`

Stores job configuration. One record per named job. Modified by operators only.

| Field | Type | Description |
|---|---|---|
| `job_id` | UUID | Primary key |
| `job_name` | VARCHAR | Human-readable name, e.g. `hkex-morning-crawl` |
| `handler_key` | VARCHAR | Maps to handler class name in handlers package, e.g. `CRAWL` |
| `job_params` | JSONB | Per-job parameters passed to handler via `JobContext`, e.g. `{"source_name": "HKEX"}` |
| `start_time` | TIME (UTC) | Time of the job's first trigger of the day |
| `interval_value` | INTEGER | Time between the job's triggers, in `interval_unit`s; greater than 0 |
| `interval_unit` | ENUM | `MINUTE` / `HOUR` / `DAY` |
| `execution_timeout_s` | INTEGER | Execution timeout passed to `Future.get(timeout)`; Null uses `DEFAULT_EXECUTION_TIMEOUT_S` |
| `is_active` | BOOLEAN | Whether this job is currently enabled |
| `created_at` | TIMESTAMPTZ | Record creation time UTC |
| `updated_at` | TIMESTAMPTZ | Last updated time UTC |

**MVP seed data:**

| job_name | handler_key | job_params | start_time | interval_value / unit |
|---|---|---|---|---|
| `hkex-evening-crawl` | `CRAWL` | `{"source_name": "HKEX"}` | 14:00 UTC | 1 / `DAY` |
| `hkex-morning-crawl` | `CRAWL` | `{"source_name": "HKEX"}` | 01:00 UTC | 1 / `DAY` |
| `mingpao-crawl` | `CRAWL` | `{"source_name": "MINGPAO"}` | 00:05 UTC | 1 / `HOUR` |
| `aastocks-crawl` | `CRAWL` | `{"source_name": "AASTOCKS"}` | 00:15 UTC | 1 / `HOUR` |
| `yahoo-hk-crawl` | `CRAWL` | `{"source_name": "YAHOO_HK"}` | 00:25 UTC | 1 / `HOUR` |
| `hk-stock-list-sync` | `HK_STOCK_LIST_SYNC` | `{}` | 00:00 UTC | 1 / `DAY` |
| `morning-brief-refresh` | `MORNING_BRIEF_REFRESH` | `{}` | 00:30 UTC | 1 / `DAY` |

> **HKEX:** Two daily executions — evening (14:00 UTC = 22:00 HKT, post-market) and morning (01:00 UTC = 09:00 HKT, pre-open). Both use `interval = 1 DAY`, generating exactly one trigger per day each.
>
> **Other sources:** `interval = 1 HOUR` with no stop time — triggers generated for every hour of the day (24 triggers/day per source). The three start a few minutes apart (:05/:15/:25) so their runs and logs don't overlap.
>
> **SAPI jobs:** the HK Stock List sync (08:00 HKT) and the Morning Brief refresh (08:30 HKT) both run before the 09:00 HKT pre-open, the refresh after the sync.

#### `scheduled_triggers`

Pre-generated trigger time points for all active jobs, generated once a day (§1.3). The main loop polls this table rather than computing trigger times inline.

| Field | Type | Description |
|---|---|---|
| `trigger_id` | UUID | Primary key |
| `job_id` | UUID | FK → `scheduled_jobs.job_id` |
| `scheduled_time` | TIMESTAMPTZ | Pre-computed trigger time UTC; indexed |
| `status` | ENUM | `PENDING` / `DISPATCHED` / `FIRED` / `SKIPPED` / `MISSED` |
| `execution_id` | UUID | FK → `job_executions.execution_id`; Null until fired |
| `created_at` | TIMESTAMPTZ | Record creation time UTC |
| `updated_at` | TIMESTAMPTZ | Last updated time UTC |

> **Trigger status flow:** `PENDING` → `DISPATCHED` (claimed by the main loop, §1.4) → `FIRED` (init returned true) / `SKIPPED` (init returned false). `PENDING` or `DISPATCHED` → `MISSED` (stale on service restart).

> **Manual re-trigger:** Insert a new `PENDING` record with `scheduled_time = now()`. The main loop picks it up on the next cycle.

#### `job_executions`

One record per handler invocation. Written and updated exclusively by the framework.

| Field | Type | Description |
|---|---|---|
| `execution_id` | UUID | Primary key |
| `job_id` | UUID | FK → `scheduled_jobs.job_id` |
| `status` | ENUM | `RUNNING` / `SUCCESS` / `FAILED` / `INTERRUPTED` |
| `start_time` | TIMESTAMPTZ | Written by framework after `init()` returns True; equals `trigger.scheduled_time` |
| `completed_at` | TIMESTAMPTZ | Null until terminal state reached |
| `error_detail` | TEXT | Null unless `FAILED` |
| `created_at` | TIMESTAMPTZ | Record creation time UTC |
| `updated_at` | TIMESTAMPTZ | Last updated time UTC |

> **Execution status flow:** `RUNNING` → `SUCCESS` / `FAILED` (exception or timeout) / `INTERRUPTED` (stale on service restart)

### 1.3 Trigger Generation

**Daily generation:** the main loop generates the day's trigger records for every `is_active = true` job when the UTC date changes, and at startup for the current day (§1.4). Generation skips a trigger time the job already has a record for, so a restart never duplicates the day's triggers.

**Trigger calculation:**

```mermaid
flowchart TD
    A([Generate a job's triggers for the day]) --> B[t = start_time]
    B --> C{t <= 23:59?}
    C -->|Yes| D[Insert PENDING trigger at t\nunless the job already has one at t]
    D --> E[t = t + interval]
    E --> C
    C -->|No| F([Done])
```

> `interval = 1 DAY` produces exactly one trigger per day at `start_time`. `interval = 1 HOUR` produces 24 triggers. The same formula handles both cases uniformly — no special branching required.

> Every job runs for the full day. Scheduling constraints (e.g. crawl only during trading hours) are expressed by adjusting `start_time` and `interval`, or by adding a second job record.

### 1.4 Scheduler Main Loop

**Startup sequence:**

```mermaid
flowchart TD
    A([Admin Service starts]) --> V[Check every active job's handler_key\nhas a handler, §1.5\nfail startup otherwise]
    V --> B[Mark stale RUNNING executions\nstatus = INTERRUPTED]
    B --> C[Generate today's triggers\nskipping times that already have one]
    C --> D[Mark stale PENDING and DISPATCHED triggers\nwhere scheduled_time <= now\nstatus = MISSED]
    D --> F([Enter main loop])
```

> Generation runs before the stale check, so on a start later in the day the day's past trigger times are recorded as `MISSED` rather than fired late.

**Main loop:**

```mermaid
flowchart TD
    A([Loop start]) --> B[Sleep SCHEDULER_LOOP_INTERVAL_S]
    B --> C{UTC date changed\nsince the last generation?}
    C -->|Yes| D[Generate the new day's triggers]
    C -->|No| E
    D --> E[Claim due triggers, oldest first,\nup to the free dispatch threads:\nPENDING → DISPATCHED]
    E --> G[Submit each claimed trigger\nto the dispatch executor]
    G --> A
```

> Claiming moves a trigger from `PENDING` to `DISPATCHED` in the same statement that selects it, so a trigger whose dispatch hasn't reached `FIRED` or `SKIPPED` yet is never picked up again. Claiming only as many triggers as there are free dispatch threads keeps a backlog in the table, not in the executor's queue. The main loop does not await individual dispatches.

> **Two executors.** A dispatch runs on the dispatch executor. Once `init()` returns true, it submits `execute()` to a separate job executor and waits on it with `Future.get(execution_timeout_s)`. Both executors have `MAX_CONCURRENT_DISPATCHES` threads. Each job's waiting dispatch thread and its working job thread come from different pools. If they shared one pool, a burst of dispatches could fill it, leave their own `execute()` calls queued behind them, and time every one of them out. Each dispatch submits at most one `execute()`, so the job executor never needs more threads than the dispatch executor.

### 1.5 Handler Contract

#### JobHandler Interface

| Method | Description |
|---|---|
| `init(context)` | Decides whether execution should proceed. Returns `true` to proceed, `false` to skip. Raises on unrecoverable error. If retry is needed, handler inserts a new `PENDING` trigger before returning `false`. |
| `execute(context)` | Core business logic, run on the job executor (§1.4). Subject to `Future.get(execution_timeout_s)` timeout enforced by `JobExecutor`, which cancels it on timeout. Every wait inside it is bounded or ends when cancelled (HTTP timeouts, §2.3's crawl-completed wait), so a cancelled `execute()` actually returns and frees its thread. |
| `complete_with_success(context)` | Called after `SUCCESS` committed. For post-execution business logic. |
| `complete_with_error(context, error)` | Called after `FAILED` committed. For alerting and cleanup. |

#### JobContext

`JobContext` carries information the framework produces or can derive at dispatch time. Handler-specific configuration and query results are the handler's own responsibility.

| Field | Type | Populated by | Description |
|---|---|---|---|
| `job_id` | UUID | Framework at dispatch | From `scheduled_triggers.job_id` |
| `trigger_id` | UUID | Framework at dispatch | From `scheduled_triggers.trigger_id` |
| `job_params` | Map | Framework at dispatch | Parsed from `scheduled_jobs.job_params` JSONB; e.g. `{"source_name": "HKEX"}` |
| `execution_id` | UUID | Framework after `init()` returns True | Set after `RUNNING` record written; available to `execute()` and `complete_*()` |
| `start_time` | datetime | Framework after `init()` returns True | Set after `RUNNING` record written; equals `trigger.scheduled_time` |

> `JobContext` is a placeholder in MVP. Per-job metadata fields may be added post-MVP as needed.

> `previous_start_time` is not in context. Handlers that need the previous execution's `start_time` query `job_executions` directly within `execute()`.

#### Handler Loading

Each handler is a Spring bean implementing `JobHandler` that declares the `handler_key` it serves, so it gets its clients and repositories by dependency injection. `JobExecutor` collects every handler bean into a map keyed by `handler_key` and looks up the job's key at dispatch. At startup the service checks that every active job's `handler_key` has a handler and fails to start otherwise (§1.4), so a mistyped key is found at deploy, not at the job's first trigger.

### 1.6 Framework Execution Flow

```mermaid
flowchart TD
    A([dispatch trigger]) --> B[Look up the handler\nby handler_key]
    B --> C[Build JobContext\njob_id + trigger_id + job_params]
    C --> D[await handler.init]
    D --> E{Result?}
    E -->|Raises| F[log error\nno execution record written]
    E -->|False| G[update trigger\nstatus = SKIPPED]
    E -->|True| H[Write execution\nstatus = RUNNING\nstart_time = trigger.scheduled_time\nUpdate trigger status = FIRED\nSet context.execution_id\nSet context.start_time]
    H --> I[Submit handler.execute to the job executor\nFuture.get with execution_timeout_s]
    I --> J{Result?}
    J -->|Success| K[update execution\nstatus = SUCCESS\ncompleted_at = now\ncommit]
    J -->|TimeoutError| L[cancel execute\nupdate execution\nstatus = FAILED\nerror_detail = execution timeout\ncompleted_at = now\ncommit]
    J -->|Exception| M[update execution\nstatus = FAILED\nerror_detail = str e\ncompleted_at = now\ncommit]
    K --> N[handler.complete_with_success]
    L --> O[handler.complete_with_error]
    M --> O
```

> `commit()` is called before `complete_with_success` / `complete_with_error`. Terminal state is persisted even if the complete methods raise.

### 1.7 Responsibility Boundary

| Responsibility | Framework | Handler |
|---|---|---|
| Generate daily trigger records | yes | |
| Claim due triggers (`PENDING` → `DISPATCHED`) and dispatch | yes | |
| Limit concurrent dispatches to the free dispatch threads | yes | |
| Look up the handler by `handler_key`; check every active job has one at startup | yes | |
| Parse `job_params` from `scheduled_jobs` and populate `JobContext` | yes | |
| Decide whether to execute (conflict detection) | | `init()` |
| Insert retry trigger on conflict | | `init()` |
| Write and update `job_executions` records | yes | |
| Commit execution status to terminal state | yes | |
| Apply `Future.get` execution timeout; cancel `execute()` on timeout | yes | |
| Core business execution logic | | `execute()` |
| Bound every wait, so a cancelled `execute()` returns | | `execute()` |
| Query previous execution data | | `execute()` |
| Post-success business logic | | `complete_with_success()` |
| Post-failure business logic | | `complete_with_error()` |
| Recover `RUNNING` → `INTERRUPTED` on startup | yes | |
| Recover `PENDING` / `DISPATCHED` trigger → `MISSED` on startup | yes | |
| Generate the day's triggers at startup and at each UTC date change | yes | |

### 1.8 Configuration Parameters

| Parameter | Default | Description |
|---|---|---|
| `DEFAULT_EXECUTION_TIMEOUT_S` | 1800 | Global execution timeout (30 min); overridden per job via `scheduled_jobs.execution_timeout_s` |
| `SCHEDULER_LOOP_INTERVAL_S` | 60 | Main loop wake interval (seconds) |
| `MAX_CONCURRENT_DISPATCHES` | 10 | Thread count of the dispatch executor and of the job executor (§1.4); limits concurrent dispatches |

---

## 2. CrawlHandler

### 2.1 Overview

`CRAWL` is the single handler implementation for all source crawl jobs. It reads `source_name` from `context.job_params`, triggers SADI's crawl pipeline via `POST /crawl`, and awaits completion via `stream:crawl_completed`.

| handler_key | Handles |
|---|---|
| `CRAWL` | All source crawl jobs — `source_name` resolved from `context.job_params` |

### 2.2 `init()`

```mermaid
flowchart TD
    A([init called]) --> B[Query job_executions\nWHERE job_id = job_id\nAND status = RUNNING]
    B --> C{RUNNING found?}
    C -->|No| D([return True])
    C -->|Yes| E[Insert scheduled_triggers\nscheduled_time = now + retry_delay\nstatus = PENDING]
    E --> F([return False])
```

> `retry_delay` is a fixed constant within the handler (default: 5 minutes). If per-job tuning is needed post-MVP, it can be added to `job_params`.

### 2.3 `execute()`

```mermaid
flowchart TD
    A([execute called]) --> B[Read source_name from context.job_params]
    B --> R[Register a wait for context.execution_id\nwith the crawl-completed consumer, §5]
    R --> C[POST /v1/crawl\nbody: execution_id source_name from to]
    C --> D[Wait for the crawl_completed message\nfor context.execution_id]
    D --> E{message.status?}
    E -->|SUCCESS| F([return normally])
    E -->|FAILED| G([raise with message.error_detail])
```

> The wait is registered before `POST /v1/crawl`, so a signal SADI publishes before its response arrives is still matched. The wait is removed when `execute()` returns, raises or is cancelled.

> `from` and `to` in the request body are the window an HKEX crawl covers, as ISO 8601 UTC datetimes; SADI uses them only for HKEX, so other sources' requests leave them out.
> - `to` is this trigger's scheduled time.
> - `from` is the `start_time` of the latest `SUCCESS` execution of any HKEX crawl job (`hkex-morning-crawl` and `hkex-evening-crawl` share one chain): that execution's window ended there. A crawl that fails, is missed or is skipped doesn't move `from`, so the next HKEX crawl covers its window too. With no successful HKEX execution yet, `from` is the previous scheduled HKEX trigger time.
> - Windows can overlap after a failure; SADI stores each filing once by its URL.

> `execute()` is subject to `Future.get(execution_timeout_s)` timeout enforced by `JobExecutor`. On timeout, the framework cancels `execute()`, which ends the wait, marks the execution `FAILED` and calls `complete_with_error()`.

### 2.4 `complete_with_success()`

No-op in MVP.

### 2.5 `complete_with_error()`

Logs a CRITICAL alert with fields: `job_id`, `execution_id`, `source_name`, `error_detail`.

---

## 3. HkStockListSyncHandler

### 3.1 Overview

`HK_STOCK_LIST_SYNC` triggers SAPI's HK Stock List refresh (SAPI system-design §9.2.1) via a synchronous HTTP call. Unlike `CRAWL`, no Redis Stream await is needed — the operation (fetch, filter, Redis write) completes within a normal request/response cycle, so `execute()` just awaits the HTTP response directly.

| handler_key | Handles |
|---|---|
| `HK_STOCK_LIST_SYNC` | Daily HK Stock List refresh on SAPI |

### 3.2 `init()`

Same check as `CRAWL`'s `init()` (§2.2): query `job_executions` for an existing `RUNNING` record for this `job_id`; if found, insert a retry `PENDING` trigger and return `False`; otherwise return `True`.

### 3.3 `execute()`

```mermaid
flowchart TD
    A([execute called]) --> B[POST /v1/admin/hk-stock-list-sync\non SAPI]
    B --> C{Result?}
    C -->|200| D([return normally])
    C -->|Non-2xx, timeout, or connection failure\ne.g. SAPI unreachable| E([raise])
```

> `execute()` is subject to `Future.get(execution_timeout_s)` timeout enforced by `JobExecutor`, same as `CRAWL`. SAPI's own startup fetch (independent of this handler) means a failed or delayed sync here degrades freshness, not availability — see SAPI system-design §9.2.1. A connection failure (SAPI unreachable) is treated identically to an error response — both just raise and let the framework mark the execution `FAILED`; there is no separate error code for it, since there's no HTTP response to carry one.

### 3.4 `complete_with_success()`

No-op in MVP.

### 3.5 `complete_with_error()`

Logs a CRITICAL alert with fields: `job_id`, `execution_id`, `error_detail`.

### 3.6 `MORNING_BRIEF_REFRESH`

| handler_key | Handles |
|---|---|
| `MORNING_BRIEF_REFRESH` | Daily request to rebuild SAPI's Morning Brief cache with fresh recency (SAPI system-design §6.9) |

Same shape as `HK_STOCK_LIST_SYNC` (§3.2–§3.5): the same `init()` check, then `execute()` calls `POST /v1/admin/morning-brief-refresh` on SAPI (api.md §3.5) — a synchronous call that returns once the new cache version is written — and returns normally on `200`; a `503`, timeout, or connection failure raises and the execution is marked `FAILED`. `complete_with_success()` is a no-op; `complete_with_error()` logs CRITICAL as in §3.5.

---

## 4. Source API

### 4.1 `data_sources` Table

Stores configuration for all news sources. Owned and managed exclusively by Admin Service. SAPI is the sole read-only consumer via `GET /sources`.

| Field | Type | Description |
|---|---|---|
| `source_id` | UUID | Primary key |
| `source_name` | VARCHAR | Canonical source identifier, e.g. `HKEX`, `MINGPAO`; unique |
| `authority_weight` | FLOAT | Source authority score used by SAPI Rule Score; per-source value |
| `is_active` | BOOLEAN | Whether this source is currently enabled |
| `created_at` | TIMESTAMPTZ | Record creation time UTC |
| `updated_at` | TIMESTAMPTZ | Last updated time UTC |

> Crawl logic (URL patterns, selectors, pagination) and crawl behaviour parameters (concurrency, request interval) are owned exclusively by SADI. They are not stored in `data_sources`.

**MVP seed data:**

| source_name | authority_weight | is_active |
|---|---|---|
| `HKEX` | 9.0 | true |
| `MINGPAO` | 6.0 | true |
| `AASTOCKS` | 6.0 | true |
| `YAHOO_HK` | 6.0 | true |

> Initial `authority_weight` values follow P1=9.0, P2=6.0 groupings. To be validated against real data in Week 3-4 (PRD OQ-2).
>
> **2026-08-31 revision:** `MINGPAO` moved P1 (9.0) → P2 (6.0), ahead of the
> Week 3-4 validation, based on SADI local testing that day (see
> `stock-assistant-data-ingestion/progress.md`, 2026-08-31 entries). Cloudflare
> blocks full-article fetch on the test network; `MingPaoCrawler` now sources
> its body from the RSS `<description>` field instead — a ~150-250 char
> lead-paragraph teaser, versus full article text for HKEX, AAStocks, and
> Yahoo HK. HKEX's and Yahoo HK's own issues found the same day (a browser
> navigation timeout and a fingerprinted default User-Agent, respectively)
> were operational and are now fixed with no lasting effect on content depth,
> so neither changed weight. This was one day of testing from a single dev
> network, not the deployment target — revisit upward if Ming Pao's block
> turns out to be network-specific once running from the real server.

### 4.2 `GET /sources`

Returns all `is_active = true` source records. Consumed by SAPI for `authority_weight` lookup. Full API contract defined in API specification document.

### 4.3 Consumer Caching

| Consumer | Fields used | Redis key | Fallback |
|---|---|---|---|
| SAPI | `source_name`, `authority_weight` | `source:config` (Hash keyed by `source_name`) | Use default weights P1=9, P2=6; log warning |

---

## 5. Redis Stream Signal Specification

Admin Service consumes one Redis Stream produced by SADI, used by CrawlHandler `execute()` to detect crawl completion.

| Stream | Producer | Consumer Group | Message Fields | Role |
|---|---|---|---|---|
| `stream:crawl_completed` | SADI | `admin-scheduler` | `execution_id`, `status` (SUCCESS / FAILED), `error_detail` | CrawlHandler awaits message matching `context.execution_id` to resolve `execute()` |

**Consumption mechanism:** one crawl-completed consumer reads the stream with `XREADGROUP COUNT+BLOCK` as the group's only consumer. Each running CrawlHandler `execute()` registers a wait for its `execution_id` before calling SADI (§2.3). The consumer completes the matching wait with the message's `status` and `error_detail`, then ACKs the message.

A message whose `execution_id` has no wait is ACKed with a warning: its execution already timed out, or a restart marked it `INTERRUPTED` before SADI finished, so no handler will ever want it. A message read but not ACKed (it couldn't be processed, or the consumer stopped in between) is reclaimed after `STREAM_CLAIM_TIMEOUT_MS` and processed again.

**Retry and Dead Letter:**

| Condition | Action |
|---|---|
| `delivery_count < CRAWL_STREAM_MAX_RETRY` | Reclaim and process it again |
| `delivery_count >= CRAWL_STREAM_MAX_RETRY` | Write to `stream:crawl_completed_dead_letter`; ACK original message; log CRITICAL |

Dead Letter message fields: `execution_id`, `error_detail`, `delivery_count`, `failed_at`.

> In MVP, Dead Letter Stream serves as a monitoring indicator only — no automated reprocessing. Manual intervention required.

---

## 6. API

### 6.1 Endpoints (MVP)

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Service health check |
| GET | `/sources` | Return all active source records; full API contract in API specification document |

### 6.2 `GET /health` Response

| Field | Values | Description |
|---|---|---|
| `status` | healthy / degraded / unhealthy | Overall service status |
| `database` | ok / error | PostgreSQL connectivity |
| `redis` | ok / error | Redis connectivity |
| `scheduler` | ok / error | Scheduler main loop Task status |

HTTP response codes:
- All healthy → `200 healthy`
- Any component degraded → `200 degraded`
- Database or Redis unreachable → `503 unhealthy`

---

## 7. Deployment

### 7.1 Tech Stack

| Component | Choice | Rationale |
|---|---|---|
| Runtime | Java 21 | LTS release; virtual threads available if needed post-MVP |
| Framework | Spring Boot 3 | Native async support via `@Async`; integrates with JPA and Redis |
| Async execution | `@Async` + `ThreadPoolTaskExecutor` | Sufficient for low-concurrency scheduler dispatch; compatible with Spring Data JPA |
| DB client | Spring Data JPA | Standard ORM for Spring Boot; straightforward entity mapping |
| Redis client | Lettuce (via Spring Data Redis) | Default Spring Data Redis client; `RedisTemplate` for stream operations |
| DB migration | Flyway | Standard migration tool for Spring Boot |
| Containerisation | Docker | Independent deployment; docker-compose for local development |

### 7.2 Container Configuration

| Service | Image | Notes |
|---|---|---|
| admin | eclipse-temurin:21-jre-alpine (custom build) | Main Admin Service; includes Scheduler Framework, CrawlHandler, Source API |
| postgres | postgres:16-alpine | Shared with SADI and SAPI; persistent volume mounted |
| redis | redis:7-alpine | Shared with SADI and SAPI |

### 7.3 Environment Variables

| Variable | Default | Description |
|---|---|---|
| `SPRING_DATASOURCE_URL` | — | PostgreSQL JDBC connection string; required |
| `SPRING_DATASOURCE_USERNAME` | — | PostgreSQL username; required |
| `SPRING_DATASOURCE_PASSWORD` | — | PostgreSQL password; required |
| `SPRING_DATA_REDIS_URL` | — | Redis connection string; required |
| `SADI_API_URL` | — | SADI service API endpoint; required |
| `SAPI_API_URL` | — | SAPI service API endpoint; required for `HK_STOCK_LIST_SYNC` and `MORNING_BRIEF_REFRESH` |
| `HTTP_TIMEOUT_S` | 120 | Timeout of each call to SADI and SAPI (seconds) |
| `DEFAULT_EXECUTION_TIMEOUT_S` | 1800 | Global job execution timeout (seconds) |
| `SCHEDULER_LOOP_INTERVAL_S` | 60 | Scheduler main loop wake interval (seconds) |
| `MAX_CONCURRENT_DISPATCHES` | 10 | Thread count of the dispatch executor and of the job executor |
| `STREAM_CLAIM_TIMEOUT_MS` | 30000 | Pending message idle time before the consumer reclaims it (ms) |
| `CRAWL_STREAM_MAX_RETRY` | 3 | Max delivery attempts for `stream:crawl_completed` before Dead Letter |

### 7.4 Project Structure

See implementation.md §2.

---

## 8. Open Questions

| # | Question | Impact | Target |
|---|---|---|---|
| Q-1 | Validate `DEFAULT_EXECUTION_TIMEOUT_S = 1800s` against real crawl + pipeline completion time | Timeout calibration | Week 1 |
| Q-2 | ~~`POST /crawl` and `GET /sources` full API contracts defined in API specification document~~ | ~~CrawlHandler implementation~~ | ✅ **Resolved** — see API Specification v0.2 |
| Q-3 | ~~`crawl_config` JSONB schema: define structure for CSS selectors, custom headers, and other source-specific crawl parameters~~ | ~~SADI crawl accuracy~~ | ✅ **Resolved** — `crawl_config` abolished; crawl logic owned exclusively by SADI codebase |
| Q-4 | Validate `authority_weight` initial values (P1=9.0, P2=6.0) against real data; per-source fine-tuning post-validation | SAPI Rule Score calibration | Week 3-4 |

---

*— End of Document | Admin TAD v0.2 | Work in progress —*