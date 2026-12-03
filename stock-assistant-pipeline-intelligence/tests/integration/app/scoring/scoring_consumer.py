import asyncio
import collections
import contextlib
import functools
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
import redis.asyncio
import redis.exceptions
import structlog

from app import layer_tasks, main
from app.common.error_categories import ErrorCategory
from app.llm import vertex_adapter
from app.llm.adapter import LLMAdapter, StructuredLLMResponse
from app.llm.errors import LLMError, LLMProviderError, LLMSchemaViolationError
from app.models.event import BriefSummary
from app.models.event_score import LLMScore
from tests.integration.conftest import REFUSED_URL, Infra

pytestmark = [pytest.mark.live, pytest.mark.timeout(120)]

SCORING_ENV = {
    "SCORING_BATCH_TIMEOUT_MS": "200",
    "SCORING_MAX_CONCURRENT": "2",
    "REDIS_RECONNECT_INTERVAL_S": "1",
    "TOTAL_ACTIVE_SOURCES_DEFAULT": "4",
}
POLL_INTERVAL_S = 0.05
# A fixed aggregation time for every seeded Event.
T0 = datetime(2026, 9, 8, 3, 0, tzinfo=UTC)
# The reference Event E1's constituents: (source_name, sentiment_label, sentiment_score).
E1_CONSTITUENTS = [("HKEX", "POSITIVE", 0.8), ("MINGPAO", "NEGATIVE", 0.4)]
_INSERT_ENTITY_EVENT_SQL = """
    INSERT INTO entity_events (
        entity_event_id, exchange, source_url, source_name, published_at, stock_code,
        event_type_primary, sentiment_label, sentiment_score, headline, entity_summary,
        additional_outcome, metadata, created_at, updated_at
    )
    VALUES ($1, 'HKEX', $2, $6, $3, '00700', 'EARNINGS', $7, $8, $9, $10, $4, $5, $3, $3)
"""
_INSERT_EVENT_SQL = """
    INSERT INTO events (
        event_id, exchange, stock_code, event_type_primary, event_type_secondary, source_list,
        first_seen_at, last_seen_at, brief_summary, aggregation_updated_at,
        published_aggregation_updated_at, updated_at, created_at
    )
    VALUES ($1, 'HKEX', '00700', 'EARNINGS', '[]'::jsonb, $2, $3, $4, NULL, $5, $5, $5, $5)
"""
_INSERT_EVENT_ENTITY_MAP_SQL = """
    INSERT INTO event_entity_map (event_id, entity_event_id, created_at) VALUES ($1, $2, $3)
"""
_ADDITIONAL_OUTCOME = {
    "version": "v1.0.0",
    "output": {
        "company_name_zh": "騰訊控股",
        "company_name_en": "TENCENT",
        "event_type_secondary": None,
        "headline": "業績超預期",
        "entity_summary": "季度收入按年增長。",
    },
}


