# Admin — Implementation Guide

| Field | Detail |
|---|---|
| Service | MWP Admin Service (Admin) |
| Document Version | v0.1 |
| Status | DRAFT |
| Reference system-design doc | `admin/docs/system-design.md` |
| Reference API | `docs/api.md` §4 |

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

Configured in `pom.xml` (parent `spring-boot-starter-parent` 3.5.x, Java 21, `<finalName>admin</finalName>` so the jar is `target/admin.jar`).

- `spring-boot-starter-web`, `-data-jpa`, `-data-redis` (Lettuce), `-validation`; `flyway-core` + `flyway-database-postgresql`; `postgresql` driver
- `spring-boot-starter-test` — JUnit 5, Mockito, AssertJ for unit tests
- Testcontainers (`postgresql`, plus a `GenericContainer` for `redis:7-alpine`) — the integration tests, tagged `@Tag("live")` and excluded from a plain `mvn test` by Surefire's `excludedGroups`; the `live` Maven profile runs them
- JaCoCo — coverage report for the unit tests
- Checkstyle (`maven-checkstyle-plugin`, the bundled `google_checks.xml`: Google Java Style) — bound to `validate`, so every build checks it; `violationSeverity` is `warning`, so any violation fails the build (`google_checks.xml` reports everything as a warning)

### Test layout

`src/test/java` mirrors `src/main/java`: the tests of `com.mwp.admin.scheduler.TriggerGenerator` are in `src/test/java/com/mwp/admin/scheduler/TriggerGeneratorTest.java`. One test method per case of the method under test, named `{method}_{case}` (the success path is `{method}_success`).

### Steps

```bash
# 1. Navigate to the service directory
cd admin

# 2. Start local dependencies from the repository root's docker-compose.yml (shared with SADI and SAPI)
(cd .. && docker compose up -d postgres redis)

# 3. Admin uses its own `admin` database on the same instance, so its flyway_schema_history
#    never collides with SADI's or SAPI's migration tables. Postgres's init script creates it on a
#    fresh volume (§12.3); on an older volume, create it once:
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

Admin listens on port 8080, the default SAPI's `MWP_ADMIN_API_URL` already expects (SAPI implementation.md §4.1). Its Redis database is 0, the one SADI publishes `stream:crawl_completed` to.

```bash
mvn test                      # unit tests
mvn test -Plive               # unit + live integration tests (needs Docker)
mvn test jacoco:report        # unit tests + coverage report in target/site/jacoco/
mvn checkstyle:check          # Google Java Style only
```

---

## 2. Project Structure

```
admin/
├── pom.xml
├── Dockerfile
├── scripts/deploy/
│   └── init-admin-db.sql                    # CREATE DATABASE admin on a fresh Postgres volume (§12.3)
├── src/main/java/com/mwp/admin/
│   ├── AdminApplication.java                # Spring Boot entry point (§12.1)
│   ├── common/
│   │   ├── ErrorCodes.java                  # error code constants (§11.3)
│   │   ├── ErrorType.java, ErrorCategory.java
│   │   ├── AdminException.java              # base exception, ServiceUnavailableException, ParseException
│   │   └── RestClientErrors.java            # translates RestClient failures (§7.1)
│   ├── config/
│   │   ├── AdminProperties.java             # @ConfigurationProperties (§4.2)
│   │   └── AppConfig.java                   # dispatch + job executors, RestClients (§4.3)
│   ├── entity/                              # SourceConfig, ScheduledJob, ScheduledTrigger, JobExecution + enums (§3.1)
│   ├── model/                               # CrawlParams, CrawlCompletion, CrawlStatus (§3.2)
│   ├── repository/                          # Spring Data JPA repositories (§6)
│   ├── client/
│   │   ├── SadiClient.java                  # POST /v1/crawl (§7.2)
│   │   └── SapiClient.java                  # POST /v1/admin/* (§7.3)
│   ├── stream/
│   │   └── CrawlCompletedConsumer.java      # stream:crawl_completed reader; waits per execution_id; reclaim; dead letter (§8)
│   ├── scheduler/
│   │   ├── JobHandler.java, JobContext.java # handler contract (§9.1)
│   │   ├── TriggerGenerator.java            # trigger calculation; daily generation (§9.2)
│   │   ├── SchedulerLoop.java               # startup recovery; main loop; trigger claiming (§9.3)
│   │   ├── JobExecutor.java                 # dispatch(); framework execution flow (§9.4)
│   │   └── ExecutionRecorder.java           # transactional execution/trigger state changes (§9.4)
│   ├── handlers/
│   │   ├── RunningJobGuard.java             # the init() check every handler shares (§10.1)
│   │   ├── CrawlHandler.java                # handler_key CRAWL (§10.2)
│   │   ├── HkStockListSyncHandler.java      # handler_key HK_STOCK_LIST_SYNC (§10.3)
│   │   └── MorningBriefRefreshHandler.java  # handler_key MORNING_BRIEF_REFRESH (§10.3)
│   └── api/
│       ├── HealthController.java            # GET /v1/health (§11.2)
│       ├── SourcesController.java           # GET /v1/sources (§11.1)
│       └── ErrorHandlers.java               # @RestControllerAdvice (§11.3)
├── src/main/resources/
│   ├── application.yml                      # §4.1
│   └── db/migration/V1__create_tables.sql   # §5
└── src/test/java/com/mwp/admin/             # mirrors src/main/java (§1)
```

---

## 3. Data Models — `entity/`, `model/`

### 3.1 JPA Entities

One entity per table in §5. Column names are snake_case in the DB and camelCase in Java (Spring Boot's default physical naming strategy maps between them). Enum columns are `VARCHAR` in the DB and `@Enumerated(EnumType.STRING)` in Java. Getters and the JPA no-arg constructor are omitted below.

```java
@Entity
@Table(name = "data_sources")
public class SourceConfig {
    @Id private UUID sourceId;
    private String sourceName;
    private double authorityWeight;
    private boolean isActive;
    @Column(insertable = false, updatable = false) private OffsetDateTime createdAt;
    @Column(insertable = false) private OffsetDateTime updatedAt;
    // getters only: Admin never writes data_sources at runtime (operators edit it directly)
}

