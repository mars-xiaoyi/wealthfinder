"""
The whole pipeline as deployed: the repository's root docker-compose.yml with the real sadi and
sapi images, Postgres and Redis, run as its own Compose project on the standard ports. SADI never
crawls: each article is seeded into SADI's database and stream:raw_news_cleaned as its cleaning
step leaves one, and SAPI fetches it from the real SADI. Admin doesn't exist, so Scoring uses its
default source weights.
"""

import contextlib
import dataclasses
import hashlib
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration.conftest import PLACEHOLDER_VERTEX_PROJECT, SERVICE_ROOT

pytestmark = [pytest.mark.live, pytest.mark.timeout(900)]

REPO_ROOT = SERVICE_ROOT.parent
DEPLOY_DIR = SERVICE_ROOT / "scripts" / "deploy"
# Its own project, so its containers and volumes are never the developer's `wealthfinder` stack.
PROJECT = "wealthfinder-test"
SAPI_CONTAINER = "sapi-test"
STACK_PORTS = (8000, 8001, 5432, 6379)
SAPI_URL = "http://localhost:8001"
ADC_FILE = Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
HEALTHY_TIMEOUT_S = 180
PIPELINE_TIMEOUT_S = 600
POLL_INTERVAL_S = 2
REQUEST_TIMEOUT_S = 30
DEAD_LETTER_STREAMS = (
    "stream:entity_analysis_dead_letter",
    "stream:aggregation_dead_letter",
    "stream:scoring_dead_letter",
    "stream:cache_dead_letter",
)

RESULTS_TITLE = "騰訊控股公佈第四季業績 收入按年增長百分之十二"
RESULTS_BODY = (
    "騰訊控股（00700.HK）昨日公佈截至十二月底止第四季業績，季度收入按年增長百分之十二至"  # noqa: RUF001
    "一千七百二十億元人民幣，勝過市場預期。期內非國際財務報告準則下的股東應佔盈利按年上升"  # noqa: RUF001
    "百分之二十，主要受惠於廣告業務及金融科技服務的強勁增長。公司表示，視頻號及小程序廣告"  # noqa: RUF001
    "收入錄得雙位數增長，國際遊戲業務亦持續擴張。董事會建議派發末期股息每股四點五港元，"  # noqa: RUF001
    "較去年增加百分之十二點五。分析師普遍認為，業績反映騰訊控股的核心業務重拾增長動力，"  # noqa: RUF001
    "預期股價短期內將受到支持。"
)
BUYBACK_TITLE = "騰訊控股宣布今年回購不少於一千億港元股份"
BUYBACK_BODY = (
    "騰訊控股（00700.HK）今日宣布，董事會已批准於本年度內在公開市場回購不少於一千億港元的"  # noqa: RUF001
    "公司股份，回購規模較去年進一步擴大。公司表示，回購反映管理層對集團長遠業務前景的信心，"  # noqa: RUF001
    "並認為現時股價未能充分反映其內在價值。是次回購將以集團的內部現金資源支付，預期不會對"  # noqa: RUF001
    "集團的營運資金及財務狀況構成重大影響。市場人士指出，騰訊控股連續多年大手回購股份，"  # noqa: RUF001
    "有助支持股價表現，消息公布後其股價於早段交易時段上升約百分之三。"  # noqa: RUF001
)


@dataclasses.dataclass
class _Article:
    cleaned_id: str
    source_url: str