class ScoringProbe:
    """The test's own view of SAPI's storage: Events seeded as Aggregation writes them,
    stream:event_aggregated messages in, pending messages out, the cached source configuration.
    Database queries use a fresh connection each, so they survive a Postgres restart."""

    def __init__(self, infra: Infra, stream: redis.asyncio.Redis, state: redis.asyncio.Redis):
        self._database_url = infra.env()["DATABASE_URL"]
        self._stream = stream
        self._state = state

    async def seed(
        self,
        constituents: list[tuple[str, str, float]] | None = None,
        texts: list[tuple[str, str]] | None = None,
    ) -> uuid.UUID:
        """Store an Event of two EntityEvents, by default both MINGPAO POSITIVE 0.8, with its
        entity_events, events and event_entity_map rows; returns its event_id. texts are the
        constituents' (headline, entity_summary), by default the same for both."""
        constituents = constituents or [("MINGPAO", "POSITIVE", 0.8)] * 2
        texts = texts or [("業績超預期", "季度收入按年增長。")] * 2
        event_id = uuid.uuid4()
        published = [T0 - timedelta(hours=1), T0]
        entity_event_ids = [uuid.uuid4() for _ in published]
        # One entry per source, from its most recent report, as Aggregation writes it.
        latest = {
            source_name: (entity_event_id, published_at)
            for entity_event_id, published_at, (source_name, _, _) in zip(
                entity_event_ids, published, constituents, strict=True
            )
        }
        source_list = [
            {
                "source_name": source_name,
                "url": f"https://example.com/{entity_event_id}",
                "published_at": published_at.isoformat(),
            }
            for source_name, (entity_event_id, published_at) in sorted(latest.items())
        ]
        conn = await asyncpg.connect(self._database_url)
        try:
            async with conn.transaction():
                for (
                    entity_event_id,
                    published_at,
                    (source_name, label, score),
                    (headline, entity_summary),
                ) in zip(entity_event_ids, published, constituents, texts, strict=True):
                    await conn.execute(
                        _INSERT_ENTITY_EVENT_SQL,
                        entity_event_id,
                        f"https://example.com/{entity_event_id}",
                        published_at,
                        json.dumps(_ADDITIONAL_OUTCOME, ensure_ascii=False),
                        json.dumps({"cleaned_id": str(uuid.uuid4())}),
                        source_name,
                        label,
                        score,
                        headline,
                        entity_summary,
                    )
                await conn.execute(
                    _INSERT_EVENT_SQL,
                    event_id,
                    json.dumps(source_list),
                    published[0],
                    published[-1],
                    T0,
                )
                for entity_event_id in entity_event_ids:
                    await conn.execute(_INSERT_EVENT_ENTITY_MAP_SQL, event_id, entity_event_id, T0)
        finally:
            await conn.close()
        return event_id

    async def reaggregate(self, event_id: uuid.UUID, aggregation_updated_at: datetime) -> None:
        """Move the stored Event to a new merge state, as a later Aggregation flush does."""
        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute(
                "UPDATE events SET aggregation_updated_at = $2 WHERE event_id = $1",
                event_id,
                aggregation_updated_at,
            )
        finally:
            await conn.close()

    async def scores(self, event_id: uuid.UUID) -> list[asyncpg.Record]:
        """The Event's event_scores rows."""
        conn = await asyncpg.connect(self._database_url)
        try:
            return await conn.fetch("SELECT * FROM event_scores WHERE event_id = $1", event_id)
        finally:
            await conn.close()

    @contextlib.asynccontextmanager
    async def lock_event_scores(self, mode: str) -> AsyncIterator[None]:
        """Hold LOCK TABLE event_scores IN <mode> MODE on a separate connection until the
        block exits."""
        conn = await asyncpg.connect(self._database_url)
        try:
            async with conn.transaction():
                await conn.execute(f"LOCK TABLE event_scores IN {mode} MODE")
                yield
        finally:
            await conn.close()

    async def waiting_on_lock(self, query_prefix: str) -> bool:
        """Whether another session's statement starting with query_prefix is waiting on a
        lock."""
        conn = await asyncpg.connect(self._database_url)
        try:
            return bool(
                await conn.fetchval(
                    """
                    SELECT count(*) FROM pg_stat_activity
                    WHERE wait_event_type = 'Lock' AND ltrim(query, E' \n') LIKE $1 || '%'
                      AND pid <> pg_backend_pid()
                    """,
                    query_prefix,
                )
            )
        finally:
            await conn.close()

    async def brief_summary(self, event_id: uuid.UUID) -> dict[str, Any] | None:
        """The Event's stored brief_summary, or None if it has none."""
        conn = await asyncpg.connect(self._database_url)
        try:
            value = await conn.fetchval(
                "SELECT brief_summary FROM events WHERE event_id = $1", event_id
            )
        finally:
            await conn.close()
        return json.loads(value) if value is not None else None

    async def scored(self) -> list[dict[str, str]]:
        """The fields of every stream:event_scored entry, oldest first."""
        return [fields for _, fields in await self._stream.xrange("stream:event_scored")]

    async def truncate(self) -> None:
        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute("TRUNCATE event_scores, event_entity_map, events, entity_events")
        finally:
            await conn.close()

    async def add(self, event_id: uuid.UUID) -> str:
        """XADD a stream:event_aggregated message for event_id; returns its id."""
        message_id: str = await self._stream.xadd(
            "stream:event_aggregated", {"event_id": str(event_id), "v": "1"}
        )
        return message_id

    async def add_fields(self, fields: dict[str, str]) -> str:
        """XADD a stream:event_aggregated message with exactly these fields; returns its id."""
        message_id: str = await self._stream.xadd("stream:event_aggregated", fields)
        return message_id

    async def hold_as_ghost(self, *messages: dict[str, str]) -> list[str]:
        """XADD messages and read them as consumer ghost, so they are left pending the way a
        consumer that died would leave them (delivery count 1). Call before the app starts.
        Returns their stream ids."""
        with contextlib.suppress(redis.exceptions.ResponseError):  # the group already exists
            await self._stream.xgroup_create(
                "stream:event_aggregated", "sapi-scoring", id="0", mkstream=True
            )
        message_ids = [await self.add_fields(fields) for fields in messages]
        await self._stream.xreadgroup("sapi-scoring", "ghost", {"stream:event_aggregated": ">"})
        return message_ids

    async def dead_letters(self) -> list[dict[str, str]]:
        """The fields of every stream:scoring_dead_letter entry, oldest first."""
        entries = await self._stream.xrange("stream:scoring_dead_letter")
        return [fields for _id, fields in entries]

    async def pending(self) -> dict[str, int]:
        """{stream id: delivery count} of every delivered but un-ACKed message."""
        try:
            entries = await self._stream.xpending_range(
                "stream:event_aggregated", "sapi-scoring", "-", "+", 100
            )
        except redis.exceptions.ResponseError:  # the group does not exist yet
            return {}
        return {entry["message_id"]: entry["times_delivered"] for entry in entries}

    async def destroy_group(self) -> None:
        await self._stream.xgroup_destroy("stream:event_aggregated", "sapi-scoring")

    async def delivered(self) -> int:
        """How many messages the sapi-scoring group has read so far."""
        groups = await self._stream.xinfo_groups("stream:event_aggregated")
        return next(
            int(group["entries-read"] or 0) for group in groups if group["name"] == "sapi-scoring"
        )

    async def group_created(self) -> bool:
        try:
            groups = await self._stream.xinfo_groups("stream:event_aggregated")
        except redis.exceptions.ResponseError:  # the stream does not exist yet
            return False
        return [group["name"] for group in groups] == ["sapi-scoring"]

    async def source_config(self) -> dict[str, str]:
        """Every field of source:config; empty if the key does not exist."""
        fields: dict[str, str] = await self._state.hgetall("source:config")
        return fields

    async def source_config_ttl(self) -> int:
        """source:config's remaining TTL in seconds; -2 if the key does not exist."""
        ttl: int = await self._state.ttl("source:config")
        return ttl

    async def reconnect(self) -> None:
        """Drop the probe's Redis connections, e.g. after a Redis restart."""
        await self._stream.connection_pool.disconnect()
        await self._state.connection_pool.disconnect()


@pytest.fixture
async def probe(infra: Infra) -> AsyncIterator[ScoringProbe]:
    stream = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_stream.port}/0", decode_responses=True
    )
    state = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_state.port}/0", decode_responses=True
    )
    await stream.flushall()
    await state.flushall()
    scoring_probe = ScoringProbe(infra, stream, state)
    await scoring_probe.truncate()
    yield scoring_probe
    await stream.aclose()
    await state.aclose()


SUMMARY = BriefSummary(
    summary_short="騰訊業績超預期",
    summary_full="騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
    key_numbers=["收入增長 12%"],
)
LLM_SCORE = LLMScore(stock_impact_score=3.0, adjustment_reason="業績勝預期")


class FakeLLMAdapter(LLMAdapter):
    """Stands in for Vertex AI: a BriefSummary call answers SUMMARY and an LLMScore call
    answers score, unless errors holds an error for that output schema's name, which it raises.
    calls counts the calls per output schema name; started is set once a call starts. A call
    waits for release when it is set, then for delay_s, then runs hooks[schema name] when it
    is set, before answering."""

    def __init__(self) -> None:
        self.errors: dict[str, LLMError] = {}
        self.score = LLM_SCORE
        self.hooks: dict[str, Callable[[], Awaitable[None]]] = {}
        self.calls: collections.Counter[str] = collections.Counter()
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.delay_s = 0.0

    async def generate_structured(self, messages, output_schema, generation_config):
        name = output_schema.__name__
        self.calls[name] += 1
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        await asyncio.sleep(self.delay_s)
        if name in self.hooks:
            await self.hooks[name]()
        if name in self.errors:
            raise self.errors[name]
        output = SUMMARY if output_schema is BriefSummary else self.score
        return StructuredLLMResponse(
            output=output.model_copy(), input_tokens=800, output_tokens=120, latency_ms=10
        )

    async def close(self) -> None:
        pass


