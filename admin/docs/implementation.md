# Admin — Implementation Guide

| Field | Detail |
|---|---|
| Service | MWP Admin Service (Admin) |
| Document Version | v0.1 |
| Status | DRAFT — sections marked **Pending** wait on a design decision |
| Reference system-design doc | `admin/docs/system-design.md` |
| Reference API | `docs/api.md` §4 |

---

## Table of Contents

1. [Development Environment Setup](#1-development-environment-setup)
2. [Project Structure](#2-project-structure)
3. [Data Models — `entity/`](#3-data-models--entity)
4. [Configuration — `config/`](#4-configuration--config)
5. [Database Schema — Flyway](#5-database-schema--flyway)
6. [Repositories — `repository/`](#6-repositories--repository)
7. [Clients — `client/`](#7-clients--client)
8. [Redis Stream Consumer — `stream/`](#8-redis-stream-consumer--stream)
9. [Scheduler Framework — `scheduler/`](#9-scheduler-framework--scheduler)
10. [Handlers — `handlers/`](#10-handlers--handlers)
11. [API Layer — `api/`](#11-api-layer--api)
12. [Entry Point and Deployment](#12-entry-point-and-deployment)

---

## 1. Development Environment Setup

**Prerequisites:** JDK 21, Maven 3.9+, Docker (for the shared Postgres and Redis).

```bash
# 1. Navigate to the service directory
cd admin

# 2. Start local dependencies from the repository root's docker-compose.yml (shared with SADI and SAPI)
(cd .. && docker compose up -d postgres redis)

# 3. Admin uses its own `admin` database on the same instance, so its flyway_schema_history
#    never collides with SADI's or SAPI's migration tables. Create it once:
(cd .. && docker compose exec postgres createdb -U postgres admin)

# 4. Start the service — Flyway applies pending migrations (§5) on startup
SPRING_DATASOURCE_URL=jdbc:postgresql://localhost:5432/admin \
SPRING_DATASOURCE_USERNAME=postgres \
SPRING_DATASOURCE_PASSWORD=password \
SPRING_DATA_REDIS_URL=redis://localhost:6379/0 \
SADI_API_URL=http://localhost:8000 \
SAPI_API_URL=http://localhost:8001 \
mvn spring-boot:run

# 5. Verify
curl http://localhost:8080/v1/health
```

Admin listens on port 8080, the default SAPI's `MWP_ADMIN_API_URL` already expects (SAPI implementation.md §4.1).

**Pending — Java test conventions:** the unit and integration test commands and their layout.

---

## 2. Project Structure

**Pending — how handlers are loaded:** the tree follows `admin/docs/system-design.md` §7.4 except for the handler class names and where they are registered, which depend on how handlers are loaded.

---

## 3. Data Models — `entity/`

JPA entities, one per table in §5. Column names are snake_case in the DB and camelCase in Java (Spring Boot's default physical naming strategy maps between them).

### 3.1 `DataSource`

```java
@Entity
@Table(name = "data_sources")
public class DataSource {

    @Id
    private UUID sourceId;

    @Column(nullable = false, unique = true)
    private String sourceName;

    @Column(nullable = false)
    private double authorityWeight;

    @Column(nullable = false)
    private boolean isActive;

    @Column(nullable = false, insertable = false, updatable = false)
    private OffsetDateTime createdAt;

    @Column(nullable = false, insertable = false)
    private OffsetDateTime updatedAt;

    // getters only: Admin never writes data_sources at runtime (operators edit it directly)
}
```

### 3.2 `ScheduledJob`, `ScheduledTrigger`, `JobExecution`

**Pending — how triggers are claimed for dispatch, and whether `ONE_TIME` jobs stay:** the trigger status enum and the job type enum depend on both.

---

## 4. Configuration — `config/`

### 4.1 `application.yml`

```yaml
server:
  port: 8080

spring:
  datasource:
    url: ${SPRING_DATASOURCE_URL}
    username: ${SPRING_DATASOURCE_USERNAME}
    password: ${SPRING_DATASOURCE_PASSWORD}
  data:
    redis:
      url: ${SPRING_DATA_REDIS_URL}
  jpa:
    hibernate:
      ddl-auto: validate          # Flyway owns the schema (§5)
    open-in-view: false
  jackson:
    property-naming-strategy: SNAKE_CASE   # every api.md field is snake_case
    default-property-inclusion: non_null   # optional fields (e.g. POST /v1/crawl's from/to) are omitted, not null
```

### 4.2 `AdminProperties`

**Pending — how the execution timeout uses executor threads:** the `@ConfigurationProperties` class binding `admin/docs/system-design.md` §7.3's scheduler variables; its executor fields depend on how execution timeouts hold threads.

---

## 5. Database Schema — Flyway

`src/main/resources/db/migration/V1__create_tables.sql` creates all four tables and their seed data.

### 5.1 `data_sources`

```sql
CREATE TABLE data_sources (
    source_id        UUID             PRIMARY KEY DEFAULT gen_random_uuid(),
    source_name      VARCHAR          NOT NULL UNIQUE,
    authority_weight DOUBLE PRECISION NOT NULL,
    is_active        BOOLEAN          NOT NULL DEFAULT true,
    created_at       TIMESTAMPTZ      NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ      NOT NULL DEFAULT now()
);

INSERT INTO data_sources (source_name, authority_weight) VALUES
    ('HKEX',     9.0),
    ('MINGPAO',  6.0),
    ('AASTOCKS', 6.0),
    ('YAHOO_HK', 6.0);
```

### 5.2 `scheduled_jobs`, `scheduled_triggers`, `job_executions`

**Pending — the job seed schedule, trigger claiming and `ONE_TIME` jobs:** columns, enums, indexes and the job seed rows.

---

## 6. Repositories — `repository/`

```java
public interface DataSourceRepository extends JpaRepository<DataSource, UUID> {
    List<DataSource> findByIsActiveTrue();
}
```

**Pending — trigger claiming:** the scheduler repositories, whose trigger-claim query depends on how triggers are claimed.

---

## 7. Clients — `client/`

Request and response bodies are Java records, serialized by the snake_case Jackson setting (§4.1); field meanings are in `docs/api.md`.

### 7.1 `SadiClient` — `POST /v1/crawl` (api.md §2.3)

```java
public record CrawlRequest(
    UUID executionId,
    String sourceName,
    OffsetDateTime from,   // HKEX only; null (omitted) for other sources
    OffsetDateTime to      // HKEX only; null (omitted) for other sources
) {}

public record CrawlAcceptedResponse(UUID executionId, String status) {}

public class SadiClient {
    /** Ask SADI to start a crawl; completion arrives later on stream:crawl_completed (§8). */
    public CrawlAcceptedResponse startCrawl(CrawlRequest request);
}
```

### 7.2 `SapiClient` — `POST /v1/admin/*` (api.md §3.4, §3.5)

```java
public record HkStockListSyncResponse(String status, int entriesLoaded) {}

public record MorningBriefRefreshResponse(String status, long cacheVersion) {}

public class SapiClient {
    /** Refresh SAPI's HK Stock List; returns once the new list is loaded. */
    public HkStockListSyncResponse syncHkStockList();

    /** Rebuild SAPI's Morning Brief cache; returns once the new version is written. */
    public MorningBriefRefreshResponse refreshMorningBrief();
}
```

**Pending — Java error conventions:** the HTTP client's timeout setting and how a non-2xx response, a timeout or a connection failure becomes the exception the handler raises.

---

## 8. Redis Stream Consumer — `stream/`

**Pending — how crawl-completed messages reach the waiting handler, and what happens to one no handler waits for:** the `CrawlCompletedConsumer`, its reclaim and dead-letter path.

---

## 9. Scheduler Framework — `scheduler/`

**Pending — handler loading, trigger claiming, executor threads, `ONE_TIME` jobs and what starts the daily trigger generation:** `TriggerGenerator`, `SchedulerLoop`, `JobExecutor`, `JobHandler` and `JobContext`.

---

## 10. Handlers — `handlers/`

**Pending — how handlers are loaded:** the crawl, HK Stock List sync and Morning Brief refresh handlers.

---

## 11. API Layer — `api/`

### 11.1 `GET /v1/sources` (api.md §4.3)

```java
public record SourceResponse(
    UUID sourceId,
    String sourceName,
    double authorityWeight,
    boolean isActive,
    OffsetDateTime updatedAt
) {
    static SourceResponse from(DataSource source) { ... }
}

public record SourcesResponse(List<SourceResponse> sources) {}

@RestController
public class SourcesController {
    @GetMapping("/v1/sources")
    public SourcesResponse getSources() {
        return new SourcesResponse(
            dataSourceRepository.findByIsActiveTrue().stream().map(SourceResponse::from).toList());
    }
}
```

### 11.2 `GET /v1/health` (api.md §4.2)

```java
public record HealthResponse(String status, String database, String redis, String scheduler) {}
```

**Pending — the scheduler's design (§9):** how the `scheduler` component reports `ok`/`error`, which depends on the main loop's design (§9).

### 11.3 Error Responses

**Pending — Java error conventions:** the `@RestControllerAdvice` mapping exceptions to api.md §1's error body, including `COMMON-5001` for an unreachable database.

---

## 12. Entry Point and Deployment

**Pending — the scheduler's design (§9):** `AdminApplication`, the Dockerfile, the `admin` service in the root `docker-compose.yml`, and replacing the VM crontab's scheduled jobs (`stock-assistant-pipeline-intelligence/scripts/deploy/crontab.txt`) with Admin's.