public enum IntervalUnit {
    MINUTE, HOUR, DAY;

    /** The length of value units of this kind. */
    public Duration toDuration(int value) {
        return switch (this) {
            case MINUTE -> Duration.ofMinutes(value);
            case HOUR -> Duration.ofHours(value);
            case DAY -> Duration.ofDays(value);
        };
    }
}

@Entity
@Table(name = "scheduled_jobs")
public class ScheduledJob {
    @Id private UUID jobId;
    private String jobName;
    private String handlerKey;
    @JdbcTypeCode(SqlTypes.JSON) private Map<String, Object> jobParams;
    private LocalTime startTime;                 // UTC
    private int intervalValue;
    @Enumerated(EnumType.STRING) private IntervalUnit intervalUnit;
    private Integer executionTimeoutS;           // null: AdminProperties.defaultExecutionTimeoutS
    private boolean isActive;
    @Column(insertable = false, updatable = false) private OffsetDateTime createdAt;
    @Column(insertable = false) private OffsetDateTime updatedAt;
}

public enum TriggerStatus { PENDING, DISPATCHED, FIRED, SKIPPED, MISSED }

@Entity
@Table(name = "scheduled_triggers")
public class ScheduledTrigger {
    @Id private UUID triggerId;
    private UUID jobId;
    private OffsetDateTime scheduledTime;
    @Enumerated(EnumType.STRING) private TriggerStatus status;
    private UUID executionId;                    // null until FIRED
    @Column(insertable = false, updatable = false) private OffsetDateTime createdAt;
    @Column(insertable = false) private OffsetDateTime updatedAt;

    /** A new PENDING trigger for jobId at scheduledTime. */
    public static ScheduledTrigger pending(UUID jobId, OffsetDateTime scheduledTime) { ... }
}

public enum ExecutionStatus { RUNNING, SUCCESS, FAILED, INTERRUPTED }

@Entity
@Table(name = "job_executions")
public class JobExecution {
    @Id private UUID executionId;
    private UUID jobId;
    @Enumerated(EnumType.STRING) private ExecutionStatus status;
    private OffsetDateTime startTime;
    private OffsetDateTime completedAt;
    private String errorDetail;
    @Column(insertable = false, updatable = false) private OffsetDateTime createdAt;
    @Column(insertable = false) private OffsetDateTime updatedAt;

    /** A new RUNNING execution of jobId starting at startTime. */
    public static JobExecution running(UUID jobId, OffsetDateTime startTime) { ... }
}
```

### 3.2 Handler Models

```java
/** CRAWL's job_params (system-design §1.2). */
public record CrawlParams(String sourceName) {}

public enum CrawlStatus { SUCCESS, FAILED }

/** One stream:crawl_completed message (system-design §5). */
public record CrawlCompletion(UUID executionId, CrawlStatus status, String errorDetail) {

    /** Read a message's fields; error_detail is absent on SUCCESS. Error raised when
     *  execution_id or status is missing or invalid. */
    public static CrawlCompletion from(Map<String, String> fields) { ... }   // raises ParseException
}
```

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
    deserialization:
      fail-on-missing-creator-properties: true   # a response missing a field is a parse error, not a null
      fail-on-null-for-primitives: true

logging:
  structured:
    format:
      console: logstash           # one JSON object per line, including SLF4J key-value pairs

admin:
  sadi-api-url: ${SADI_API_URL}
  sapi-api-url: ${SAPI_API_URL}
  http-timeout-s: ${HTTP_TIMEOUT_S:120}
  default-execution-timeout-s: ${DEFAULT_EXECUTION_TIMEOUT_S:1800}
  scheduler-loop-interval-s: ${SCHEDULER_LOOP_INTERVAL_S:60}
  max-concurrent-dispatches: ${MAX_CONCURRENT_DISPATCHES:10}
  stream-claim-timeout-ms: ${STREAM_CLAIM_TIMEOUT_MS:30000}
  crawl-stream-max-retry: ${CRAWL_STREAM_MAX_RETRY:3}
  consumer-name: ${HOSTNAME:admin-1}      # Admin's consumer name in the admin-scheduler group (§8)
```

Each setting's meaning: system-design §1.8 and §7.3.

### 4.2 `AdminProperties`

```java
@Validated
@ConfigurationProperties(prefix = "admin")
public record AdminProperties(
    @NotBlank String sadiApiUrl,              // excludes "/v1": the clients append it per call
    @NotBlank String sapiApiUrl,              // excludes "/v1"
    @Positive int httpTimeoutS,
    @Positive int defaultExecutionTimeoutS,
    @Positive int schedulerLoopIntervalS,
    @Positive int maxConcurrentDispatches,
    @Positive long streamClaimTimeoutMs,
    @Positive int crawlStreamMaxRetry,
    @NotBlank String consumerName
) {}
```

### 4.3 `AppConfig`

```java
@Configuration
public class AppConfig {

    /** Runs dispatch(): init, the RUNNING write, and the wait on execute() (system-design §1.4). */
    @Bean
    ThreadPoolTaskExecutor dispatchExecutor(AdminProperties properties) {
        return fixedPool("dispatch-", properties.maxConcurrentDispatches());
    }

    /** Runs handler.execute(), one per running dispatch. */
    @Bean
    ThreadPoolTaskExecutor jobExecutor(AdminProperties properties) {
        return fixedPool("job-", properties.maxConcurrentDispatches());
    }

    private static ThreadPoolTaskExecutor fixedPool(String threadNamePrefix, int size) {
        ThreadPoolTaskExecutor executor = new ThreadPoolTaskExecutor();
        executor.setCorePoolSize(size);
        executor.setMaxPoolSize(size);
        executor.setQueueCapacity(0);        // the main loop never submits more than there are free threads
        executor.setThreadNamePrefix(threadNamePrefix);
        return executor;
    }

    // RestClient.Builder is Spring Boot's prototype-scoped builder, carrying §4.1's snake_case ObjectMapper
    @Bean
    RestClient sadiRestClient(RestClient.Builder builder, AdminProperties properties) {
        return restClient(builder, properties.sadiApiUrl(), properties.httpTimeoutS());
    }

    @Bean
    RestClient sapiRestClient(RestClient.Builder builder, AdminProperties properties) {
        return restClient(builder, properties.sapiApiUrl(), properties.httpTimeoutS());
    }

    private static RestClient restClient(RestClient.Builder builder, String baseUrl, int timeoutS) {
        HttpClient httpClient = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(timeoutS)).build();
        JdkClientHttpRequestFactory requestFactory = new JdkClientHttpRequestFactory(httpClient);
        requestFactory.setReadTimeout(Duration.ofSeconds(timeoutS));
        // JDK HttpClient's blocking send ends on thread interrupt, so a cancelled execute() returns
        return builder.baseUrl(baseUrl).requestFactory(requestFactory).build();
    }
}
```

