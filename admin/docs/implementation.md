# Admin — Implementation Guide

| Field | Detail |
|---|---|
| Service | MWP Admin Service (Admin) |
| Document Version | v0.1 |
| Status | DRAFT |
| Reference system-design doc | `admin/docs/system-design.md` |
| Reference API | `docs/api.md` §4 |

This guide says how Admin is built: which classes exist, what each is responsible for, and how the flows run. The behaviour itself — schemas, state flows, rationale — is in the system-design doc, referenced as design §X.

---

## Table of Contents

1. [Development Environment Setup](#1-development-environment-setup)
2. [Project Structure](#2-project-structure)
3. [Data Models — `entity/`, `model/`](#3-data-models--entity-model)
4. [Configuration — `config/`](#4-configuration--config)
5. [Database Schema — Flyway](#5-database-schema--flyway)
6. [Repositories — `repository/`](#6-repositories--repository)
7. [Clients — `client/`](#7-clients--client)
8. [Crawl-Completed Consumer — `stream/`](#8-crawl-completed-consumer--stream)
9. [Scheduler Framework — `scheduler/`](#9-scheduler-framework--scheduler)
10. [Handlers — `handlers/`](#10-handlers--handlers)
11. [API Layer and Errors — `api/`, `common/`](#11-api-layer-and-errors--api-common)
12. [Entry Point and Deployment](#12-entry-point-and-deployment)

---

## 1. Development Environment Setup

### Tooling

Maven, Spring Boot 3.5 (Java 21); the jar is built as `target/admin.jar`.

- Spring Web, Data JPA, Data Redis (Lettuce), Validation; Flyway; PostgreSQL driver
- JUnit 5, Mockito, AssertJ (`spring-boot-starter-test`) — unit tests
- Testcontainers (Postgres, and `redis:7-alpine`) — integration tests, tagged `live` and excluded from a plain `mvn test`; the `live` Maven profile runs them
- JaCoCo — unit-test coverage report
- Checkstyle with the bundled `google_checks.xml` (Google Java Style), run on every build; any violation fails it

### Test layout

`src/test/java` mirrors `src/main/java` (`scheduler/TriggerGenerator` → `scheduler/TriggerGeneratorTest`). One test method per case of the method under test, named `{method}_{case}`; the success path is `{method}_success`.

### Steps

```bash
cd admin

# Shared Postgres and Redis from the repository root's docker-compose.yml
(cd .. && docker compose up -d postgres redis)

# Admin's own `admin` database (created by Postgres's init script on a fresh volume, §12.3)
(cd .. && docker compose exec postgres createdb -U postgres admin)

# Start — Flyway applies the migrations (§5) on startup; env vars: design §7.3
SPRING_DATASOURCE_URL=jdbc:postgresql://localhost:5432/admin \
SPRING_DATASOURCE_USERNAME=postgres SPRING_DATASOURCE_PASSWORD=password \
SPRING_DATA_REDIS_URL=redis://localhost:6379/0 \
SADI_API_URL=http://localhost:8000 SAPI_API_URL=http://localhost:8001 \
mvn spring-boot:run

curl http://localhost:8080/v1/health
```

```bash
mvn test                  # unit tests
mvn test -Plive           # unit + live integration tests (needs Docker)
mvn test jacoco:report    # coverage report in target/site/jacoco/
mvn checkstyle:check      # style only
```

Admin listens on 8080, the address SAPI's `MWP_ADMIN_API_URL` already expects. Its Redis database is 0, where SADI publishes `stream:crawl_completed`.

---

## 2. Project Structure

```
admin/
├── pom.xml
├── Dockerfile
├── scripts/deploy/init-admin-db.sql      # creates the admin database on a fresh Postgres volume
├── src/main/java/com/mwp/admin/
│   ├── AdminApplication.java
│   ├── common/        # error codes, error types/categories, AdminException + subclasses, RestClientErrors
│   ├── config/        # AdminProperties, AppConfig (executors, RestClients)
│   ├── entity/        # SourceConfig, ScheduledJob, ScheduledTrigger, JobExecution + their enums
│   ├── model/         # CrawlParams, CrawlCompletion, CrawlStatus
│   ├── repository/    # Spring Data JPA repositories
│   ├── client/        # SadiClient, SapiClient
│   ├── stream/        # CrawlCompletedConsumer
│   ├── scheduler/     # JobHandler, JobContext, TriggerGenerator, SchedulerLoop, JobExecutor, ExecutionRecorder
│   ├── handlers/      # RunningJobGuard, CrawlHandler, HkStockListSyncHandler, MorningBriefRefreshHandler
│   └── api/           # HealthController, SourcesController, ErrorHandlers
├── src/main/resources/
│   ├── application.yml
│   └── db/migration/V1__create_tables.sql
└── src/test/java/com/mwp/admin/          # mirrors src/main/java
```

---

## 3. Data Models — `entity/`, `model/`

### 3.1 JPA Entities

One entity per table (§5), fields named after the columns in camelCase. Enum columns are stored as their names.

| Entity | Table | Notes |
|---|---|---|
| `SourceConfig` | `data_sources` | Read-only in Admin: operators edit the table directly |
| `ScheduledJob` | `scheduled_jobs` | `jobParams` is a JSON map; `intervalUnit` is `IntervalUnit`; `executionTimeoutS` null means the default |
| `ScheduledTrigger` | `scheduled_triggers` | `status` is `TriggerStatus`; a factory for a new `PENDING` trigger |
| `JobExecution` | `job_executions` | `status` is `ExecutionStatus`; a factory for a new `RUNNING` execution |

Enums: `IntervalUnit` (`MINUTE`/`HOUR`/`DAY`, converts an interval value to a `Duration`), `TriggerStatus` and `ExecutionStatus` (values: design §1.2). IDs of new triggers and executions are generated in Java, so an execution's ID is known before SADI is called.

### 3.2 Handler Models

| Type | Fields | Purpose |
|---|---|---|
| `CrawlParams` | `sourceName` | `CRAWL`'s `job_params`, converted from the job's JSON map |
| `CrawlCompletion` | `executionId`, `status` (`CrawlStatus`: `SUCCESS`/`FAILED`), `errorDetail` (absent on `SUCCESS`) | One `stream:crawl_completed` message; building it from the message fields raises a parse error when `execution_id` or `status` is missing or invalid |

---

## 4. Configuration — `config/`

### 4.1 `application.yml`

- Port 8080; datasource and Redis from the `SPRING_*` env vars (design §7.3)
- Hibernate `ddl-auto: validate` — Flyway owns the schema
- Jackson: snake_case property names (every api.md field is snake_case); null fields omitted (so `POST /v1/crawl`'s `from`/`to` are left out for non-HKEX sources); a response missing a field fails to deserialize instead of becoming null
- Structured logging: one JSON object per line, including SLF4J key-value pairs
- The `admin.*` properties below, each from its env var with design §7.3's default

### 4.2 `AdminProperties`

A validated `@ConfigurationProperties` record on `admin.*`: SADI and SAPI base URLs (without `/v1`, the clients add it), `httpTimeoutS`, `defaultExecutionTimeoutS`, `schedulerLoopIntervalS`, `maxConcurrentDispatches`, `streamClaimTimeoutMs`, `crawlStreamMaxRetry`, and `consumerName` (from `HOSTNAME`, fallback `admin-1`). URLs must be non-blank, numbers positive.

### 4.3 `AppConfig`

- **Two executors** (design §1.4), each with `maxConcurrentDispatches` threads and no queue: `dispatchExecutor` runs dispatches, `jobExecutor` runs `execute()`. The main loop never submits more than there are free threads, so a rejection means a bug rather than a backlog.
- **Two RestClients**, SADI and SAPI, each built from Spring Boot's `RestClient.Builder` (so they use §4.1's JSON settings) on the JDK `HttpClient`, with connect and read timeouts of `httpTimeoutS`. The JDK client's blocking call ends when its thread is interrupted, which is what lets a cancelled `execute()` return (design §1.5).

---

## 5. Database Schema — Flyway

One migration, `V1__create_tables.sql`, creates the four tables of design §1.2 and §4.1 and inserts their seed data (the seed tables there).

| Table | Beyond the design's columns |
|---|---|
| `data_sources` | `source_name` unique; ID, `is_active`, timestamps defaulted by the DB, so the seed rows give only name and weight |
| `scheduled_jobs` | `job_name` unique; `job_params` defaults to `{}`; `interval_value > 0` check |
| `job_executions` | FK to `scheduled_jobs`; index on `(job_id, status)` for the running-execution check |
| `scheduled_triggers` | FKs to `scheduled_jobs` and `job_executions`; index on `(status, scheduled_time)` for claiming, and on `(job_id, scheduled_time)` for generation |

Enum columns are `VARCHAR`, matching SADI and SAPI; every table has `created_at`/`updated_at` defaulting to `now()`.

---

## 6. Repositories — `repository/`

Repositories read and write what their arguments say; which status moves where is the caller's decision (§9, §10). Every update also sets `updated_at`.

| Repository | Method | Does |
|---|---|---|
| `SourceConfigRepository` | `findByIsActiveTrue()` | Active sources |
| `ScheduledJobRepository` | `findByIsActiveTrue()` | Active jobs |
| | `findByHandlerKeyAndSourceName(key, source)` | Jobs of a handler whose `job_params.source_name` matches (the HKEX crawl jobs) |
| `ScheduledTriggerRepository` | `existsByJobIdAndScheduledTime(job, time)` | Whether the job already has a trigger at that time |
| | `claim(from, to, now, limit)` | One statement: up to `limit` triggers in `from` due by `now`, oldest first, skipping rows another transaction holds, moved to `to` and returned |
| | `updateStatusScheduledBy(fromStatuses, to, before)` | Move every trigger in `fromStatuses` scheduled by `before` |
| | `updateStatus(trigger, status, execution)` | One trigger's status and execution ID; joins the caller's transaction |
| `JobExecutionRepository` | `existsByJobIdAndStatus(job, status)` | Whether the job has an execution in that status |
| | `findLatestStartTime(jobs, status)` | Latest `start_time` among those jobs' executions in that status |
| | `updateStatus(from, to)` | Move every execution in `from` |
| | `finish(execution, status, errorDetail, completedAt)` | Write an execution's terminal state |

---

## 7. Clients — `client/`

Request and response bodies are records matching api.md's fields.

### 7.1 Error Translation — `RestClientErrors`

Every client call runs through one helper that names the upstream and its error category, and turns a failure into Admin's errors (§11.2):

| Failure | Raised as |
|---|---|
| Error status, timeout, connection failure | `ServiceUnavailableException.upstreamUnavailable` (`COMMON-5002`, logged at WARN) |
| Body not readable into the expected record | `ParseException` (`COMMON-6000`) |

### 7.2 `SadiClient` and `SapiClient`

| Method | Calls | Returns |
|---|---|---|
| `SadiClient.startCrawl(request)` | `POST /v1/crawl` (api.md §2.3) — `execution_id`, `source_name`, and `from`/`to` for HKEX only | `execution_id`, `status` |
| `SapiClient.syncHkStockList()` | `POST /v1/admin/hk-stock-list-sync` (api.md §3.4) | `entries_loaded` |
| `SapiClient.refreshMorningBrief()` | `POST /v1/admin/morning-brief-refresh` (api.md §3.5) | `cache_version` |

---

## 8. Crawl-Completed Consumer — `stream/`

Behaviour: design §5. `CrawlCompletedConsumer` owns one thread, started and stopped with the application, reading `stream:crawl_completed` as `consumerName` in the `admin-scheduler` group. It keeps a map of waits: `execution_id` → a future the waiting `CrawlHandler` blocks on.

**API for handlers:** `register(executionId)` returns the wait (called before SADI is asked to crawl); `unregister(executionId)` drops it.

```
loop while running:
    try:
        create group admin-scheduler at $ with MKSTREAM, until it succeeds once (BUSYGROUP = exists)
        reclaim()
        read up to 10 new messages, blocking up to 5 s; process() each
    on error (e.g. Redis unreachable): log, wait 1 s, continue

reclaim():
    for each pending entry idle >= streamClaimTimeoutMs:
        if delivery count >= crawlStreamMaxRetry: dead_letter(entry)
        else: claim it and process() it

process(message):
    completion = CrawlCompletion from the message fields     # parse error → log, leave unACKed
    wait = remove the wait for completion.executionId
    if no wait: log warning "no crawl is waiting for this execution"
    else: complete the wait with completion
    ACK

dead_letter(entry):
    add execution_id and error_detail (when present), delivery_count, failed_at to
        stream:crawl_completed_dead_letter
    ACK the original; log ERROR "message dead-lettered"
```

Starting the group at `$` is enough: Admin only waits for crawls it starts after the group exists. The 5 s read block also sets how often reclaim runs.

---

## 9. Scheduler Framework — `scheduler/`

Behaviour and responsibilities: design §1.3–§1.7.

### 9.1 `JobHandler` and `JobContext`

`JobHandler` is design §1.5's contract as a Java interface, plus `handlerKey()`, the `handler_key` a handler serves. `completeWithError()` receives the execution's `error_detail` text.

`JobContext` carries `jobId`, `triggerId`, `jobParams` (each handler converts the map into its own record, e.g. `CrawlParams`), and `executionId` and `startTime`, set by `JobExecutor` once `init()` allows the execution.

### 9.2 `TriggerGenerator`

```
trigger_times(job, day):                       # UTC
    t = day at job.start_time
    while t is still on day: yield t; t += job's interval

generate(day):
    for each active job, for each t in trigger_times(job, day):
        insert a PENDING trigger at t unless the job already has one at t

previous_trigger_time(jobs, before):          # used by CrawlHandler's HKEX window (§10.2)
    latest t < before among trigger_times(job, d) for each job, d in {before's day - 1, before's day}
```

### 9.3 `SchedulerLoop`

Started with the application. The startup sequence runs before the application finishes starting, so a failure there — a missing handler, an unreachable DB — stops the startup.

```
start():
    job_executor.check_handlers(active jobs)         # error when a handler_key has no handler
    executions RUNNING → INTERRUPTED
    generate(today)
    triggers PENDING or DISPATCHED scheduled by now → MISSED
    last_generated_day = today
    start the loop thread

loop:
    sleep schedulerLoopIntervalS
    try: run_once()
    on error (e.g. DB unreachable): log; the next iteration retries

run_once():
    if today > last_generated_day: generate(today); last_generated_day = today
    free = free dispatch slots                        # a semaphore of maxConcurrentDispatches permits
    for trigger in claim(PENDING → DISPATCHED, due by now, limit free):
        take a slot; submit dispatch(trigger) to dispatchExecutor; the slot is released when it ends
```

Only the loop thread takes slots, so the free count can't shrink between reading it and claiming. `isHealthy()` — the loop thread is alive — is `GET /v1/health`'s `scheduler` component.

### 9.4 `JobExecutor` and `ExecutionRecorder`

`JobExecutor` holds every `JobHandler` bean in a map by `handlerKey()`, and runs design §1.6's flow:

```
dispatch(trigger):
    job = the trigger's job; handler = handlers[job.handler_key]
    context = JobContext(job, trigger)
    try: proceed = handler.init(context)
    on error: log; return                             # no execution; the trigger stays DISPATCHED
    if not proceed: trigger → SKIPPED; return

    execution = execution_recorder.start(trigger)    # RUNNING + trigger FIRED, one transaction
    context.start_execution(execution.id, trigger.scheduled_time)

    work = submit handler.execute(context) to jobExecutor
    wait for work up to the job's execution_timeout_s (or the default):
        finished       → error_detail = none
        timed out      → cancel work (interrupts it); error_detail = "execution timeout"
        raised         → error_detail = the error's dev message (or its text)
        interrupted    → cancel work; return          # shutdown: next startup marks it INTERRUPTED

    if no error_detail: finish SUCCESS; handler.complete_with_success(context)
    else:               finish FAILED;  handler.complete_with_error(context, error_detail)
    # an error from complete_* is logged and swallowed: the terminal state is already committed
```

`ExecutionRecorder` owns the two execution state changes: `start(trigger)` writes the `RUNNING` execution (start time = the trigger's scheduled time) and marks the trigger `FIRED` with its ID in one transaction; `finish(execution, status, errorDetail)` writes the terminal state with `completed_at` = now.

---

## 10. Handlers — `handlers/`

Each handler is a Spring component implementing `JobHandler`. Behaviour: design §2 and §3.

### 10.1 `RunningJobGuard`

Every handler's `init()` delegates to it (design §2.2):

```
proceed_or_retry_later(context):
    if the job has no RUNNING execution: return true
    insert a PENDING trigger for the job at now + 5 min; log; return false
```

### 10.2 `CrawlHandler` — `CRAWL`

```
execute(context):
    params = CrawlParams from context.job_params
    if params.source_name == HKEX:
        request = (execution_id, HKEX, from = window_from(context), to = context.start_time)
    else:
        request = (execution_id, source_name)
    wait = consumer.register(execution_id)
    try:
        sadi_client.start_crawl(request)
        completion = block on wait                   # ends when the framework cancels execute()
        if completion.status == FAILED: raise upstream-unavailable with completion.error_detail
    finally:
        consumer.unregister(execution_id)

window_from(context):                               # design §2.3
    hkex_jobs = CRAWL jobs with source_name HKEX
    latest start_time of their SUCCESS executions
    otherwise previous_trigger_time(active hkex_jobs, context.start_time)
```

`completeWithSuccess()` does nothing; `completeWithError()` logs ERROR `"Crawl: job failed"` with `job_id`, `execution_id`, `source_name`, `error_detail`.

### 10.3 `HkStockListSyncHandler`, `MorningBriefRefreshHandler`

Same shape as each other: `init()` through `RunningJobGuard`; `execute()` calls one `SapiClient` method (§7.2) and logs its result (`"HK Stock List sync: done"` with `entries_loaded`, `"Morning Brief refresh: done"` with `cache_version`); `completeWithError()` logs ERROR `"... : job failed"` with `job_id`, `execution_id`, `error_detail`. A failed call raises from the client (§7.1), so the framework marks the execution `FAILED`.

---

## 11. API Layer and Errors — `api/`, `common/`

### 11.1 Endpoints

- **`GET /v1/sources`** (api.md §4.3) — `SourcesController` maps each active `SourceConfig` to the response record's fields.
- **`GET /v1/health`** (api.md §4.2) — `HealthController` checks the DB (`SELECT 1`), Redis (`PING`) and `SchedulerLoop.isHealthy()`. DB or Redis down → `503 unhealthy`; only the scheduler down → `200 degraded`; otherwise `200 healthy`. Statuses are enums serialized in lower case.

### 11.2 Error Classes

Mirrors SAPI's error model. Every Admin error extends `AdminException`, which carries an error type, error code, public message, category (the part of Admin it came from) and log level; its Java message is the dev message, which is logged and never returned. Each class sets defaults; a raise site gives the dev message and category.

| Class | Error code | Public message | Log level |
|---|---|---|---|
| `AdminException` | `COMMON-5000` | Internal server error | ERROR |
| `ServiceUnavailableException` | `COMMON-5001` | Service unavailable | ERROR |
| `ServiceUnavailableException.upstreamUnavailable(...)` | `COMMON-5002` | Service unavailable | WARN — an outside outage needs no code or config change |
| `ParseException` | `COMMON-6000` | Internal server error | ERROR |

Categories: `COMMON`, `CRAWL`, `CRAWL_STREAM`, `DB`, `SADI_CLIENT`, `SAPI_CLIENT`, `SCHEDULER`. Error codes are constants in `ErrorCodes`, never literals.

### 11.3 Error Responses — `ErrorHandlers`

One `@RestControllerAdvice` turns whatever an endpoint raises into api.md §1.1's body (`detail` is `{}`), logging the dev message at the listed level:

| Raised | HTTP | Error code | Log level |
|---|---|---|---|
| `AdminException` | 503 for `COMMON-5001`/`5002`, else 500 | its own | its own |
| DB unreachable (Spring's resource-failure / can't-open-transaction exceptions) | 503 | `COMMON-5001` | ERROR |
| Any other data-access exception | 500 | `COMMON-8000` | ERROR |
| No such path | 404 | `COMMON-4004` | INFO |
| Method not allowed | 405 | `COMMON-4005` | INFO |
| Anything else | 500 | `COMMON-5000` | ERROR |

---

## 12. Entry Point and Deployment

### 12.1 Startup and Shutdown

`AdminApplication` is a plain Spring Boot entry point that also scans for configuration properties. On startup Flyway migrates first, then `CrawlCompletedConsumer` starts before `SchedulerLoop`, so the consumer is reading before the first crawl registers a wait. On shutdown the loop stops first; executions still `RUNNING` are marked `INTERRUPTED` at the next startup.

### 12.2 Dockerfile

Two stages: build the jar with Maven on JDK 21 (dependencies resolved in their own layer, tests skipped), then run it on `eclipse-temurin:21-jre-alpine`, exposing 8080.

### 12.3 Root `docker-compose.yml`

An `admin` service next to `sadi` and `sapi`, following their conventions:

- built from `./admin`; fixed container name and hostname `admin` (one instance only — the scheduler and the consumer group assume it); `restart: unless-stopped`; the shared logging driver
- port `127.0.0.1:8080`
- env: datasource `jdbc:postgresql://postgres:5432/admin`, Redis `redis://redis:6379/0`, `SADI_API_URL=http://sadi:8000`, `SAPI_API_URL=http://sapi:8001`
- healthcheck on `GET /v1/health`; starts once Postgres and Redis are healthy
- `postgres` also mounts `admin/scripts/deploy/init-admin-db.sql` (creates the `admin` database on a fresh volume); `deploy.sh` creates it on an existing volume, as it does `sapi`

SAPI's `MWP_ADMIN_API_URL=http://admin:8080` is already set.

### 12.4 Replacing the VM Crontab

Once Admin runs on the VM, `stock-assistant-pipeline-intelligence/scripts/deploy/crontab.txt` keeps only the run sampler's lines: its crawl, sync and refresh lines are Admin's seed jobs, and `trigger_crawl.sh`'s HKEX window chaining is `CrawlHandler`'s window (§10.2).