@pytest.fixture
def fake_llm(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> FakeLLMAdapter:
    """Unless the case is marked vertex, make the app's lifespan register a FakeLLMAdapter
    instead of the Vertex AI adapter."""
    fake = FakeLLMAdapter()
    if request.node.get_closest_marker("vertex") is None:

        def create_llm_adapter(config: object) -> FakeLLMAdapter:
            monkeypatch.setattr(vertex_adapter, "_llm_adapter", fake)
            return fake

        monkeypatch.setattr(main, "create_llm_adapter", create_llm_adapter)
    return fake


@pytest.fixture
def start_scoring(
    start_app: Callable[..., object], hkex_urls: Callable[..., None], fake_llm: FakeLLMAdapter
) -> Callable[..., object]:
    """start_app() with test timings and, unless the case is marked vertex, FakeLLMAdapter;
    the HK Stock List is never needed, so HKEX is refused."""
    hkex_urls(every=REFUSED_URL)
    return functools.partial(start_app, **SCORING_ENV)


async def _wait_for(condition: Callable[[], Awaitable[bool]], timeout_s: float) -> None:
    """Poll condition until it holds; fails the test after timeout_s."""
    started = time.monotonic()
    while not await condition():
        if time.monotonic() - started > timeout_s:
            pytest.fail(f"condition not met within {timeout_s}s")
        await asyncio.sleep(POLL_INTERVAL_S)


async def _wait_acked(probe: ScoringProbe, count: int) -> None:
    """Wait until the group has read count messages and none of them is pending."""

    async def acked() -> bool:
        return await probe.delivered() == count and not await probe.pending()

    await _wait_for(acked, 10)


async def start_acks_loaded_event(start_scoring, probe):
    """Starting with no stream:event_aggregated, the layer creates its group; a message for a
    stored Event is ACKed."""
    event_id = await probe.seed()

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        await _wait_acked(probe, 1)


async def start_acks_missing_event(start_scoring, probe):
    """A message for an Event with no events row is ACKed, and the next one is scored as
    usual."""
    event_id = await probe.seed()

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(uuid.uuid4())
        await _wait_acked(probe, 1)
        await probe.add(event_id)
        await _wait_acked(probe, 2)


async def start_postgres_down_left_pending(start_scoring, probe, infra):
    """With Postgres down, the Event can't be loaded: its message is left pending and the layer
    keeps running. Once Postgres is back, a new message is ACKed without a restart."""
    failed_event_id = await probe.seed()
    event_id = await probe.seed()

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        layer_task = layer_tasks.get_layer_tasks()["scoring"]
        infra.postgres.stop()
        failed_id = await probe.add(failed_event_id)
        await asyncio.sleep(3)

        assert await probe.pending() == {failed_id: 1}
        assert not layer_task.done()

        infra.postgres.restore()
        await probe.add(event_id)

        async def only_failed_pending() -> bool:
            return await probe.delivered() == 2 and await probe.pending() == {failed_id: 1}

        await _wait_for(only_failed_pending, 10)
        assert layer_tasks.get_layer_tasks()["scoring"] is layer_task
        assert not layer_task.done()


async def start_stream_redis_outage_recovers(start_scoring, probe, infra):
    """While the stream Redis is down the layer keeps running; once it is back, a new message
    is ACKed on the same layer Task."""
    event_id = await probe.seed()

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        layer_task = layer_tasks.get_layer_tasks()["scoring"]
        infra.redis_stream.stop()
        await asyncio.sleep(4)

        assert not layer_task.done()

        infra.redis_stream.restore()
        await probe.reconnect()
        await probe.add(event_id)
        await _wait_acked(probe, 1)

        assert layer_tasks.get_layer_tasks()["scoring"] is layer_task
        assert not layer_task.done()


async def start_crash_restarted(start_scoring, probe):
    """A consumer that crashes on a real Redis error is reported by GET /v1/health until it
    restarts on its own, on the same consumer, and the restarted consumer scores messages."""
    event_id = await probe.seed()

    with structlog.testing.capture_logs() as logs:
        async with start_scoring(LAYER_RESTART_DELAY_S="2") as client:
            await _wait_for(probe.group_created, 5)
            crashed_task = layer_tasks.get_layer_tasks()["scoring"]
            consumer = crashed_task.get_coro().cr_frame.f_locals["self"]
            await probe.destroy_group()

            async def crashed() -> bool:
                return any(log["event"] == "layer_task_crashed" for log in logs)

            await _wait_for(crashed, 5)
            while_crashed = await asyncio.wait_for(client.get("/v1/health"), 10)

            await _wait_for(probe.group_created, 5)
            restarted = await asyncio.wait_for(client.get("/v1/health"), 10)
            restarted_task = layer_tasks.get_layer_tasks()["scoring"]
            await probe.add(event_id)
            await _wait_scored(probe, event_id, 1)

            assert not restarted_task.done()
            assert restarted_task.get_coro().cr_frame.f_locals["self"] is consumer

    crash_logs = [log for log in logs if log["event"] == "layer_task_crashed"]
    assert len(crash_logs) == 1
    assert crash_logs[0]["log_level"] == "critical"
    assert crash_logs[0]["layer"] == "scoring"
    crash = crash_logs[0]["exc_info"]
    assert isinstance(crash, ExceptionGroup)
    assert [type(exc) for exc in crash.exceptions] == [redis.exceptions.ResponseError]
    assert crashed_task.done()
    assert not crashed_task.cancelled()
    assert restarted_task is not crashed_task
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]
    # HKEX is refused on purpose, so the HK Stock List is not ready.
    other_layers = {"entity_analysis": "ok", "aggregation": "ok", "cache": "error"}
    assert while_crashed.status_code == 503
    assert while_crashed.json() == {
        "status": "unhealthy",
        "database": "ok",
        "redis_stream": "ok",
        "redis_state": "ok",
        "hk_stock_list": "not_ready",
        "layers": {"scoring": "error", **other_layers},
    }
    assert restarted.status_code == 503
    assert restarted.json() == {
        **while_crashed.json(),
        "layers": {"scoring": "ok", **other_layers},
    }


async def _wait_scored(probe: ScoringProbe, event_id: uuid.UUID, count: int) -> asyncpg.Record:
    """Wait until stream:event_scored holds count entries and the stream:event_aggregated
    messages are all ACKed; returns the Event's one event_scores row."""

    async def announced() -> bool:
        return len(await probe.scored()) == count and not await probe.pending()

    await _wait_for(announced, 10)
    rows = await probe.scores(event_id)
    assert len(rows) == 1
    return rows[0]


def _fused_score(row: asyncpg.Record) -> float:
    """The final score Score Fusion gives the row's own rule score, direction and LLM score."""
    return abs(row["direction"] * row["base_rule_score"] * 0.67 + row["stock_impact_score"] * 0.66)


