"""
Real Postgres and Redis containers for the `live` integration suite, driven through the
docker CLI. Host ports are fixed per session (not Docker-assigned) so `docker start` after
`docker stop` brings a container back on the same port the app is configured with.
"""

import asyncio
import contextlib
import dataclasses
import functools
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import redis.asyncio
from httpx import ASGITransport, AsyncClient

from app import main
from app.common import hk_stock_list
from app.llm import vertex_adapter
from app.llm.adapter import LLMAdapter

POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:7-alpine"
POSTGRES_PASSWORD = "password"
READY_TIMEOUT_S = 30.0
# Every env var with a default in app/config.py; cleared so a developer's shell can't change
# them. Keep in sync with app/config.py.
OPTIONAL_ENV = (
    "DB_POOL_SIZE",
    "DB_CLOSE_TIMEOUT_S",
    "DB_WRITE_MAX_RETRY",
    "DB_RETRY_BASE_WAIT_MS",
    "HTTP_TIMEOUT_S",
    "HEALTH_CHECK_TIMEOUT_S",
    "LAYER_RESTART_DELAY_S",
    "REDIS_RECONNECT_INTERVAL_S",
    "STREAM_CLAIM_TIMEOUT_MS",
    "ENTITY_ANALYSIS_BATCH_SIZE",
    "ENTITY_ANALYSIS_BATCH_TIMEOUT_MS",
    "ENTITY_ANALYSIS_MAX_CONCURRENT",
    "ENTITY_ANALYSIS_MAX_RETRY",
    "SADI_API_URL",
    "HOSTNAME",
    "VERTEX_AI_LOCATION",
    "LLM_API_TIMEOUT_S",
    "RATE_LIMIT_BACKOFF_S",
    "ENTITY_ANALYSIS_MAX_INPUT_CHARS",
    "AGG_BATCH_SIZE",
    "AGG_BATCH_TIMEOUT_MS",
    "AGG_MAX_CONCURRENT",
    "AGG_GROUP_IDLE_TIMEOUT_S",
    "AGG_DB_FLUSH_INTERVAL_S",
    "AGG_MAX_RETRY",
    "SLIDING_WINDOW_HOURS",
    "EVENT_MAX_TIMESPAN_HOURS",
    "SCORING_BATCH_SIZE",
    "SCORING_BATCH_TIMEOUT_MS",
    "SCORING_MAX_CONCURRENT",
    "SCORING_MAX_RETRY",
    "SOURCE_CONFIG_TTL_S",
    "MWP_ADMIN_API_URL",
    "TOTAL_ACTIVE_SOURCES_DEFAULT",
    "EVENT_TYPE_WEIGHT_EARNINGS",
    "EVENT_TYPE_WEIGHT_BUYBACK",
    "EVENT_TYPE_WEIGHT_MA",
    "EVENT_TYPE_WEIGHT_REGULATORY",
    "EVENT_TYPE_WEIGHT_MANAGEMENT_CHANGE",
    "EVENT_TYPE_WEIGHT_ANALYST_RATING",
    "EVENT_TYPE_WEIGHT_DIVIDEND",
    "EVENT_TYPE_WEIGHT_GENERAL",
    "CACHE_BATCH_TIMEOUT_MS",
    "CACHE_MAX_RETRY",
    "CACHE_ORPHAN_CLEANUP_INTERVAL_S",
    "NOISE_FILTER_THRESHOLD",
    "RECENCY_DECAY_LAMBDA",
    "CACHE_RETENTION_DAYS",
    "CACHE_FULL_FETCH_PAGE_SIZE",
    "TOP_K_DEFAULT",
)
# A project id for cases that never call Vertex AI; nothing is sent to it.
PLACEHOLDER_VERTEX_PROJECT = "sapi-integration-test"
HKEX_URL_CONSTANTS = ("_ACTIVESTOCK_EN_URL", "_ACTIVESTOCK_ZH_URL", "_LIST_OF_SECURITIES_URL")
# Nothing listens on port 1, so a connection is refused at once.
REFUSED_URL = "http://127.0.0.1:1"
SERVICE_ROOT = Path(__file__).resolve().parents[2]


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _redis_answers_ping(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
            sock.sendall(b"PING\r\n")
            return sock.recv(16).startswith(b"+PONG")
    except OSError:
        return False


@dataclasses.dataclass
class Container:
    name: str
    kind: str  # "postgres" | "redis"
    port: int

    def stop(self) -> None:
        _docker("stop", "-t", "5", self.name)

    def pause(self) -> None:
        _docker("pause", self.name)

    def status(self) -> str:
        return _docker("inspect", "-f", "{{.State.Status}}", self.name).stdout.strip()

    def is_ready(self) -> bool:
        if self.kind == "redis":
            return _redis_answers_ping(self.port)
        # -h 127.0.0.1: the image's first-boot init server listens on a socket only, so a TCP
        # check doesn't report ready until the real server is up.
        result = subprocess.run(
            ["docker", "exec", self.name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
            capture_output=True,
        )
        return result.returncode == 0

    def wait_ready(self) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while not self.is_ready():
            if time.monotonic() > deadline:
                raise TimeoutError(f"{self.name} not ready after {READY_TIMEOUT_S}s")
            time.sleep(0.2)

    def restore(self) -> None:
        """Bring the container back to running and ready, whatever state a test left it in."""
        status = self.status()
        if status == "paused":
            _docker("unpause", self.name)
        elif status != "running":
            _docker("start", self.name)
        self.wait_ready()


@dataclasses.dataclass
class Infra:
    postgres: Container
    redis_stream: Container
    redis_state: Container

    def for_component(self, component: str) -> Container:
        """Map a GET /v1/health field name to the container behind it."""
        containers = {
            "database": self.postgres,
            "redis_stream": self.redis_stream,
            "redis_state": self.redis_state,
        }
        return containers[component]

    def all(self) -> tuple[Container, Container, Container]:
        return (self.postgres, self.redis_stream, self.redis_state)

    def env(self) -> dict[str, str]:
        return {
            "DATABASE_URL": (
                f"postgresql://postgres:{POSTGRES_PASSWORD}@127.0.0.1:{self.postgres.port}/sapi"
            ),
            "REDIS_STREAM_URL": f"redis://127.0.0.1:{self.redis_stream.port}/0",
            "REDIS_STATE_URL": f"redis://127.0.0.1:{self.redis_state.port}/0",
        }

    def restore_all(self) -> None:
        for container in self.all():
            container.restore()


def _run(
    name: str,
    kind: str,
    image: str,
    container_port: int,
    *env: str,
    command: tuple[str, ...] = (),
) -> Container:
    port = _free_port()
    env_args = [arg for item in env for arg in ("-e", item)]
    _docker(
        "run",
        "-d",
        "--name",
        name,
        "-p",
        f"127.0.0.1:{port}:{container_port}",
        *env_args,
        image,
        *command,
    )
    return Container(name=name, kind=kind, port=port)


@pytest.fixture(scope="session")
def infra() -> Iterator[Infra]:
    try:
        _docker("info")
    except (FileNotFoundError, subprocess.CalledProcessError):
        pytest.fail("The live suite needs a running Docker daemon.")

    prefix = f"sapi-it-{uuid.uuid4().hex[:8]}"
    started: list[Container] = []
    try:
        started.append(
            _run(
                f"{prefix}-postgres",
                "postgres",
                POSTGRES_IMAGE,
                5432,
                f"POSTGRES_PASSWORD={POSTGRES_PASSWORD}",
                "POSTGRES_DB=sapi",
            )
        )
        # AOF, so a stopped and restarted stream Redis keeps its streams and consumer groups.
        started.append(
            _run(
                f"{prefix}-redis-stream",
                "redis",
                REDIS_IMAGE,
                6379,
                command=("redis-server", "--appendonly", "yes"),
            )
        )
        started.append(_run(f"{prefix}-redis-state", "redis", REDIS_IMAGE, 6379))
        infra = Infra(*started)
        for container in infra.all():
            container.wait_ready()
        _alembic(infra, "upgrade", "head")
        yield infra
    finally:
        for container in started:
            subprocess.run(["docker", "rm", "-f", container.name], capture_output=True)


def _alembic(infra: Infra, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the alembic CLI against the session's Postgres, as an operator would."""
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=SERVICE_ROOT,
        env={**os.environ, "DATABASE_URL": infra.env()["DATABASE_URL"]},
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.fixture
def alembic(infra: Infra) -> Callable[..., subprocess.CompletedProcess[str]]:
    """alembic("upgrade", "head") runs the alembic CLI against the session's Postgres."""
    return functools.partial(_alembic, infra)


@pytest.fixture(autouse=True)
def app_env(infra: Infra, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point app/config.py at the containers, and leave every container running after the test.

    Each test also starts with no HK Stock List registered, as a fresh process does; HKEX itself
    is real unless a test points the URLs elsewhere (hkex_urls). Admin doesn't exist yet, so it
    refuses connections unless a test points MWP_ADMIN_API_URL at stub_admin.
    """
    for key in OPTIONAL_ENV:
        monkeypatch.delenv(key, raising=False)
    for key, value in infra.env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MWP_ADMIN_API_URL", REFUSED_URL)
    monkeypatch.setattr(hk_stock_list, "_hk_stock_list_cache", None)
    yield
    infra.restore_all()


@pytest.fixture(autouse=True)
def vertex_project(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cases marked vertex call the real Vertex AI, with the developer's VERTEX_AI_PROJECT and
    application default credentials; every other case gets a placeholder project."""
    if request.node.get_closest_marker("vertex") is None:
        monkeypatch.setenv("VERTEX_AI_PROJECT", PLACEHOLDER_VERTEX_PROJECT)
    elif not os.environ.get("VERTEX_AI_PROJECT"):
        pytest.fail("vertex cases need VERTEX_AI_PROJECT and application default credentials.")


@pytest.fixture
def hkex_urls(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Point HKEX URLs elsewhere: hkex_urls(every=url) for all three, or per constant name
    (e.g. _LIST_OF_SECURITIES_URL=url); the rest stay real."""

    def point(every: str | None = None, **urls: str) -> None:
        for name in HKEX_URL_CONSTANTS:
            url = every if every is not None else urls.get(name)
            if url is not None:
                monkeypatch.setattr(hk_stock_list, name, url)

    return point


@dataclasses.dataclass
class StubResponse:
    status: int
    body: bytes


class _StubServer(http.server.ThreadingHTTPServer):
    response: StubResponse


class _StubHandler(http.server.BaseHTTPRequestHandler):
    server: _StubServer

    def do_GET(self) -> None:
        self.send_response(self.server.response.status)
        self.send_header("Content-Length", str(len(self.server.response.body)))
        self.end_headers()
        self.wfile.write(self.server.response.body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@dataclasses.dataclass
class StubHKEX:
    """A local HTTP server answering every GET with one canned response."""

    url: str
    server: _StubServer


@pytest.fixture
def stub_hkex() -> Iterator[Callable[[StubResponse], StubHKEX]]:
    servers: list[_StubServer] = []

    def start(response: StubResponse) -> StubHKEX:
        server = _StubServer(("127.0.0.1", 0), _StubHandler)
        server.response = response
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return StubHKEX(url=f"http://127.0.0.1:{server.server_address[1]}", server=server)

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@dataclasses.dataclass
class _Behaviour:
    status: int
    title: str = "騰訊控股公佈第四季業績"
    body: str = "騰訊控股第四季廣告收入錄得強勁增長"


class _SADIServer(http.server.ThreadingHTTPServer):
    stub: "StubSADI"


class _SADIHandler(http.server.BaseHTTPRequestHandler):
    server: _SADIServer

    def do_GET(self) -> None:
        cleaned_id = self.path.rsplit("/", 1)[-1]
        stub = self.server.stub
        stub.requests.append(cleaned_id)
        behaviour = stub.behaviours.get(cleaned_id, _Behaviour(200))
        body = json.dumps(_sadi_body(cleaned_id, behaviour)).encode()
        self.send_response(behaviour.status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


def _sadi_body(cleaned_id: str, behaviour: _Behaviour) -> dict[str, object]:
    """SADI's GET /v1/cleaned_news/{cleaned_id} response body for a behaviour."""
    if behaviour.status == 404:
        return {"error_code": "COMMON-4004", "message": "Resource not found", "detail": {}}
    if behaviour.status == 503:
        return {"error_code": "COMMON-5001", "message": "Service unavailable", "detail": {}}
    return {
        "cleaned_id": cleaned_id,
        "raw_id": str(uuid.uuid4()),
        "title_cleaned": behaviour.title,
        "body_cleaned": behaviour.body,
        "published_at": "2025-01-15T00:00:00Z",
        "source_name": "MINGPAO",
        "source_url": f"https://finance.mingpao.com/{cleaned_id}",
        "created_at": "2025-01-15T00:05:00Z",
    }


class StubSADI:
    """A local HTTP server standing in for SADI's GET /v1/cleaned_news/{cleaned_id}. Every id
    answers 200 with an article unless respond() says otherwise. requests holds the cleaned_id
    of every request, in arrival order."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.behaviours: dict[str, _Behaviour] = {}
        self._server = _SADIServer(("127.0.0.1", 0), _SADIHandler)
        self._server.stub = self
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def respond(self, cleaned_id: uuid.UUID, status: int) -> None:
        self.behaviours[str(cleaned_id)] = _Behaviour(status)

    def serve(self, cleaned_id: uuid.UUID, title: str, body: str) -> None:
        """Answer cleaned_id with 200 and an article of this title and body."""
        self.behaviours[str(cleaned_id)] = _Behaviour(200, title, body)

    def requests_for(self, cleaned_id: uuid.UUID) -> list[str]:
        return [request for request in self.requests if request == str(cleaned_id)]

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def stub_sadi() -> Iterator[StubSADI]:
    stub = StubSADI()
    yield stub
    stub.stop()


# Admin's GET /v1/sources answer per StubAdmin mode: (status, sources).
_ADMIN_SOURCES = {
    "success": [
        ("HKEX", 8.0),
        ("MINGPAO", 7.0),
        ("AASTOCKS", 6.0),
        ("YAHOO_HK", 6.0),
        ("NEWSRC", 5.0),
    ],
    "reduced": [
        ("HKEX", 8.0),
        ("MINGPAO", 7.0),
        ("AASTOCKS", 6.0),
        ("YAHOO_HK", 6.0),
        ("OTHERSRC", 5.5),
    ],
    "empty": [],
}


class _AdminServer(http.server.ThreadingHTTPServer):
    stub: "StubAdmin"


class _AdminHandler(http.server.BaseHTTPRequestHandler):
    server: _AdminServer

    def do_GET(self) -> None:
        stub = self.server.stub
        stub.requests += 1
        if stub.mode == "error":
            status = 500
            payload: dict[str, object] = {
                "error_code": "COMMON-5001",
                "message": "Service unavailable",
                "detail": {},
            }
        else:
            status = 200
            payload = {
                "sources": [
                    {
                        "source_id": str(uuid.uuid4()),
                        "source_name": source_name,
                        "authority_weight": weight,
                        "is_active": True,
                        "updated_at": "2025-01-15T00:00:00Z",
                    }
                    for source_name, weight in _ADMIN_SOURCES[stub.mode]
                ]
            }
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


class StubAdmin:
    """A local HTTP server standing in for Admin's GET /v1/sources. mode picks the answer:
    "success" (HKEX 8.0, MINGPAO 7.0, AASTOCKS 6.0, YAHOO_HK 6.0, NEWSRC 5.0), "reduced" (the same
    without NEWSRC, plus OTHERSRC 5.5), "empty" (no sources) or "error" (HTTP 500). requests counts
    the requests received."""

    def __init__(self) -> None:
        self.mode = "success"
        self.requests = 0
        self._server = _AdminServer(("127.0.0.1", 0), _AdminHandler)
        self._server.stub = self
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def stub_admin() -> Iterator[StubAdmin]:
    stub = StubAdmin()
    yield stub
    stub.stop()


@pytest.fixture
def black_hole_url() -> Iterator[str]:
    """The URL of a listener that accepts connections and never answers."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"


class CountingLLMAdapter(LLMAdapter):
    """Forwards every call to the real adapter, counting how many run at once."""

    def __init__(self, inner: LLMAdapter) -> None:
        self._inner = inner
        self.in_flight = 0
        self.peak_in_flight = 0

    async def generate_structured(self, messages, output_schema, generation_config):
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            return await self._inner.generate_structured(messages, output_schema, generation_config)
        finally:
            self.in_flight -= 1

    async def close(self) -> None:
        await self._inner.close()


@pytest.fixture
def counting_llm(monkeypatch: pytest.MonkeyPatch) -> Callable[[], CountingLLMAdapter]:
    """Make the app's lifespan register the real Vertex AI adapter behind a CountingLLMAdapter.
    Returns a getter for it, as it exists only once the app has started."""
    created: list[CountingLLMAdapter] = []
    create_real = vertex_adapter.create_llm_adapter

    def create_llm_adapter(config: Any) -> CountingLLMAdapter:
        counting = CountingLLMAdapter(create_real(config))
        monkeypatch.setattr(vertex_adapter, "_llm_adapter", counting)
        created.append(counting)
        return counting

    monkeypatch.setattr(main, "create_llm_adapter", create_llm_adapter)
    return lambda: created[0]


# Seeded Events are aggregated an hour ago unless a case says otherwise: inside the retention
# window, and all with the same recency, so the version ranks them by stored score.
SUMMARY_SHORT = "騰訊業績超預期"
_INSERT_EVENT_SQL = """
    INSERT INTO events (
        event_id, exchange, stock_code, event_type_primary, event_type_secondary, source_list,
        first_seen_at, last_seen_at, brief_summary, aggregation_updated_at,
        published_aggregation_updated_at, updated_at, created_at
    )
    VALUES ($1, 'HKEX', $5, 'EARNINGS', '[]'::jsonb, $2, $3, $3, $4, $3, $3, $3, $3)
"""
_INSERT_EVENT_SCORE_SQL = """
    INSERT INTO event_scores (
        score_id, event_id, abs_final_score, base_rule_score, stock_impact_score, direction,
        llm_fallback, rule_score_detail, llm_score_detail, scored_at,
        scored_aggregation_updated_at, updated_at, created_at
    )
    VALUES ($1, $2, $3, $4, 0, 1, false, $5, $6, $7, $7, $7, $7)
"""
_RULE_SCORE_DETAIL = json.dumps(
    {
        "version": "v1.0.0",
        "output": {
            "event_type_score": 8.0,
            "source_authority_score": 7.0,
            "sentiment_strength_score": 6.0,
            "source_heat_score": 5.0,
        },
    }
)
_LLM_SCORE_DETAIL = json.dumps(
    {"version": "v1.2.0", "output": {"stock_impact_score": 0.0, "adjustment_reason": "業績勝預期"}},
    ensure_ascii=False,
)


class ScoreCacheProbe:
    """The test's own view of the cache's storage: scored Events seeded as Scoring writes them,
    and the morning_brief:* keys read raw."""

    def __init__(self, infra: Infra, state: redis.asyncio.Redis):
        self._database_url = infra.env()["DATABASE_URL"]
        self._state = state

    async def seed(
        self,
        *abs_final_scores: float,
        aggregated_ago: timedelta = timedelta(hours=1),
        stock_code: str = "00700",
    ) -> list[uuid.UUID]:
        """Store one scored Event of stock_code per stored abs_final_score, all aggregated
        aggregated_ago; returns their event_ids in the same order."""
        aggregated_at = datetime.now(UTC) - aggregated_ago
        source_list = json.dumps(
            [
                {
                    "source_name": "HKEX",
                    "url": "https://www.hkexnews.hk/a.pdf",
                    "published_at": aggregated_at.isoformat(),
                }
            ]
        )
        brief_summary = json.dumps(
            {
                "version": "v1.0.0",
                "aggregation_updated_at": aggregated_at.isoformat(),
                "fallback": False,
                "output": {
                    "summary_short": SUMMARY_SHORT,
                    "summary_full": "騰訊季度收入按年增長，盈利勝預期。",  # noqa: RUF001
                    "key_numbers": ["收入增長 12%"],
                },
            },
            ensure_ascii=False,
        )
        event_ids = [uuid.uuid4() for _ in abs_final_scores]
        conn = await asyncpg.connect(self._database_url)
        try:
            async with conn.transaction():
                await conn.executemany(
                    _INSERT_EVENT_SQL,
                    [
                        (event_id, source_list, aggregated_at, brief_summary, stock_code)
                        for event_id in event_ids
                    ],
                )
                await conn.executemany(
                    _INSERT_EVENT_SCORE_SQL,
                    [
                        (
                            uuid.uuid4(),
                            event_id,
                            score,
                            score * 0.8,
                            _RULE_SCORE_DETAIL,
                            _LLM_SCORE_DETAIL,
                            aggregated_at,
                        )
                        for event_id, score in zip(event_ids, abs_final_scores, strict=True)
                    ],
                )
        finally:
            await conn.close()
        return event_ids

    async def aggregation_updated_at(self, event_id: uuid.UUID) -> datetime:
        conn = await asyncpg.connect(self._database_url)
        try:
            value: datetime = await conn.fetchval(
                "SELECT aggregation_updated_at FROM events WHERE event_id = $1", event_id
            )
        finally:
            await conn.close()
        return value

    async def get(self, key: str) -> str | None:
        value: str | None = await self._state.get(key)
        return value

    async def delete(self, *keys: str) -> None:
        await self._state.delete(*keys)

    async def version_keys(self) -> list[str]:
        """Every morning_brief:v<n> key, sorted."""
        keys = await self._state.keys("morning_brief:v*")
        return sorted(key for key in keys if key.removeprefix("morning_brief:v").isdigit())

    async def version(self, version: int) -> list[dict[str, Any]]:
        """The records stored as morning_brief:v<version>."""
        records: list[dict[str, Any]] = json.loads(
            await self._state.get(f"morning_brief:v{version}")
        )
        return records

    async def truncate(self) -> None:
        conn = await asyncpg.connect(self._database_url)
        try:
            await conn.execute("TRUNCATE event_scores, event_entity_map, events, entity_events")
        finally:
            await conn.close()


@pytest.fixture
async def cache_probe(infra: Infra) -> AsyncIterator[ScoreCacheProbe]:
    """Starts the case with no cache keys, no scored Events and no stream:event_scored left by
    an earlier case."""
    stream = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_stream.port}/0", decode_responses=True
    )
    await stream.flushall()
    await stream.aclose()
    state = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_state.port}/0", decode_responses=True
    )
    await state.flushall()
    probe = ScoreCacheProbe(infra, state)
    await probe.truncate()
    yield probe
    await state.aclose()


MONITOR_TIMEOUT_S = 10


@pytest.fixture
async def state_redis(infra: Infra) -> AsyncIterator[redis.asyncio.Redis]:
    """A raw client on the state Redis, for writing versions the way a build does."""
    client = redis.asyncio.Redis.from_url(
        f"redis://127.0.0.1:{infra.redis_state.port}/0", decode_responses=True
    )
    yield client
    await client.aclose()


@pytest.fixture
def monitor_state(
    infra: Infra, state_redis: redis.asyncio.Redis
) -> Callable[[], contextlib.AbstractAsyncContextManager[list[str]]]:
    """Record every command the state Redis receives while the context is open."""

    @contextlib.asynccontextmanager
    async def monitor() -> AsyncIterator[list[str]]:
        client = redis.asyncio.Redis.from_url(
            f"redis://127.0.0.1:{infra.redis_state.port}/0", decode_responses=True
        )
        end_marker = f"monitor-end-{uuid.uuid4()}"
        commands: list[str] = []
        try:
            async with client.monitor() as feed:

                async def collect() -> None:
                    async for entry in feed.listen():
                        if entry["command"] == f"ECHO {end_marker}":
                            return
                        commands.append(entry["command"])

                collector = asyncio.create_task(collect())
                yield commands
                # MONITOR output trails the commands; everything before the marker has arrived
                # once the marker has.
                await state_redis.echo(end_marker)
                await asyncio.wait_for(collector, MONITOR_TIMEOUT_S)
        finally:
            await client.aclose()

    return monitor


@pytest.fixture
def start_app(
    infra: Infra, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., contextlib.AbstractAsyncContextManager[AsyncClient]]:
    """Start app.main:app through its real lifespan; keyword arguments set extra env vars."""

    @contextlib.asynccontextmanager
    async def start(**env: str) -> AsyncIterator[AsyncClient]:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        async with main.app.router.lifespan_context(main.app):
            try:
                transport = ASGITransport(app=main.app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    yield client
            finally:
                # Before lifespan shutdown: closing clients against a paused server can block.
                infra.restore_all()

    return start