---

## 5. Database Schema — Flyway

`src/main/resources/db/migration/V1__create_tables.sql`. Column meanings: system-design §1.2 and §4.1.

```sql
CREATE TABLE data_sources (
    source_id        UUID             PRIMARY KEY DEFAULT gen_random_uuid(),
    source_name      VARCHAR(50)      NOT NULL UNIQUE,
    authority_weight DOUBLE PRECISION NOT NULL,
    is_active        BOOLEAN          NOT NULL DEFAULT true,
    created_at       TIMESTAMPTZ      NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ      NOT NULL DEFAULT now()
);

CREATE TABLE scheduled_jobs (
    job_id              UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    job_name            VARCHAR(100) NOT NULL UNIQUE,
    handler_key         VARCHAR(50)  NOT NULL,
    job_params          JSONB        NOT NULL DEFAULT '{}',
    start_time          TIME         NOT NULL,            -- UTC
    interval_value      INTEGER      NOT NULL CHECK (interval_value > 0),
    interval_unit       VARCHAR(10)  NOT NULL,            -- IntervalUnit
    execution_timeout_s INTEGER,
    is_active           BOOLEAN      NOT NULL DEFAULT true,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE job_executions (
    execution_id UUID        PRIMARY KEY,
    job_id       UUID        NOT NULL REFERENCES scheduled_jobs (job_id),
    status       VARCHAR(20) NOT NULL,                   -- ExecutionStatus
    start_time   TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ,
    error_detail TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_job_executions_job_id_status ON job_executions (job_id, status);

CREATE TABLE scheduled_triggers (
    trigger_id     UUID        PRIMARY KEY,
    job_id         UUID        NOT NULL REFERENCES scheduled_jobs (job_id),
    scheduled_time TIMESTAMPTZ NOT NULL,
    status         VARCHAR(20) NOT NULL,                 -- TriggerStatus
    execution_id   UUID        REFERENCES job_executions (execution_id),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_scheduled_triggers_status_scheduled_time ON scheduled_triggers (status, scheduled_time);
CREATE INDEX idx_scheduled_triggers_job_id_scheduled_time ON scheduled_triggers (job_id, scheduled_time);

INSERT INTO data_sources (source_name, authority_weight) VALUES
    ('HKEX',     9.0),
    ('MINGPAO',  6.0),
    ('AASTOCKS', 6.0),
    ('YAHOO_HK', 6.0);

INSERT INTO scheduled_jobs (job_name, handler_key, job_params, start_time, interval_value, interval_unit) VALUES
    ('hkex-evening-crawl',    'CRAWL',                 '{"source_name": "HKEX"}',     '14:00', 1, 'DAY'),
    ('hkex-morning-crawl',    'CRAWL',                 '{"source_name": "HKEX"}',     '01:00', 1, 'DAY'),
    ('mingpao-crawl',         'CRAWL',                 '{"source_name": "MINGPAO"}',  '00:05', 1, 'HOUR'),
    ('aastocks-crawl',        'CRAWL',                 '{"source_name": "AASTOCKS"}', '00:15', 1, 'HOUR'),
    ('yahoo-hk-crawl',        'CRAWL',                 '{"source_name": "YAHOO_HK"}', '00:25', 1, 'HOUR'),
    ('hk-stock-list-sync',    'HK_STOCK_LIST_SYNC',    '{}',                          '00:00', 1, 'DAY'),
    ('morning-brief-refresh', 'MORNING_BRIEF_REFRESH', '{}',                          '00:30', 1, 'DAY');
```

---

## 6. Repositories — `repository/`

Each method reads or writes what its arguments say; which statuses move where is decided by its caller (§9, §10). Every `@Modifying` query also sets `updated_at = now()`.

```java
public interface SourceConfigRepository extends JpaRepository<SourceConfig, UUID> {
    List<SourceConfig> findByIsActiveTrue();
}

public interface ScheduledJobRepository extends JpaRepository<ScheduledJob, UUID> {
    List<ScheduledJob> findByIsActiveTrue();

    @Query(value = "SELECT * FROM scheduled_jobs WHERE handler_key = :handlerKey"
                 + " AND job_params ->> 'source_name' = :sourceName", nativeQuery = true)
    List<ScheduledJob> findByHandlerKeyAndSourceName(String handlerKey, String sourceName);
}

public interface ScheduledTriggerRepository extends JpaRepository<ScheduledTrigger, UUID> {
    boolean existsByJobIdAndScheduledTime(UUID jobId, OffsetDateTime scheduledTime);

    /** Move up to limit triggers in status from, due by now, to status to, oldest first, and
     *  return them. Rows another transaction holds are skipped. */
    @Transactional
    @Query(value = """
        UPDATE scheduled_triggers SET status = :#{#to.name()}, updated_at = now()
        WHERE trigger_id IN (
            SELECT trigger_id FROM scheduled_triggers
            WHERE status = :#{#from.name()} AND scheduled_time <= :now
            ORDER BY scheduled_time
            LIMIT :limit
            FOR UPDATE SKIP LOCKED)
        RETURNING *""", nativeQuery = true)
    List<ScheduledTrigger> claim(TriggerStatus from, TriggerStatus to, OffsetDateTime now, int limit);

    @Modifying
    @Transactional
    @Query("UPDATE ScheduledTrigger t SET t.status = :to, t.updatedAt = CURRENT_TIMESTAMP"
         + " WHERE t.status IN :from AND t.scheduledTime <= :before")
    int updateStatusScheduledBy(List<TriggerStatus> from, TriggerStatus to, OffsetDateTime before);

    @Modifying
    @Transactional   // joins ExecutionRecorder.start()'s transaction when there is one
    @Query("UPDATE ScheduledTrigger t SET t.status = :status, t.executionId = :executionId,"
         + " t.updatedAt = CURRENT_TIMESTAMP WHERE t.triggerId = :triggerId")
    int updateStatus(UUID triggerId, TriggerStatus status, UUID executionId);
}

public interface JobExecutionRepository extends JpaRepository<JobExecution, UUID> {
    boolean existsByJobIdAndStatus(UUID jobId, ExecutionStatus status);

    @Query("SELECT max(e.startTime) FROM JobExecution e WHERE e.jobId IN :jobIds AND e.status = :status")
    Optional<OffsetDateTime> findLatestStartTime(Collection<UUID> jobIds, ExecutionStatus status);

    @Modifying
    @Transactional
    @Query("UPDATE JobExecution e SET e.status = :to, e.updatedAt = CURRENT_TIMESTAMP WHERE e.status = :from")
    int updateStatus(ExecutionStatus from, ExecutionStatus to);

    @Modifying
    @Transactional
    @Query("UPDATE JobExecution e SET e.status = :status, e.errorDetail = :errorDetail,"
         + " e.completedAt = :completedAt, e.updatedAt = CURRENT_TIMESTAMP WHERE e.executionId = :executionId")
    int finish(UUID executionId, ExecutionStatus status, String errorDetail, OffsetDateTime completedAt);
}
```