@pytest.mark.parametrize(
    ("answer", "llm_score", "direction", "llm_fallback"),
    [
        pytest.param(LLM_SCORE, LLM_SCORE, 1, False, id="positive"),
        pytest.param(
            LLMScore(stock_impact_score=-2.0, adjustment_reason="盈利遜預期"),
            LLMScore(stock_impact_score=-2.0, adjustment_reason="盈利遜預期"),
            -1,
            False,
            id="negative",
        ),
        pytest.param(
            LLMSchemaViolationError("bad json", category=ErrorCategory.LLM),
            LLMScore(stock_impact_score=0.0, adjustment_reason=""),
            1,
            True,
            id="schema_violation_fallback",
        ),
    ],
)
async def start_scores_fresh_event(
    start_scoring, probe, fake_llm, answer, llm_score, direction, llm_fallback
):
    """
    E1 (EARNINGS, HKEX POSITIVE 0.8, MINGPAO NEGATIVE 0.4) with the tier weights HKEX 9.0 and
    MINGPAO 6.0 and 4 active sources: event type 9.0, authority 9.0, strength 6.4, heat 5.0, so
    base 6.41. The LLM's score is fused into the stored score, its sign giving the direction;
    an answer that doesn't fit the schema falls back to 0, so the weighted sentiment 0.32 gives
    direction 1.
    """
    if isinstance(answer, LLMError):
        fake_llm.errors["LLMScore"] = answer
    else:
        fake_llm.score = answer
    event_id = await probe.seed(E1_CONSTITUENTS)

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        row = await _wait_scored(probe, event_id, 1)

    assert row["base_rule_score"] == pytest.approx(6.41, abs=1e-6)
    assert row["stock_impact_score"] == llm_score.stock_impact_score
    assert row["direction"] == direction
    assert row["abs_final_score"] == pytest.approx(_fused_score(row), abs=1e-6)
    assert row["llm_fallback"] is llm_fallback
    assert row["scored_aggregation_updated_at"] == T0
    rule_score_detail = json.loads(row["rule_score_detail"])
    assert rule_score_detail["version"] == "v1.0.0"
    assert rule_score_detail["output"] == {
        "event_type_score": pytest.approx(9.0, abs=1e-6),
        "source_authority_score": pytest.approx(9.0, abs=1e-6),
        "sentiment_strength_score": pytest.approx(6.4, abs=1e-6),
        "source_heat_score": pytest.approx(5.0, abs=1e-6),
    }
    assert json.loads(row["llm_score_detail"]) == {
        "version": "v1.0.0",
        "output": llm_score.model_dump(),
    }
    assert fake_llm.calls == {"BriefSummary": 1, "LLMScore": 1}
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]
    assert await probe.pending() == {}


async def start_rescore_keeps_one_row(start_scoring, probe):
    """Re-scoring an Event after a new merge state updates its one row in place."""
    event_id = await probe.seed(E1_CONSTITUENTS)
    t1 = T0 + timedelta(minutes=5)

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        first = await _wait_scored(probe, event_id, 1)
        await probe.reaggregate(event_id, t1)
        await probe.add(event_id)
        second = await _wait_scored(probe, event_id, 2)

    assert second["score_id"] == first["score_id"]
    assert second["created_at"] == first["created_at"]
    assert second["scored_at"] > first["scored_at"]
    assert second["scored_aggregation_updated_at"] == t1
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}] * 2
    assert await probe.pending() == {}


async def start_duplicate_message_republished(start_scoring, probe, fake_llm):
    """A second message for a version already scored announces it again without summarizing
    or writing anything."""
    event_id = await probe.seed(E1_CONSTITUENTS)

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        first = await _wait_scored(probe, event_id, 1)
        await probe.add(event_id)
        second = await _wait_scored(probe, event_id, 2)

    assert dict(second) == dict(first)
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}] * 2
    assert fake_llm.calls == {"BriefSummary": 1, "LLMScore": 1}
    assert await probe.pending() == {}


async def start_reaggregated_before_write_not_scored(start_scoring, probe):
    """An Event re-aggregated while it is being scored, before its score is written, gets no
    score and is not announced; the message is ACKed."""
    event_id = await probe.seed(E1_CONSTITUENTS)

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        # Holds the scorer at its read of event_scores, before its summary and score.
        async with probe.lock_event_scores("ACCESS EXCLUSIVE"):
            await probe.add(event_id)
            await _wait_for(
                functools.partial(probe.waiting_on_lock, "SELECT scored_aggregation_updated_at"),
                10,
            )
            await probe.reaggregate(event_id, T0 + timedelta(minutes=9))
        await _wait_acked(probe, 1)

    assert await probe.scores(event_id) == []
    assert await probe.scored() == []


async def start_reaggregated_at_write_not_scored(start_scoring, probe):
    """An Event re-aggregated while its score is being written keeps its earlier score, and
    the new one is not announced; the message is ACKed."""
    event_id = await probe.seed(E1_CONSTITUENTS)
    t1 = T0 + timedelta(minutes=1)

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        first = await _wait_scored(probe, event_id, 1)
        await probe.reaggregate(event_id, t1)
        # Reads pass and writes wait, so the scorer is held at its score write.
        async with probe.lock_event_scores("EXCLUSIVE"):
            await probe.add(event_id)
            await _wait_for(
                functools.partial(probe.waiting_on_lock, "INSERT INTO event_scores"), 10
            )
            await probe.reaggregate(event_id, T0 + timedelta(minutes=2))
        await _wait_acked(probe, 2)

    [row] = await probe.scores(event_id)
    assert dict(row) == dict(first)
    assert row["scored_aggregation_updated_at"] == T0
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]


CLAIM_TIMEOUT_S = 1
RECLAIM_ENV = {"STREAM_CLAIM_TIMEOUT_MS": "1000", "SCORING_MAX_RETRY": "3"}
# Enough retries that an outage of a few claim timeouts can't use them up.
MANY_RETRIES_ENV = {**RECLAIM_ENV, "SCORING_MAX_RETRY": "20"}


def _dead_lettered(logs: list[MutableMapping[str, Any]]) -> list[tuple[object, ...]]:
    """(log_level, message_id, delivery_count, reason) of each Scoring dead-letter record."""
    return [
        (log["log_level"], log["message_id"], log["delivery_count"], log["reason"])
        for log in logs
        if log["event"] == "message_dead_lettered"
        and log["dead_letter_stream"] == "stream:scoring_dead_letter"
    ]


def _assert_dead_letter(
    fields: dict[str, str],
    message_id: str,
    original: dict[str, str],
    delivery_count: int,
    started: datetime,
) -> None:
    """fields is the dead-letter entry for message_id, whose original fields were original."""
    assert set(fields) == {"message_id", "fields", "delivery_count", "failed_at", "v"}
    assert fields["message_id"] == message_id
    assert json.loads(fields["fields"]) == original
    assert fields["delivery_count"] == str(delivery_count)
    assert fields["v"] == "1"
    failed_at = datetime.fromisoformat(fields["failed_at"])
    assert failed_at.tzinfo == UTC
    assert started <= failed_at <= datetime.now(UTC)