class _Stack:
    """The root compose file run as the PROJECT project, with test .env files for both services."""

    def __init__(self, workdir: Path) -> None:
        sadi_env = workdir / "sadi.env"
        sadi_env.write_text(
            (REPO_ROOT / "stock-assistant-data-ingestion" / ".env.example").read_text()
        )
        sapi_env = workdir / "sapi.env"
        project = os.environ.get("VERTEX_AI_PROJECT") or PLACEHOLDER_VERTEX_PROJECT
        sapi_env.write_text(
            (SERVICE_ROOT / ".env.example").read_text() + f"\nVERTEX_AI_PROJECT={project}\n"
        )
        override = workdir / "docker-compose.test.yml"
        override.write_text(
            "services:\n"
            "  sadi:\n"
            f"    env_file: !override\n      - {sadi_env}\n"
            "  sapi:\n"
            f"    container_name: {SAPI_CONTAINER}\n"
            f"    env_file: !override\n      - {sapi_env}\n"
        )
        files = [REPO_ROOT / "docker-compose.yml"]
        # The local credentials mount fails fast without the file, which only the vertex cases need.
        if ADC_FILE.exists():
            files.append(REPO_ROOT / "docker-compose.local.yml")
        files.append(override)
        self._files = [arg for path in files for arg in ("-f", str(path))]

    def compose(
        self, *args: str, check: bool = True, timeout_s: float = 900
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["docker", "compose", "-p", PROJECT, *self._files, *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"docker compose {' '.join(args)} exited {result.returncode}:\n{result.stderr}"
            )
        return result

    def sql(self, database: str, query: str) -> str:
        """Run query with psql in the postgres container; returns its unaligned output."""
        return self.compose(
            "exec", "-T", "postgres", "psql", "-U", "postgres", "-d", database,
            "-v", "ON_ERROR_STOP=1", "-tAc", query,
        ).stdout.strip()  # fmt: skip

    def redis(self, *args: str) -> str:
        return self.compose("exec", "-T", "redis", "redis-cli", *args).stdout.strip()

    def deploy(self) -> None:
        """Bring the stack up in deploy.sh's order: SADI and its migrations, the sapi database
        and SAPI's consumer group at the stream's end, SAPI's migrations, then SAPI."""
        self.compose("up", "-d", "--wait", "postgres", "redis", "sadi")
        self.compose("exec", "-T", "sadi", "alembic", "upgrade", "head")
        if self.sql("postgres", "SELECT 1 FROM pg_database WHERE datname = 'sapi'") != "1":
            self.compose("exec", "-T", "postgres", "createdb", "-U", "postgres", "sapi")
        created = self.compose(
            "exec", "-T", "redis", "redis-cli", "XGROUP", "CREATE", "stream:raw_news_cleaned",
            "sapi-entity-analysis", "$", "MKSTREAM", check=False,
        )  # fmt: skip
        reply = created.stdout + created.stderr
        assert "OK" in reply or "BUSYGROUP" in reply, reply
        self.compose("run", "--rm", "--no-deps", "sapi", "alembic", "upgrade", "head")
        self.compose("up", "-d", "--wait", "sapi")

    def ensure_deployed(self) -> None:
        if not _is_healthy():
            self.deploy()
        _wait_for(_is_healthy, HEALTHY_TIMEOUT_S, "SAPI healthy")

    def seed_article(self, title: str, body: str) -> _Article:
        """Store one article as SADI's cleaning step leaves it, and announce it on
        stream:raw_news_cleaned."""
        raw_id, cleaned_id = str(uuid.uuid4()), str(uuid.uuid4())
        source_url = f"https://news.mingpao.com/ins/deployment-test/{cleaned_id}"
        raw_hash = hashlib.sha256(source_url.encode()).hexdigest()
        now = datetime.now(UTC).isoformat()
        self.sql(
            "sadi",
            "INSERT INTO raw_news (raw_id, source_name, source_url, title, body, published_at,"
            " created_at, raw_hash)"
            f" VALUES ('{raw_id}', 'MINGPAO', '{source_url}', $t${title}$t$, $b${body}$b$,"
            f" '{now}', '{now}', '{raw_hash}');"
            "INSERT INTO cleaned_news (cleaned_id, raw_id, title_cleaned, body_cleaned, created_at)"
            f" VALUES ('{cleaned_id}', '{raw_id}', $t${title}$t$, $b${body}$b$, '{now}');",
        )
        self.redis("XADD", "stream:raw_news_cleaned", "*", "cleaned_id", cleaned_id, "v", "1")
        return _Article(cleaned_id=cleaned_id, source_url=source_url)

    def sapi_count(self, query: str) -> int:
        return int(self.sql("sapi", query))

    def stock_codes(self, article: _Article) -> list[str]:
        query = "SELECT DISTINCT stock_code FROM entity_events WHERE source_url = '%s'"
        return self.sql("sapi", query % article.source_url).split()

    def events_with(self, article: _Article) -> int:
        """How many Events list article among their sources."""
        source = json.dumps([{"url": article.source_url}])
        return self.sapi_count(f"SELECT count(*) FROM events WHERE source_list @> '{source}'")

    def scored_events_with(self, article: _Article) -> int:
        source = json.dumps([{"url": article.source_url}])
        return self.sapi_count(
            "SELECT count(*) FROM event_scores s JOIN events e USING (event_id)"
            f" WHERE e.source_list @> '{source}'"
        )

    def inspect(self, template: str) -> str:
        return subprocess.run(
            ["docker", "inspect", "-f", template, SAPI_CONTAINER],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()


def _port_in_use(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _get(path: str) -> httpx.Response | None:
    try:
        return httpx.get(f"{SAPI_URL}{path}", timeout=REQUEST_TIMEOUT_S)
    except httpx.HTTPError:
        return None


def _is_healthy() -> bool:
    response = _get("/v1/health")
    return response is not None and response.status_code == 200


def _wait_for(condition: Callable[[], bool], timeout_s: float, what: str) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout_s}s waiting for {what}")
        time.sleep(POLL_INTERVAL_S)


def _brief(stocks: list[str]) -> dict[str, Any]:
    query = "&".join(f"stocks={code}" for code in stocks)
    response = _get(f"/v1/morning-brief?{query}&k=50")
    assert response is not None and response.status_code == 200, response
    body: dict[str, Any] = response.json()
    return body


def _brief_urls(brief: dict[str, Any]) -> set[str]:
    return {source["url"] for event in brief["events"] for source in event["event"]["source_list"]}


def _wait_in_brief(stack: _Stack, article: _Article) -> dict[str, Any]:
    """Wait until the article has flowed through all four layers; returns the brief serving it."""
    _wait_for(lambda: bool(stack.stock_codes(article)), PIPELINE_TIMEOUT_S, "the EntityEvents")
    _wait_for(lambda: stack.scored_events_with(article) > 0, PIPELINE_TIMEOUT_S, "a scored Event")
    stocks = stack.stock_codes(article)
    _wait_for(
        lambda: article.source_url in _brief_urls(_brief(stocks)),
        PIPELINE_TIMEOUT_S,
        "the article in the Morning Brief",
    )
    return _brief(stocks)


def _error_records(logs: str) -> list[str]:
    """The log lines at ERROR or CRITICAL level, from structlog's JSON or uvicorn's own format."""
    errors = []
    for line in logs.splitlines():
        if line.startswith(("ERROR:", "CRITICAL:")):
            errors.append(line)
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("level") in ("error", "critical"):
            errors.append(line)
    return errors


def _cron_environment() -> dict[str, str]:
    """The SHELL and PATH crontab.txt sets for its commands."""
    env = {}
    for line in (DEPLOY_DIR / "crontab.txt").read_text().splitlines():
        name, _, value = line.partition("=")
        if name in ("SHELL", "PATH"):
            env[name] = value
    return env


def _trigger_sapi(job: str, logdir: Path) -> dict[str, Any]:
    """Run trigger_sapi.sh for job under the crontab's environment; returns the response body
    it logged."""
    result = subprocess.run(
        [str(DEPLOY_DIR / "trigger_sapi.sh"), job],
        env={**_cron_environment(), "LOGDIR": str(logdir)},
        capture_output=True,
        text=True,
        timeout=660,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (log,) = logdir.glob(f"trigger_{job}_*.log")
    response_line = log.read_text().splitlines()[-1]
    assert "curl_exit=0 http_status=200 " in response_line
    body: dict[str, Any] = json.loads(response_line.split(" body=", 1)[1])
    return body


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Stack]:
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.fail("The deployment cases need a running Docker daemon.")
    stack = _Stack(tmp_path_factory.mktemp("deployment"))
    stack.compose("down", "-v")
    busy = [port for port in STACK_PORTS if _port_in_use(port)]
    if busy:
        pytest.fail(
            f"Ports {busy} are in use. The deployment cases run the stack on its standard ports:"
            " stop whatever holds them first, e.g. the local stack with `docker compose stop`."
        )
    stack.compose("build")
    yield stack
    stack.compose("down", "-v")


def compose_up_fresh_volumes(stack):
    stack.compose("down", "-v")

    stack.deploy()

    services = {
        record["Service"]: record
        for record in map(json.loads, stack.compose("ps", "--format", "json").stdout.splitlines())
    }
    assert sorted(services) == ["postgres", "redis", "sadi", "sapi"]
    assert all(record["State"] == "running" for record in services.values())
    assert services["postgres"]["Health"] == "healthy"
    assert services["redis"]["Health"] == "healthy"
    databases = stack.sql("postgres", "SELECT datname FROM pg_database").split()
    assert "sadi" in databases and "sapi" in databases
    head = stack.compose("run", "--rm", "--no-deps", "sapi", "alembic", "heads").stdout.split()[0]
    assert stack.sql("sapi", "SELECT version_num FROM alembic_version") == head
    assert stack.sql("sadi", "SELECT to_regclass('public.entity_events')") == ""
    assert "sapi-entity-analysis" in stack.redis("XINFO", "GROUPS", "stream:raw_news_cleaned")
    _wait_for(_is_healthy, HEALTHY_TIMEOUT_S, "SAPI healthy")
    response = _get("/v1/health")
    assert response is not None
    assert response.json() == {
        "status": "healthy",
        "database": "ok",
        "redis_stream": "ok",
        "redis_state": "ok",
        "hk_stock_list": "ok",
        "layers": {"entity_analysis": "ok", "aggregation": "ok", "scoring": "ok", "cache": "ok"},
    }
    assert stack.inspect("{{.State.Health.Status}}") == "healthy"


@pytest.mark.vertex
def compose_seeded_article_in_morning_brief(stack):
    stack.ensure_deployed()

    article = stack.seed_article(RESULTS_TITLE, RESULTS_BODY)

    sadi = httpx.get(
        f"http://localhost:8000/v1/cleaned_news/{article.cleaned_id}", timeout=REQUEST_TIMEOUT_S
    )
    assert sadi.status_code == 200
    assert sadi.json()["source_url"] == article.source_url
    brief = _wait_in_brief(stack, article)
    assert "00700" in stack.stock_codes(article)
    assert stack.events_with(article) > 0
    assert brief["cache_version"] >= 1
    for stream in DEAD_LETTER_STREAMS:
        assert stack.redis("XLEN", stream) == "0", stream


def trigger_sapi_success(stack, tmp_path):
    stack.ensure_deployed()
    before = _brief(["00700"])["cache_version"]

    sync = _trigger_sapi("hk-stock-list-sync", tmp_path)
    refresh = _trigger_sapi("morning-brief-refresh", tmp_path)

    assert sync["status"] == "success"
    assert sync["entries_loaded"] > 0
    assert refresh["status"] == "success"
    assert refresh["cache_version"] >= before + 1
    assert _brief(["00700"])["cache_version"] >= refresh["cache_version"]


@pytest.mark.vertex
def compose_stop_sapi_mid_pipeline(stack):
    stack.ensure_deployed()
    article = stack.seed_article(BUYBACK_TITLE, BUYBACK_BODY)
    _wait_for(lambda: bool(stack.stock_codes(article)), PIPELINE_TIMEOUT_S, "the EntityEvents")
    served = _brief(["00700"])["cache_version"]
    refresh = threading.Thread(
        target=lambda: _post_ignoring_errors("/v1/admin/morning-brief-refresh"), daemon=True
    )
    refresh.start()
    time.sleep(0.2)
    stopped_at = datetime.now(UTC)

    started = time.monotonic()
    stack.compose("stop", "sapi")
    stop_s = time.monotonic() - started

    refresh.join(REQUEST_TIMEOUT_S)
    assert stack.inspect("{{.State.ExitCode}}") == "0"
    assert stop_s < 60
    logs = stack.compose(
        "logs", "--no-color", "--no-log-prefix", "--since", stopped_at.isoformat(), "sapi"
    ).stdout
    assert _error_records(logs) == []
    stack.compose("up", "-d", "--wait", "sapi")
    _wait_in_brief(stack, article)
    assert _brief(["00700"])["cache_version"] >= served


def _post_ignoring_errors(path: str) -> None:
    with contextlib.suppress(httpx.HTTPError):
        httpx.post(f"{SAPI_URL}{path}", timeout=REQUEST_TIMEOUT_S)


def compose_sapi_exited_restarted(stack):
    stack.ensure_deployed()
    restarts = int(stack.inspect("{{.RestartCount}}"))

    # The process ends on its own: Docker counts `docker kill` as a manual stop, which
    # unless-stopped never restarts, and PID 1 ignores a SIGKILL sent from inside its container.
    stack.compose(
        "exec", "-T", "sapi", "python", "-c", "import os, signal; os.kill(1, signal.SIGTERM)"
    )

    _wait_for(
        lambda: int(stack.inspect("{{.RestartCount}}")) > restarts, HEALTHY_TIMEOUT_S, "a restart"
    )
    _wait_for(_is_healthy, HEALTHY_TIMEOUT_S, "SAPI healthy after the restart")


def compose_scale_sapi_single_instance(stack):
    stack.ensure_deployed()

    scaled = stack.compose("up", "-d", "--no-recreate", "--scale", "sapi=2", "sapi", check=False)

    containers = stack.compose("ps", "-q", "sapi").stdout.split()
    assert scaled.returncode != 0 or len(containers) == 1
    assert len(containers) == 1
    assert _is_healthy()


def compose_restart_redis_keeps_streams(stack):
    stack.ensure_deployed()
    marker = str(uuid.uuid4())
    stack.redis("-n", "1", "SET", "deployment-test:marker", marker)
    length = stack.redis("XLEN", "stream:raw_news_cleaned")
    groups = stack.redis("XINFO", "GROUPS", "stream:raw_news_cleaned")

    stack.compose("restart", "redis")

    _wait_for(lambda: stack.redis("PING") == "PONG", HEALTHY_TIMEOUT_S, "Redis back")
    assert stack.redis("CONFIG", "GET", "appendonly").split() == ["appendonly", "yes"]
    assert stack.redis("-n", "1", "GET", "deployment-test:marker") == marker
    assert stack.redis("XLEN", "stream:raw_news_cleaned") == length
    assert _group_names(stack.redis("XINFO", "GROUPS", "stream:raw_news_cleaned")) == _group_names(
        groups
    )
    _wait_for(_is_healthy, HEALTHY_TIMEOUT_S, "SAPI healthy after the Redis restart")


def _group_names(xinfo: str) -> list[str]:
    lines = xinfo.splitlines()
    return sorted(lines[i + 1] for i, line in enumerate(lines) if line == "name")