---

## 7. Clients — `client/`

Request and response bodies are Java records, serialized by the snake_case Jackson setting (§4.1); field meanings are in `docs/api.md`.

### 7.1 `RestClientErrors`

```java
public final class RestClientErrors {

    /** Run a call to the upstream service named upstream. Error raised when the call fails:
     *  a network failure, a timeout or an error status as an unavailable upstream, and a
     *  response without the expected shape as a parse error. */
    public static <T> T translate(String upstream, ErrorCategory category, Supplier<T> call) {
        try {
            return call.get();
        } catch (RestClientResponseException | ResourceAccessException exc) {
            throw ServiceUnavailableException.upstreamUnavailable(upstream + " request failed: " + exc, category);
        } catch (RestClientException exc) {   // the body couldn't be read into the expected record
            throw new ParseException(upstream + " response shape mismatch: " + exc, category);
        }
    }
}
```

### 7.2 `SadiClient` — `POST /v1/crawl` (api.md §2.3)

```java
public record CrawlRequest(
    UUID executionId,
    String sourceName,
    OffsetDateTime from,   // HKEX only; null (omitted) for other sources
    OffsetDateTime to      // HKEX only; null (omitted) for other sources
) {}

public record CrawlAcceptedResponse(UUID executionId, String status) {}

@Component
public class SadiClient {
    private final RestClient sadiRestClient;

    /** Ask SADI to start a crawl; its completion arrives on stream:crawl_completed (§8). */
    public CrawlAcceptedResponse startCrawl(CrawlRequest request) {
        return RestClientErrors.translate("SADI", ErrorCategory.SADI_CLIENT, () ->
            sadiRestClient.post().uri("/v1/crawl").body(request).retrieve().body(CrawlAcceptedResponse.class));
    }
}
```

### 7.3 `SapiClient` — `POST /v1/admin/*` (api.md §3.4, §3.5)

```java
public record HkStockListSyncResponse(String status, int entriesLoaded) {}

public record MorningBriefRefreshResponse(String status, long cacheVersion) {}

@Component
public class SapiClient {
    private final RestClient sapiRestClient;

    /** Refresh SAPI's HK Stock List; returns once the new list is loaded. */
    public HkStockListSyncResponse syncHkStockList() {
        return RestClientErrors.translate("SAPI", ErrorCategory.SAPI_CLIENT, () ->
            sapiRestClient.post().uri("/v1/admin/hk-stock-list-sync").retrieve().body(HkStockListSyncResponse.class));
    }

    /** Rebuild SAPI's Morning Brief cache; returns once the new version is written. */
    public MorningBriefRefreshResponse refreshMorningBrief() {
        return RestClientErrors.translate("SAPI", ErrorCategory.SAPI_CLIENT, () ->
            sapiRestClient.post().uri("/v1/admin/morning-brief-refresh").retrieve().body(MorningBriefRefreshResponse.class));
    }
}
```

---

## 8. Crawl-Completed Consumer — `stream/`

Behaviour: system-design §5. One thread, started and stopped with the application context (`SmartLifecycle`), reads `stream:crawl_completed` as `admin.consumer-name` in the `admin-scheduler` group. It uses `StringRedisTemplate`, so message fields are plain strings. Spring Data Redis runs a `BLOCK` read on a dedicated connection, so it doesn't stall other Redis calls.

```java
@Component
public class CrawlCompletedConsumer implements SmartLifecycle {
    static final String STREAM = "stream:crawl_completed";
    static final String DEAD_LETTER_STREAM = "stream:crawl_completed_dead_letter";
    static final String GROUP = "admin-scheduler";
    private static final int READ_COUNT = 10;
    private static final Duration READ_BLOCK = Duration.ofSeconds(5);    // also how often reclaim runs
    private static final int RECLAIM_COUNT = 100;
    private static final Duration RESTART_DELAY = Duration.ofSeconds(1);

    private final Map<UUID, CompletableFuture<CrawlCompletion>> waits = new ConcurrentHashMap<>();

    /** Start waiting for executionId's crawl_completed message; call before asking SADI to crawl. */
    public CompletableFuture<CrawlCompletion> register(UUID executionId) {
        return waits.computeIfAbsent(executionId, id -> new CompletableFuture<>());
    }

    /** Stop waiting for executionId's message. */
    public void unregister(UUID executionId) {
        waits.remove(executionId);
    }

    private void run() {
        while (running) {
            try {
                createGroupIfMissing();   // until it succeeds once
                reclaim();
                read();
            } catch (Exception exc) {     // Redis unreachable: retry after RESTART_DELAY
                log...("Crawl completed consumer: read failed");
                sleep(RESTART_DELAY);
            }
        }
    }
}
```