async def start_reclaimed_until_cause_clears(start_scoring, probe, infra):
    """A message whose scoring fails (here Postgres down) stays pending and is reclaimed every
    claim timeout; once the cause clears, the same message is scored and ACKed without a new
    message, and without being dead-lettered."""
    event_id = await probe.seed(E1_CONSTITUENTS)

    with structlog.testing.capture_logs() as logs:
        async with start_scoring(**MANY_RETRIES_ENV):
            await _wait_for(probe.group_created, 5)
            infra.postgres.stop()
            message_id = await probe.add(event_id)

            async def reclaimed() -> bool:
                return (await probe.pending()).get(message_id, 0) >= 2

            await _wait_for(reclaimed, 15)
            infra.postgres.restore()
            await _wait_scored(probe, event_id, 1)

    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]
    assert await probe.dead_letters() == []
    assert _dead_lettered(logs) == []


async def start_retries_exhausted_dead_lettered(start_scoring, probe, infra):
    """A message that keeps failing (here Postgres down) is dead-lettered with its original
    fields once delivered SCORING_MAX_RETRY times, then ACKed, and is never scored."""
    event_id = await probe.seed(E1_CONSTITUENTS)
    started = datetime.now(UTC)

    with structlog.testing.capture_logs() as logs:
        async with start_scoring(**RECLAIM_ENV):
            await _wait_for(probe.group_created, 5)
            infra.postgres.stop()
            message_id = await probe.add(event_id)

            async def dead_lettered() -> bool:
                return bool(await probe.dead_letters())

            await _wait_for(dead_lettered, 20)
            infra.postgres.restore()
            await asyncio.sleep(2 * CLAIM_TIMEOUT_S)  # two more sweeps
            scores = await probe.scores(event_id)

    [dead_letter] = await probe.dead_letters()
    _assert_dead_letter(dead_letter, message_id, {"event_id": str(event_id), "v": "1"}, 3, started)
    assert await probe.pending() == {}
    assert _dead_lettered(logs) == [("warning", message_id, 3, "retries_exhausted")]
    assert scores == []
    assert await probe.scored() == []


@pytest.mark.parametrize(
    "reclaimed",
    [pytest.param(False, id="read_path"), pytest.param(True, id="reclaim_path")],
)
async def start_malformed_messages_dead_lettered(start_scoring, probe, reclaimed):
    """Messages this layer can never process are dead-lettered with their original fields and
    ACKed without being scored, on either path; the valid message in their batch is scored."""
    event_id = await probe.seed(E1_CONSTITUENTS)
    malformed = [
        {"event_id": "not-a-uuid", "v": "1"},
        {"v": "1"},
        {"event_id": str(event_id), "v": "2"},
        {"event_id": str(event_id)},
    ]
    valid = {"event_id": str(event_id), "v": "1"}
    started = datetime.now(UTC)

    with structlog.testing.capture_logs() as logs:
        if reclaimed:
            *malformed_ids, _valid_id = await probe.hold_as_ghost(*malformed, valid)
            async with start_scoring(**RECLAIM_ENV):
                await _wait_scored(probe, event_id, 1)
        else:
            async with start_scoring(**RECLAIM_ENV):
                await _wait_for(probe.group_created, 5)
                malformed_ids = [await probe.add_fields(fields) for fields in malformed]
                await probe.add_fields(valid)
                await _wait_scored(probe, event_id, 1)

    delivery_count = 2 if reclaimed else 1
    # A batch's messages are handled concurrently, so their dead letters come in no fixed order.
    dead_letters = {fields["message_id"]: fields for fields in await probe.dead_letters()}
    assert len(dead_letters) == len(malformed)
    for message_id, original in zip(malformed_ids, malformed, strict=True):
        _assert_dead_letter(dead_letters[message_id], message_id, original, delivery_count, started)
    assert sorted(_dead_lettered(logs)) == sorted(
        ("warning", message_id, delivery_count, "malformed") for message_id in malformed_ids
    )
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]
    assert await probe.pending() == {}


# Brief summaries. E1's HKEX constituent (published an hour before MINGPAO's) carries the
# highest source weight, so its headline is the extractive fallback.
E1_TEXTS = [("騰訊公布季度業績", "騰訊公布季度業績。"), ("騰訊盈利勝預期", "騰訊盈利勝市場預期。")]
# Realistic constituent texts for the cases that call the real Vertex AI.
E1_REAL_TEXTS = [
    (
        "騰訊第三季收入增15%",
        "騰訊控股公佈第三季業績，收入按年增長15%至1,670億元人民幣，非國際財務報告準則盈利按年增長19%至530億元，增值服務及廣告收入均錄得雙位數增長。",  # noqa: RUF001
    ),
    (
        "騰訊盈利勝市場預期",
        "騰訊季度盈利勝市場預期，遊戲及廣告業務表現強勁，管理層表示將繼續加大人工智能投資，並維持股份回購計劃。",  # noqa: RUF001
    ),
]
VERTEX_WAIT_S = 60
# A failed Vertex AI call (a rare 504, or a rate limit that lasts for a while) is retried every
# 15 s, as in production, so one bad response doesn't decide the case: up to 5 calls (the 6th
# delivery is dead-lettered) within the wait.
VERTEX_RETRY_ENV = {"STREAM_CLAIM_TIMEOUT_MS": "15000", "SCORING_MAX_RETRY": "6"}
VERTEX_RETRY_WAIT_S = 100
# A project id the developer's credentials cannot access: Vertex AI answers 403.
INACCESSIBLE_VERTEX_PROJECT = "sapi-it-no-access-7f3a9c"


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


async def start_brief_summary_stored(start_scoring, probe, fake_llm):
    """E1's summary is stored for the merge state it was made for, and the message is ACKed."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_TEXTS)

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        await _wait_scored(probe, event_id, 1)

    assert await probe.brief_summary(event_id) == {
        "version": "v1.0.0",
        "aggregation_updated_at": "2026-09-08T03:00:00+00:00",
        "fallback": False,
        "output": {
            "summary_short": "騰訊業績超預期",
            "summary_full": "騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
            "key_numbers": ["收入增長 12%"],
        },
    }
    assert fake_llm.calls == {"BriefSummary": 1, "LLMScore": 1}
    assert await probe.pending() == {}


async def start_brief_summary_schema_violation_fallback(start_scoring, probe, fake_llm):
    """An answer that doesn't fit the schema stores the highest-weight source's headline, and
    the Event is still scored."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_TEXTS)
    fake_llm.errors["BriefSummary"] = LLMSchemaViolationError(
        "bad json", category=ErrorCategory.LLM
    )

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        await _wait_scored(probe, event_id, 1)

    assert await probe.brief_summary(event_id) == {
        "version": "v1.0.0",
        "aggregation_updated_at": "2026-09-08T03:00:00+00:00",
        "fallback": True,
        "output": {
            "summary_short": "騰訊公布季度業績",
            "summary_full": "騰訊公布季度業績",
            "key_numbers": [],
        },
    }
    assert fake_llm.calls == {"BriefSummary": 1, "LLMScore": 1}
    assert await probe.pending() == {}


@pytest.mark.vertex
async def start_brief_summary_real_vertex(start_scoring, probe):
    """The real Vertex AI summarizes E1 within the business limits, in Chinese."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_REAL_TEXTS)

    async with start_scoring(**VERTEX_RETRY_ENV):
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)

        async def summarized() -> bool:
            return await probe.brief_summary(event_id) is not None and not await probe.pending()

        await _wait_for(summarized, VERTEX_RETRY_WAIT_S)

    brief_summary = await probe.brief_summary(event_id)
    assert brief_summary is not None
    assert set(brief_summary) == {"version", "aggregation_updated_at", "fallback", "output"}
    assert brief_summary["version"] == "v1.0.0"
    assert brief_summary["aggregation_updated_at"] == "2026-09-08T03:00:00+00:00"
    assert brief_summary["fallback"] is False
    output = brief_summary["output"]
    assert set(output) == {"summary_short", "summary_full", "key_numbers"}
    assert 0 < len(output["summary_short"]) <= 30
    assert 0 < len(output["summary_full"]) <= 150
    assert len(output["key_numbers"]) <= 3
    assert _has_cjk(output["summary_short"])
    assert _has_cjk(output["summary_full"])
    assert await probe.pending() == {}


@pytest.mark.vertex
async def start_brief_summary_llm_failure_left_pending(start_scoring, probe):
    """A failed Vertex AI call stores nothing and leaves the message pending; the next message
    is still handled."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_REAL_TEXTS)

    async with start_scoring(VERTEX_AI_PROJECT=INACCESSIBLE_VERTEX_PROJECT):
        await _wait_for(probe.group_created, 5)
        failing_id = await probe.add(event_id)
        await probe.add(uuid.uuid4())  # a missing Event: ACKed without an LLM call

        async def only_failing_pending() -> bool:
            return await probe.delivered() == 2 and await probe.pending() == {failing_id: 1}

        await _wait_for(only_failing_pending, VERTEX_WAIT_S)

    assert await probe.brief_summary(event_id) is None
    assert await probe.scores(event_id) == []
    assert await probe.scored() == []


# The concurrency cap against the real Vertex AI.
LIVE_VERTEX_CAP_ENV = {**VERTEX_RETRY_ENV, "RATE_LIMIT_BACKOFF_S": "3"}


@pytest.mark.vertex
@pytest.mark.timeout(180)
async def start_concurrency_capped_live_vertex(start_scoring, probe, counting_llm):
    """Against the real Vertex AI, no more than SCORING_MAX_CONCURRENT calls run at once and the
    cap is reached; every Event gets its summary and score, a rate-limited one by the reclaim
    loop."""
    event_ids = [await probe.seed(E1_CONSTITUENTS, E1_REAL_TEXTS) for _ in range(6)]

    async with start_scoring(**LIVE_VERTEX_CAP_ENV):
        await _wait_for(probe.group_created, 5)
        for event_id in event_ids:
            await probe.add(event_id)

        async def all_scored() -> bool:
            return len(await probe.scored()) == 6 and not await probe.pending()

        await _wait_for(all_scored, 120)

    for event_id in event_ids:
        assert await probe.brief_summary(event_id) is not None
        assert len(await probe.scores(event_id)) == 1
    assert counting_llm().peak_in_flight == 2


# Source weights from Admin. Admin's success answer gives E1 authority 8.0 (HKEX), strength
# (0.8 * 8 + 0.4 * 7) / 15 * 10 = 6.133333 and heat 2 of 5 sources = 4.0, so base 6.02.
ADMIN_ENV = {"SOURCE_CONFIG_TTL_S": "60", "HTTP_TIMEOUT_S": "1"}
ADMIN_SOURCE_CONFIG = {
    "HKEX": "8.0",
    "MINGPAO": "7.0",
    "AASTOCKS": "6.0",
    "YAHOO_HK": "6.0",
    "NEWSRC": "5.0",
}
E1_ADMIN_RULE_SCORE = {
    "event_type_score": pytest.approx(9.0, abs=1e-6),
    "source_authority_score": pytest.approx(8.0, abs=1e-6),
    "sentiment_strength_score": pytest.approx(6.133333, abs=1e-6),
    "source_heat_score": pytest.approx(4.0, abs=1e-6),
}


def _rule_score_output(row: asyncpg.Record) -> dict[str, float]:
    output: dict[str, float] = json.loads(row["rule_score_detail"])["output"]
    return output


async def start_source_weights_cold_key_fetched_from_admin(start_scoring, probe, stub_admin):
    """With nothing cached, Admin's weights score the Event, and its whole answer is cached for
    SOURCE_CONFIG_TTL_S."""
    event_id = await probe.seed(E1_CONSTITUENTS)

    async with start_scoring(**ADMIN_ENV, MWP_ADMIN_API_URL=stub_admin.url):
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        row = await _wait_scored(probe, event_id, 1)

        assert _rule_score_output(row) == E1_ADMIN_RULE_SCORE
        assert row["base_rule_score"] == pytest.approx(6.02, abs=1e-6)
        assert await probe.source_config() == ADMIN_SOURCE_CONFIG
        assert 50 < await probe.source_config_ttl() <= 60
        assert stub_admin.requests == 1
        assert await probe.pending() == {}


async def start_source_weights_warm_key_no_admin_call(start_scoring, probe, stub_admin):
    """Once cached, the weights are served without calling Admin again."""
    first_id = await probe.seed(E1_CONSTITUENTS)
    second_id = await probe.seed(E1_CONSTITUENTS)

    async with start_scoring(**ADMIN_ENV, MWP_ADMIN_API_URL=stub_admin.url):
        await _wait_for(probe.group_created, 5)
        await probe.add(first_id)
        first = await _wait_scored(probe, first_id, 1)
        await probe.add(second_id)
        second = await _wait_scored(probe, second_id, 2)

    assert _rule_score_output(second) == _rule_score_output(first) == E1_ADMIN_RULE_SCORE
    assert stub_admin.requests == 1


async def start_source_weights_expired_key_refreshed(start_scoring, probe, stub_admin):
    """A configuration that expired between two Events is fetched again, never served as empty
    weights."""
    first_id = await probe.seed(E1_CONSTITUENTS)
    second_id = await probe.seed(E1_CONSTITUENTS)

    async with start_scoring(
        **{**ADMIN_ENV, "SOURCE_CONFIG_TTL_S": "2"}, MWP_ADMIN_API_URL=stub_admin.url
    ):
        await _wait_for(probe.group_created, 5)
        await probe.add(first_id)
        await _wait_scored(probe, first_id, 1)

        async def expired() -> bool:
            return await probe.source_config() == {}

        await _wait_for(expired, 5)
        await probe.add(second_id)
        second = await _wait_scored(probe, second_id, 2)

    assert _rule_score_output(second) == E1_ADMIN_RULE_SCORE
    assert stub_admin.requests == 2