**`createGroupIfMissing()`** — `XGROUP CREATE stream:crawl_completed admin-scheduler $ MKSTREAM` through `RedisCallback` (`streamCommands().xGroupCreate(key, GROUP, ReadOffset.latest(), true)`). A `BUSYGROUP` reply means the group already exists. Starting at `$` is enough: Admin only waits for crawls it starts after the group exists.

**`read()`** — `XREADGROUP GROUP admin-scheduler <consumer> COUNT READ_COUNT BLOCK READ_BLOCK STREAMS stream:crawl_completed >`, then `process()` each record.

**`reclaim()`**:

```
pending = XPENDING stream:crawl_completed admin-scheduler - + RECLAIM_COUNT
for entry in pending where entry.idle >= streamClaimTimeoutMs:
    if entry.deliveryCount >= crawlStreamMaxRetry:
        deadLetter(entry)
    else:
        for record in XCLAIM stream:crawl_completed admin-scheduler <consumer> streamClaimTimeoutMs entry.id:
            process(record)
```

**`process(record)`**:

```java
try {
    CrawlCompletion completion = CrawlCompletion.from(record.getValue());
    CompletableFuture<CrawlCompletion> wait = waits.remove(completion.executionId());
    if (wait == null) {
        log.atWarn().addKeyValue("execution_id", completion.executionId())
           .log("Crawl completed consumer: no crawl is waiting for this execution");
    } else {
        wait.complete(completion);
    }
    XACK stream:crawl_completed admin-scheduler record.id
} catch (AdminException exc) {
    // left unACKed: reclaim() processes it again, then dead-letters it
    log.atLevel(exc.getLogLevel()).addKeyValue("message_id", record.getId())
       .log("Crawl completed consumer: message could not be processed");
}
```

**`deadLetter(entry)`** — reads the message (`XRANGE stream:crawl_completed <id> <id>`), adds `execution_id` and `error_detail` (each only if the message has it), `delivery_count` and `failed_at` (ISO 8601 UTC, now) to `stream:crawl_completed_dead_letter`, ACKs the original, and logs at ERROR `"Crawl completed consumer: message dead-lettered"` with `message_id`, `execution_id` and `delivery_count`.

---

## 9. Scheduler Framework — `scheduler/`

Behaviour and responsibilities: system-design §1.3–§1.7.

### 9.1 `JobHandler` and `JobContext`

```java
public interface JobHandler {
    /** The scheduled_jobs.handler_key this handler serves. */
    String handlerKey();

    /** Whether this trigger's execution should go ahead; a handler that wants a retry inserts
     *  the retry trigger before returning false. */
    boolean init(JobContext context);

    /** The job's work. Error raised when the work fails. */
    void execute(JobContext context) throws Exception;

    /** After SUCCESS is committed. */
    void completeWithSuccess(JobContext context);

    /** After FAILED is committed. */
    void completeWithError(JobContext context, String errorDetail);
}

public final class JobContext {
    private final UUID jobId;
    private final UUID triggerId;
    private final Map<String, Object> jobParams;   // each handler converts it to its own record (§10.2)
    private UUID executionId;                      // set by startExecution()
    private OffsetDateTime startTime;              // set by startExecution(); equals the trigger's scheduled_time

    /** Record the execution init() allowed; called once, by JobExecutor. */
    void startExecution(UUID executionId, OffsetDateTime startTime) { ... }
    // getters
}
```

### 9.2 `TriggerGenerator`

```java
@Component
public class TriggerGenerator {

    /** The job's trigger times on day (UTC): start_time, then every interval, until the day ends. */
    public List<OffsetDateTime> triggerTimes(ScheduledJob job, LocalDate day) {
        Duration interval = job.getIntervalUnit().toDuration(job.getIntervalValue());
        List<OffsetDateTime> times = new ArrayList<>();
        for (OffsetDateTime t = day.atTime(job.getStartTime()).atOffset(ZoneOffset.UTC);
             t.toLocalDate().equals(day);
             t = t.plus(interval)) {
            times.add(t);
        }
        return times;
    }

    /** Insert a PENDING trigger for every active job's trigger time on day that the job has no trigger for yet. */
    public void generate(LocalDate day) {
        for (ScheduledJob job : jobRepository.findByIsActiveTrue()) {
            for (OffsetDateTime t : triggerTimes(job, day)) {
                if (!triggerRepository.existsByJobIdAndScheduledTime(job.getJobId(), t)) {
                    triggerRepository.save(ScheduledTrigger.pending(job.getJobId(), t));
                }
            }
        }
        log.atInfo().addKeyValue("day", day).log("Scheduler: triggers generated");
    }

    /** The latest trigger time of any of jobs before before, from their schedules. */
    public Optional<OffsetDateTime> previousTriggerTime(Collection<ScheduledJob> jobs, OffsetDateTime before) {
        LocalDate day = before.atZoneSameInstant(ZoneOffset.UTC).toLocalDate();
        return jobs.stream()
            .flatMap(job -> Stream.of(day.minusDays(1), day).flatMap(d -> triggerTimes(job, d).stream()))
            .filter(t -> t.isBefore(before))
            .max(Comparator.naturalOrder());
    }
}
```

### 9.3 `SchedulerLoop`

A `SmartLifecycle` bean: `start()` runs the startup sequence on the calling thread, so a failure there (a missing handler, an unreachable DB) fails the application's startup, then starts the loop thread.