@pytest.mark.parametrize("admin", ["error", "empty", "refused", "unresponsive"])
async def start_source_weights_admin_unavailable_tier_fallback(
    start_scoring, probe, stub_admin, black_hole_url, admin
):
    """Without a usable answer from Admin, the Event is scored with the tier weights (HKEX 9.0,
    MINGPAO 6.0) and TOTAL_ACTIVE_SOURCES_DEFAULT, nothing is cached, and the message is ACKed."""
    event_id = await probe.seed(E1_CONSTITUENTS)
    urls = {"error": stub_admin.url, "empty": stub_admin.url, "refused": REFUSED_URL}
    stub_admin.mode = admin if admin in ("error", "empty") else "success"

    async with start_scoring(**ADMIN_ENV, MWP_ADMIN_API_URL=urls.get(admin, black_hole_url)):
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        row = await _wait_scored(probe, event_id, 1)

    assert _rule_score_output(row) == {
        "event_type_score": pytest.approx(9.0, abs=1e-6),
        "source_authority_score": pytest.approx(9.0, abs=1e-6),
        "sentiment_strength_score": pytest.approx(6.4, abs=1e-6),
        "source_heat_score": pytest.approx(5.0, abs=1e-6),
    }
    assert await probe.source_config() == {}
    assert await probe.pending() == {}


async def start_source_weights_state_redis_down_left_pending(
    start_scoring, probe, stub_admin, infra
):
    """With the state Redis down, an Event is neither scored with fallback weights nor sent to
    Admin: its message is left pending. Once the state Redis is back, the next Event is scored
    without a restart."""
    warm_id = await probe.seed(E1_CONSTITUENTS)
    failed_event_id = await probe.seed(E1_CONSTITUENTS)
    event_id = await probe.seed(E1_CONSTITUENTS)

    async with start_scoring(**ADMIN_ENV, MWP_ADMIN_API_URL=stub_admin.url):
        await _wait_for(probe.group_created, 5)
        await probe.add(warm_id)
        await _wait_scored(probe, warm_id, 1)
        infra.redis_state.stop()
        failed_id = await probe.add(failed_event_id)
        await asyncio.sleep(3)

        assert await probe.scores(failed_event_id) == []
        assert await probe.pending() == {failed_id: 1}
        assert stub_admin.requests == 1

        infra.redis_state.restore()
        await probe.reconnect()
        await probe.add(event_id)

        async def scored_beside_failed() -> bool:
            return len(await probe.scored()) == 2 and await probe.pending() == {failed_id: 1}

        await _wait_for(scored_beside_failed, 10)

    [row] = await probe.scores(event_id)
    assert _rule_score_output(row) == E1_ADMIN_RULE_SCORE
    assert await probe.scores(failed_event_id) == []


async def start_source_weights_refresh_replaces_config(start_scoring, probe, stub_admin):
    """A refresh replaces the cached configuration with Admin's new answer: a source Admin no
    longer lists is gone, and the new one is served."""
    warm_id = await probe.seed(E1_CONSTITUENTS)
    event_id = await probe.seed([("OTHERSRC", "POSITIVE", 0.8)] * 2)

    async with start_scoring(**ADMIN_ENV, MWP_ADMIN_API_URL=stub_admin.url):
        await _wait_for(probe.group_created, 5)
        await probe.add(warm_id)
        await _wait_scored(probe, warm_id, 1)
        stub_admin.mode = "reduced"
        await probe.add(event_id)
        row = await _wait_scored(probe, event_id, 2)

        assert await probe.source_config() == {
            "HKEX": "8.0",
            "MINGPAO": "7.0",
            "AASTOCKS": "6.0",
            "YAHOO_HK": "6.0",
            "OTHERSRC": "5.5",
        }
        assert 50 < await probe.source_config_ttl() <= 60
    assert _rule_score_output(row)["source_authority_score"] == pytest.approx(5.5, abs=1e-6)
    assert stub_admin.requests == 2
    assert await probe.pending() == {}


# Brief summary salvage and reuse.
# E1's summary as stored for T0 from the fake's answer.
E1_STORED_SUMMARY = {
    "version": "v1.0.0",
    "aggregation_updated_at": "2026-09-08T03:00:00+00:00",
    "fallback": False,
    "output": {
        "summary_short": "騰訊業績超預期",
        "summary_full": "騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
        "key_numbers": ["收入增長 12%"],
    },
}


class StateRedisUser:
    """A state Redis user the app can connect as (url), so a case can deny it HLEN alone while
    every other command keeps working."""

    def __init__(self, infra: Infra, state: redis.asyncio.Redis) -> None:
        self.url = f"redis://sapi_test:pw@127.0.0.1:{infra.redis_state.port}/0"
        self._state = state

    async def deny_hlen(self) -> None:
        await self._state.execute_command("ACL", "SETUSER", "sapi_test", "-hlen")

    async def allow_hlen(self) -> None:
        await self._state.execute_command("ACL", "SETUSER", "sapi_test", "+hlen")


@pytest.fixture
async def state_user(infra: Infra) -> AsyncIterator[StateRedisUser]:
    state = redis.asyncio.Redis.from_url(f"redis://127.0.0.1:{infra.redis_state.port}/0")
    await state.execute_command("ACL", "SETUSER", "sapi_test", "on", ">pw", "~*", "&*", "+@all")
    yield StateRedisUser(infra, state)
    await state.execute_command("ACL", "DELUSER", "sapi_test")
    await state.aclose()


async def _wait_handled(logs: list[MutableMapping[str, Any]], message_id: str) -> None:
    """Wait until the layer has logged the outcome of the message's failed handling."""

    async def handled() -> bool:
        return any(log.get("message_id") == message_id for log in logs)

    await _wait_for(handled, 30)


async def _wait_scored_beside(probe: ScoringProbe, count: int, pending_id: str) -> None:
    """Wait until stream:event_scored holds count entries and only pending_id is pending."""

    async def scored() -> bool:
        return len(await probe.scored()) == count and await probe.pending() == {pending_id: 1}

    await _wait_for(scored, 10)