```java
@Component
public class SchedulerLoop implements SmartLifecycle {
    private final Semaphore dispatchSlots;         // maxConcurrentDispatches permits
    private volatile boolean running;
    private LocalDate lastGeneratedDay;            // loop thread only

    @Override
    public void start() {
        jobExecutor.checkHandlers(jobRepository.findByIsActiveTrue());
        executionRepository.updateStatus(ExecutionStatus.RUNNING, ExecutionStatus.INTERRUPTED);
        LocalDate today = LocalDate.now(ZoneOffset.UTC);
        triggerGenerator.generate(today);
        triggerRepository.updateStatusScheduledBy(
            List.of(TriggerStatus.PENDING, TriggerStatus.DISPATCHED), TriggerStatus.MISSED, OffsetDateTime.now(ZoneOffset.UTC));
        lastGeneratedDay = today;
        running = true;
        loopThread = Thread.ofPlatform().name("scheduler-loop").start(this::run);
    }

    private void run() {
        while (running) {
            sleep(Duration.ofSeconds(properties.schedulerLoopIntervalS()));
            try {
                runOnce();
            } catch (Exception exc) {   // e.g. DB unreachable: the next iteration retries
                log...("Scheduler: loop iteration failed");
            }
        }
    }

    private void runOnce() {
        LocalDate today = LocalDate.now(ZoneOffset.UTC);
        if (today.isAfter(lastGeneratedDay)) {
            triggerGenerator.generate(today);
            lastGeneratedDay = today;
        }
        int free = dispatchSlots.availablePermits();   // only this thread acquires, so it can't shrink meanwhile
        if (free == 0) {
            return;
        }
        for (ScheduledTrigger trigger : triggerRepository.claim(
                TriggerStatus.PENDING, TriggerStatus.DISPATCHED, OffsetDateTime.now(ZoneOffset.UTC), free)) {
            dispatchSlots.acquireUninterruptibly();
            dispatchExecutor.execute(() -> {
                try {
                    jobExecutor.dispatch(trigger);
                } finally {
                    dispatchSlots.release();
                }
            });
        }
    }

    /** Whether the loop thread is alive (GET /v1/health's scheduler component). */
    public boolean isHealthy() {
        return running && loopThread.isAlive();
    }

    @Override
    public void stop() {
        running = false;
        loopThread.interrupt();
    }
}
```

### 9.4 `JobExecutor` and `ExecutionRecorder`

```java
@Component
public class JobExecutor {
    private final Map<String, JobHandler> handlers;   // built from every JobHandler bean, keyed by handlerKey()

    /** Error raised when an active job's handler_key has no handler. */
    public void checkHandlers(List<ScheduledJob> activeJobs) { ... }   // raises AdminException, category SCHEDULER

    /** Run one claimed trigger through the framework execution flow (system-design §1.6). */
    public void dispatch(ScheduledTrigger trigger) {
        ScheduledJob job = jobRepository.findById(trigger.getJobId()).orElseThrow();
        JobHandler handler = handlers.get(job.getHandlerKey());
        JobContext context = new JobContext(job.getJobId(), trigger.getTriggerId(), job.getJobParams());

        boolean proceed;
        try {
            proceed = handler.init(context);
        } catch (Exception exc) {
            log...("Scheduler: init failed");   // no execution record written
            return;
        }
        if (!proceed) {
            triggerRepository.updateStatus(trigger.getTriggerId(), TriggerStatus.SKIPPED, null);
            return;
        }

        JobExecution execution = executionRecorder.start(trigger);   // RUNNING + trigger FIRED, one transaction
        context.startExecution(execution.getExecutionId(), trigger.getScheduledTime());

        int timeoutS = Objects.requireNonNullElse(job.getExecutionTimeoutS(), properties.defaultExecutionTimeoutS());
        Future<?> work = jobExecutor.submit(() -> { handler.execute(context); return null; });
        String errorDetail;
        try {
            work.get(timeoutS, TimeUnit.SECONDS);
            errorDetail = null;
        } catch (TimeoutException exc) {
            work.cancel(true);
            errorDetail = "execution timeout";
        } catch (ExecutionException exc) {
            errorDetail = errorDetail(exc.getCause());
        } catch (InterruptedException exc) {   // shutdown: the next startup marks the execution INTERRUPTED
            work.cancel(true);
            Thread.currentThread().interrupt();
            return;
        }

        if (errorDetail == null) {
            executionRecorder.finish(execution.getExecutionId(), ExecutionStatus.SUCCESS, null);
            runSafely(() -> handler.completeWithSuccess(context));
        } else {
            executionRecorder.finish(execution.getExecutionId(), ExecutionStatus.FAILED, errorDetail);
            runSafely(() -> handler.completeWithError(context, errorDetail));
        }
    }

    // errorDetail(t): an AdminException's dev message, otherwise t.toString()
    // runSafely(r): runs r; logs and swallows what it raises — the terminal state is already committed
}

@Service
public class ExecutionRecorder {

    /** Write the RUNNING execution for trigger and mark the trigger FIRED with it. */
    @Transactional
    public JobExecution start(ScheduledTrigger trigger) {
        JobExecution execution = executionRepository.save(
            JobExecution.running(trigger.getJobId(), trigger.getScheduledTime()));
        triggerRepository.updateStatus(trigger.getTriggerId(), TriggerStatus.FIRED, execution.getExecutionId());
        return execution;
    }

    /** Move the execution to its terminal status, completed now. */
    public void finish(UUID executionId, ExecutionStatus status, String errorDetail) {
        executionRepository.finish(executionId, status, errorDetail, OffsetDateTime.now(ZoneOffset.UTC));
    }
}
```

---

## 10. Handlers — `handlers/`

Each handler is a `@Component` implementing `JobHandler` (§9.1). Behaviour: system-design §2 and §3.

### 10.1 `RunningJobGuard`

The `init()` of every handler (system-design §2.2):

```java
@Component
public class RunningJobGuard {
    static final Duration RETRY_DELAY = Duration.ofMinutes(5);

    /** Whether context's job has no RUNNING execution; if it has one, insert a PENDING retry
     *  trigger RETRY_DELAY from now and return false. */
    public boolean proceedOrRetryLater(JobContext context) {
        if (!executionRepository.existsByJobIdAndStatus(context.getJobId(), ExecutionStatus.RUNNING)) {
            return true;
        }
        triggerRepository.save(ScheduledTrigger.pending(
            context.getJobId(), OffsetDateTime.now(ZoneOffset.UTC).plus(RETRY_DELAY)));
        log.atInfo().addKeyValue("job_id", context.getJobId()).log("Scheduler: job still running, retry scheduled");
        return false;
    }
}
```

### 10.2 `CrawlHandler`

```java
@Component
public class CrawlHandler implements JobHandler {
    static final String HANDLER_KEY = "CRAWL";
    static final String HKEX = "HKEX";

    public boolean init(JobContext context) {
        return runningJobGuard.proceedOrRetryLater(context);
    }

    public void execute(JobContext context) throws Exception {
        CrawlParams params = objectMapper.convertValue(context.getJobParams(), CrawlParams.class);
        CrawlRequest request = HKEX.equals(params.sourceName())
            ? new CrawlRequest(context.getExecutionId(), HKEX, windowFrom(context), context.getStartTime())
            : new CrawlRequest(context.getExecutionId(), params.sourceName(), null, null);

        CompletableFuture<CrawlCompletion> wait = crawlCompletedConsumer.register(context.getExecutionId());
        try {
            sadiClient.startCrawl(request);
            CrawlCompletion completion = wait.get();   // ends with InterruptedException when the framework cancels execute()
            if (completion.status() == CrawlStatus.FAILED) {
                throw ServiceUnavailableException.upstreamUnavailable(
                    "SADI crawl failed: " + completion.errorDetail(), ErrorCategory.CRAWL);
            }
        } finally {
            crawlCompletedConsumer.unregister(context.getExecutionId());
        }
    }

    /** system-design §2.3: the start_time of the latest SUCCESS execution of any HKEX crawl job,
     *  otherwise the previous scheduled HKEX trigger time. */
    private OffsetDateTime windowFrom(JobContext context) {
        List<ScheduledJob> hkexJobs = jobRepository.findByHandlerKeyAndSourceName(HANDLER_KEY, HKEX);
        return executionRepository
            .findLatestStartTime(hkexJobs.stream().map(ScheduledJob::getJobId).toList(), ExecutionStatus.SUCCESS)
            .orElseGet(() -> triggerGenerator
                .previousTriggerTime(hkexJobs.stream().filter(ScheduledJob::isActive).toList(), context.getStartTime())
                .orElseThrow());   // this job is active, so its own previous trigger exists
    }

    public void completeWithSuccess(JobContext context) {}

    public void completeWithError(JobContext context, String errorDetail) {
        log.atError()
           .addKeyValue("job_id", context.getJobId())
           .addKeyValue("execution_id", context.getExecutionId())
           .addKeyValue("source_name", context.getJobParams().get("source_name"))
           .addKeyValue("error_detail", errorDetail)
           .log("Crawl: job failed");
    }
}
```

### 10.3 `HkStockListSyncHandler`, `MorningBriefRefreshHandler`

Same shape, each calling one `SapiClient` method (§7.3):

```java
@Component
public class HkStockListSyncHandler implements JobHandler {
    static final String HANDLER_KEY = "HK_STOCK_LIST_SYNC";

    public boolean init(JobContext context) {
        return runningJobGuard.proceedOrRetryLater(context);
    }

    public void execute(JobContext context) {
        HkStockListSyncResponse response = sapiClient.syncHkStockList();
        log.atInfo().addKeyValue("entries_loaded", response.entriesLoaded()).log("HK Stock List sync: done");
    }

    public void completeWithSuccess(JobContext context) {}

    public void completeWithError(JobContext context, String errorDetail) {
        log.atError()
           .addKeyValue("job_id", context.getJobId())
           .addKeyValue("execution_id", context.getExecutionId())
           .addKeyValue("error_detail", errorDetail)
           .log("HK Stock List sync: job failed");
    }
}
```

`MorningBriefRefreshHandler` (`handler_key` `MORNING_BRIEF_REFRESH`) calls `sapiClient.refreshMorningBrief()`, logs `"Morning Brief refresh: done"` with `cache_version`, and logs `"Morning Brief refresh: job failed"` in `completeWithError()`.

---

## 11. API Layer and Errors — `api/`, `common/`

### 11.1 `GET /v1/sources` (api.md §4.3)

```java
public record SourceResponse(
    UUID sourceId,
    String sourceName,
    double authorityWeight,
    boolean isActive,
    OffsetDateTime updatedAt
) {
    static SourceResponse from(SourceConfig source) { ... }
}

public record SourcesResponse(List<SourceResponse> sources) {}

@RestController
public class SourcesController {
    @GetMapping("/v1/sources")
    public SourcesResponse getSources() {
        return new SourcesResponse(
            sourceConfigRepository.findByIsActiveTrue().stream().map(SourceResponse::from).toList());
    }
}
```

### 11.2 `GET /v1/health` (api.md §4.2)

```java
public enum HealthStatus {
    HEALTHY, DEGRADED, UNHEALTHY;
    @JsonValue String json() { return name().toLowerCase(); }
}

public enum ComponentStatus {
    OK, ERROR;
    @JsonValue String json() { return name().toLowerCase(); }
}

public record HealthResponse(HealthStatus status, ComponentStatus database, ComponentStatus redis, ComponentStatus scheduler) {}

@RestController
public class HealthController {
    @GetMapping("/v1/health")
    public ResponseEntity<HealthResponse> health() {
        ComponentStatus database = check(() -> jdbcTemplate.queryForObject("SELECT 1", Integer.class));
        ComponentStatus redis = check(() -> redisTemplate.execute(RedisConnection::ping));
        ComponentStatus scheduler = schedulerLoop.isHealthy() ? ComponentStatus.OK : ComponentStatus.ERROR;

        if (database == ComponentStatus.ERROR || redis == ComponentStatus.ERROR) {
            return ResponseEntity.status(503).body(new HealthResponse(HealthStatus.UNHEALTHY, database, redis, scheduler));
        }
        HealthStatus status = scheduler == ComponentStatus.OK ? HealthStatus.HEALTHY : HealthStatus.DEGRADED;
        return ResponseEntity.ok(new HealthResponse(status, database, redis, scheduler));
    }
    // check(call): OK if call returns, ERROR if it raises
}
```

### 11.3 Errors