async def start_brief_summary_salvaged_then_reused(
    start_scoring, probe, fake_llm, stub_admin, state_user
):
    """When the active sources can't be counted while E1 is summarized, the summary is still
    stored and the message left pending; the next message for E1 reuses it, with no second
    summary, and is scored."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_TEXTS)
    fake_llm.delay_s = 0.3
    await state_user.deny_hlen()

    with structlog.testing.capture_logs() as logs:
        async with start_scoring(
            **ADMIN_ENV, MWP_ADMIN_API_URL=stub_admin.url, REDIS_STATE_URL=state_user.url
        ):
            await _wait_for(probe.group_created, 5)
            failed_id = await probe.add(event_id)
            await _wait_handled(logs, failed_id)

            stored = await probe.brief_summary(event_id)
            assert stored == E1_STORED_SUMMARY
            assert await probe.scores(event_id) == []
            assert await probe.pending() == {failed_id: 1}

            await state_user.allow_hlen()
            await probe.add(event_id)
            await _wait_scored_beside(probe, 1, failed_id)

    [row] = await probe.scores(event_id)
    assert row["scored_aggregation_updated_at"] == T0
    assert _rule_score_output(row) == E1_ADMIN_RULE_SCORE
    assert fake_llm.calls == {"BriefSummary": 1, "LLMScore": 1}
    assert await probe.brief_summary(event_id) == stored
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]


async def start_brief_summary_salvage_store_failed_not_reused(
    start_scoring, probe, fake_llm, stub_admin, state_user, infra
):
    """When the salvaged summary can't be stored (Postgres down), nothing is left to reuse:
    the message stays pending, and the next message for the Event summarizes it again and is
    scored."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_TEXTS)
    fake_llm.release = asyncio.Event()
    await state_user.deny_hlen()

    with structlog.testing.capture_logs() as logs:
        async with start_scoring(
            **ADMIN_ENV, MWP_ADMIN_API_URL=stub_admin.url, REDIS_STATE_URL=state_user.url
        ):
            await _wait_for(probe.group_created, 5)
            failed_id = await probe.add(event_id)
            await asyncio.wait_for(fake_llm.started.wait(), 10)
            infra.postgres.stop()
            fake_llm.release.set()
            await _wait_handled(logs, failed_id)

            assert await probe.pending() == {failed_id: 1}

            infra.postgres.restore()
            assert await probe.brief_summary(event_id) is None
            await state_user.allow_hlen()
            await probe.add(event_id)
            await _wait_scored_beside(probe, 1, failed_id)

    [row] = await probe.scores(event_id)
    assert row["scored_aggregation_updated_at"] == T0
    assert fake_llm.calls == {"BriefSummary": 2, "LLMScore": 1}
    assert await probe.brief_summary(event_id) == E1_STORED_SUMMARY
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]


async def start_shutdown_does_not_wait_for_brief_summary(
    start_scoring, probe, fake_llm, stub_admin
):
    """Shutting down while an Event is being summarized stops at once: nothing is stored and
    the message stays pending."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_TEXTS)
    fake_llm.release = asyncio.Event()  # never set: the summary never answers

    async with start_scoring(**ADMIN_ENV, MWP_ADMIN_API_URL=stub_admin.url):
        await _wait_for(probe.group_created, 5)
        message_id = await probe.add(event_id)
        await asyncio.wait_for(fake_llm.started.wait(), 10)
        shutdown_started = time.monotonic()

    assert time.monotonic() - shutdown_started < 5
    assert await probe.brief_summary(event_id) is None
    assert await probe.scores(event_id) == []
    assert await probe.pending() == {message_id: 1}


# Event LLM scoring.
async def start_reaggregated_after_summary_not_scored(start_scoring, probe, fake_llm):
    """An Event re-aggregated once its summary is made keeps the summary, makes no scoring
    call, gets no score and is not announced; the message is ACKed."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_TEXTS)
    fake_llm.hooks["BriefSummary"] = functools.partial(
        probe.reaggregate, event_id, T0 + timedelta(minutes=9)
    )

    async with start_scoring():
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)
        await _wait_acked(probe, 1)

    assert await probe.brief_summary(event_id) == E1_STORED_SUMMARY
    assert fake_llm.calls == {"BriefSummary": 1}
    assert await probe.scores(event_id) == []
    assert await probe.scored() == []


async def start_scoring_failed_summary_reused(start_scoring, probe, fake_llm):
    """A failed scoring call keeps the summary and leaves the message pending; the next
    message for the Event reuses the summary, with no second summary, and is scored."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_TEXTS)
    fake_llm.errors["LLMScore"] = LLMProviderError("unavailable", category=ErrorCategory.LLM)

    with structlog.testing.capture_logs() as logs:
        async with start_scoring():
            await _wait_for(probe.group_created, 5)
            failed_id = await probe.add(event_id)
            await _wait_handled(logs, failed_id)

            assert await probe.brief_summary(event_id) == E1_STORED_SUMMARY
            assert await probe.scores(event_id) == []
            assert await probe.pending() == {failed_id: 1}

            del fake_llm.errors["LLMScore"]
            await probe.add(event_id)
            await _wait_scored_beside(probe, 1, failed_id)

    [row] = await probe.scores(event_id)
    assert row["stock_impact_score"] == 3.0
    assert row["llm_fallback"] is False
    assert row["scored_aggregation_updated_at"] == T0
    assert fake_llm.calls == {"BriefSummary": 1, "LLMScore": 2}
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]


@pytest.mark.vertex
async def start_scoring_real_vertex(start_scoring, probe):
    """The real Vertex AI summarizes and scores E1: the summary and the score are within the
    business limits, and the score is fused, stored and announced."""
    event_id = await probe.seed(E1_CONSTITUENTS, E1_REAL_TEXTS)

    async with start_scoring(**VERTEX_RETRY_ENV):
        await _wait_for(probe.group_created, 5)
        await probe.add(event_id)

        async def scored() -> bool:
            return len(await probe.scored()) == 1 and not await probe.pending()

        await _wait_for(scored, VERTEX_RETRY_WAIT_S)

    brief_summary = await probe.brief_summary(event_id)
    assert brief_summary is not None
    assert brief_summary["fallback"] is False
    assert 0 < len(brief_summary["output"]["summary_short"]) <= 30
    assert 0 < len(brief_summary["output"]["summary_full"]) <= 150
    assert len(brief_summary["output"]["key_numbers"]) <= 3
    [row] = await probe.scores(event_id)
    assert -5 <= row["stock_impact_score"] <= 5
    assert row["direction"] in (1, -1)
    if row["stock_impact_score"] != 0:
        assert row["direction"] == (1 if row["stock_impact_score"] > 0 else -1)
    assert row["abs_final_score"] == pytest.approx(_fused_score(row), abs=1e-6)
    assert row["llm_fallback"] is False
    llm_score_detail = json.loads(row["llm_score_detail"])
    assert llm_score_detail["version"] == "v1.0.0"
    assert set(llm_score_detail["output"]) == {"stock_impact_score", "adjustment_reason"}
    assert 0 < len(llm_score_detail["output"]["adjustment_reason"]) <= 80
    assert _has_cjk(llm_score_detail["output"]["adjustment_reason"])
    assert await probe.scored() == [{"event_id": str(event_id), "v": "1"}]
    assert await probe.pending() == {}