```java
/** Every error code Admin uses, in api.md §1.2's {SERVICE_PREFIX}-{CODE} format. */
public final class ErrorCodes {
    public static final String NOT_FOUND = "COMMON-4004";
    public static final String METHOD_NOT_ALLOWED = "COMMON-4005";
    public static final String INTERNAL_ERROR = "COMMON-5000";
    public static final String SERVICE_UNAVAILABLE = "COMMON-5001";
    public static final String UPSTREAM_UNAVAILABLE = "COMMON-5002";
    public static final String PARSE_ERROR = "COMMON-6000";
    public static final String DATABASE_ERROR = "COMMON-8000";
}

public enum ErrorType { REQUEST, GENERAL, STORAGE, PARSE }

/** The part of Admin an error was raised from. Every raise site sets one. */
public enum ErrorCategory { COMMON, CRAWL, CRAWL_STREAM, DB, SADI_CLIENT, SAPI_CLIENT, SCHEDULER }

/** Base for every error Admin raises. Each class sets its own defaults for every field except
 *  devMessage and category; a raise site gives those two. getMessage() is devMessage;
 *  publicMessage is the short summary an error response carries. */
public class AdminException extends RuntimeException {
    private final ErrorType errorType;
    private final String errorCode;
    private final String publicMessage;
    private final ErrorCategory category;
    private final Level logLevel;              // org.slf4j.event.Level

    public AdminException(String devMessage, ErrorCategory category) {
        this(devMessage, category, ErrorType.GENERAL, ErrorCodes.INTERNAL_ERROR, "Internal server error", Level.ERROR);
    }

    protected AdminException(String devMessage, ErrorCategory category, ErrorType errorType,
                             String errorCode, String publicMessage, Level logLevel) { ... }
    // getters
}

/** Raised when a resource Admin controls is not usable; an unreachable upstream (SADI/SAPI) is
 *  built with upstreamUnavailable(). */
public class ServiceUnavailableException extends AdminException {
    public ServiceUnavailableException(String devMessage, ErrorCategory category) {
        super(devMessage, category, ErrorType.GENERAL, ErrorCodes.SERVICE_UNAVAILABLE, "Service unavailable", Level.ERROR);
    }

    /** An unreachable upstream service: logged at WARN, since an outside outage needs no code or config change. */
    public static ServiceUnavailableException upstreamUnavailable(String devMessage, ErrorCategory category) { ... }
}

/** Raised when content could not be parsed: a code or schema issue, not an availability one. */
public class ParseException extends AdminException {
    public ParseException(String devMessage, ErrorCategory category) {
        super(devMessage, category, ErrorType.PARSE, ErrorCodes.PARSE_ERROR, "Internal server error", Level.ERROR);
    }
}
```

`ErrorHandlers` (`@RestControllerAdvice`) turns every exception an endpoint raises into api.md §1.1's body, `ErrorResponse(String errorCode, String message, Map<String, Object> detail)` with `detail` `{}`. It logs the exception's dev message (never returned) with its `error_code`, at the exception's log level:

| Exception | HTTP | `error_code` | Log level |
|---|---|---|---|
| `AdminException` | by `error_code`: 5001/5002 → 503, others → 500 | its own | its own |
| `DataAccessResourceFailureException`, `CannotCreateTransactionException` (DB unreachable) | 503 | `COMMON-5001` | ERROR |
| any other `DataAccessException` | 500 | `COMMON-8000` | ERROR |
| `NoResourceFoundException` | 404 | `COMMON-4004` | INFO |
| `HttpRequestMethodNotSupportedException` | 405 | `COMMON-4005` | INFO |
| any other `Exception` | 500 | `COMMON-5000` | ERROR |

---

## 12. Entry Point and Deployment

### 12.1 `AdminApplication`

```java
@SpringBootApplication
@ConfigurationPropertiesScan
public class AdminApplication {
    public static void main(String[] args) {
        SpringApplication.run(AdminApplication.class, args);
    }
}
```

Startup order: Flyway migrates, then the `SmartLifecycle` beans start — `CrawlCompletedConsumer` before `SchedulerLoop` (a lower `getPhase()`), so the consumer's thread runs before the first crawl can register a wait. On shutdown the loop stops first; executions still `RUNNING` are marked `INTERRUPTED` by the next startup.

### 12.2 `Dockerfile`

```dockerfile
FROM maven:3.9-eclipse-temurin-21 AS build
WORKDIR /build
COPY pom.xml .
RUN mvn -q dependency:go-offline
COPY src src
RUN mvn -q package -DskipTests

FROM eclipse-temurin:21-jre-alpine
WORKDIR /app
COPY --from=build /build/target/admin.jar app.jar
EXPOSE 8080
ENTRYPOINT ["java", "-jar", "app.jar"]
```

### 12.3 Root `docker-compose.yml`

```yaml
  admin:
    build: ./admin
    # Admin runs as exactly one instance: its scheduler and its consumer group assume it.
    container_name: admin
    hostname: admin
    restart: unless-stopped
    logging: *logging
    ports:
      - "127.0.0.1:8080:8080"
    environment:
      SPRING_DATASOURCE_URL: jdbc:postgresql://postgres:5432/admin
      SPRING_DATASOURCE_USERNAME: postgres
      SPRING_DATASOURCE_PASSWORD: password
      SPRING_DATA_REDIS_URL: redis://redis:6379/0
      SADI_API_URL: http://sadi:8000
      SAPI_API_URL: http://sapi:8001
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://localhost:8080/v1/health"]
      interval: 10s
      timeout: 6s
      retries: 3
      start_period: 60s
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_healthy
```

`postgres` also mounts `admin/scripts/deploy/init-admin-db.sql` (`CREATE DATABASE admin;`) as `/docker-entrypoint-initdb.d/02-admin-db.sql`; `deploy.sh` creates the database on an existing volume, as it does `sapi`. SAPI's `MWP_ADMIN_API_URL: http://admin:8080` is already set.

### 12.4 Replacing the VM crontab

Once Admin runs on the VM, `stock-assistant-pipeline-intelligence/scripts/deploy/crontab.txt` keeps only the run sampler's lines: its crawl, HK Stock List sync and Morning Brief refresh lines are Admin's seed jobs (§5), and `trigger_crawl.sh`'s HKEX window chaining is `CrawlHandler.windowFrom()` (§10.2).
