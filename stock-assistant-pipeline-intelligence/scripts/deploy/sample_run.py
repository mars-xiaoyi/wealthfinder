#!/usr/bin/env python3
"""
Sample what the Post-Release Tuning Validation runs need but SAPI doesn't log, run from the
crontab on the production-like VM. Standard library only: it runs on the VM's own Python.

  sample_run.py metrics   append one row to logs/run_metrics.csv: GET /v1/morning-brief's status,
                          latency, cache version and event count, each pipeline stream's length
                          with its consumer group's pending count and lag, the dead-letter
                          streams' lengths, Redis memory and the number of SAPI state keys
  sample_run.py brief     save the current Morning Brief to logs/briefs/<HKT date>.json

Exits 1, logging why, when SAPI or Redis can't be read; that run then writes nothing.
"""

import csv
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

LOG_DIR = Path(os.environ.get("LOGDIR", "/opt/wealthfinder/logs"))
COMPOSE_FILE = os.environ.get("COMPOSE_FILE", "/opt/wealthfinder/docker-compose.yml")
# stocks is required; 00000 is no listed stock, so the Events come back in the cache's own order.
BRIEF_URL = "http://localhost:8001/v1/morning-brief?stocks=00000&k=50"
REQUEST_TIMEOUT_S = 30
HKT = timezone(timedelta(hours=8))
# Each pipeline stream with the consumer group that reads it.
PIPELINE_STREAMS = {
    "raw_news_cleaned": "sapi-entity-analysis",
    "entity_event_completed": "sapi-aggregation",
    "event_aggregated": "sapi-scoring",
    "event_scored": "sapi-cache",
}
DEAD_LETTER_STREAMS = ("entity_analysis", "aggregation", "scoring", "cache")
COLUMNS = [
    "sampled_at",
    "brief_status",
    "brief_latency_ms",
    "cache_version",
    "brief_events",
    *[f"{stream}_{field}" for stream in PIPELINE_STREAMS for field in ("length", "pending", "lag")],
    *[f"{layer}_dead_letter_length" for layer in DEAD_LETTER_STREAMS],
    "redis_used_memory_bytes",
    "state_keys",
]


class SampleError(Exception):
    """A source the sample needs couldn't be read."""


def _redis(*args: str) -> str:
    command = ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-T", "redis", "redis-cli", "-e"]
    try:
        # -e: an error reply exits non-zero instead of printing as a value.
        result = subprocess.run(
            [*command, *args], capture_output=True, text=True, timeout=REQUEST_TIMEOUT_S
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise SampleError(f"redis-cli {' '.join(args)}: {exc}") from exc
    if result.returncode != 0:
        raise SampleError(f"redis-cli {' '.join(args)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def _get_brief() -> tuple[int, float, bytes]:
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(BRIEF_URL, timeout=REQUEST_TIMEOUT_S) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise SampleError(f"GET /v1/morning-brief: {exc}") from exc
    return status, (time.perf_counter() - started) * 1000, body


def _get_group(stream: str, group: str) -> dict[str, str]:
    """The group's XINFO GROUPS fields; empty if the stream or group doesn't exist yet."""
    if _redis("EXISTS", stream) == "0":
        return {}
    lines = _redis("XINFO", "GROUPS", stream).splitlines()
    groups: list[dict[str, str]] = []
    for key, value in zip(lines[::2], lines[1::2], strict=False):
        if key == "name":
            groups.append({})
        if groups:
            groups[-1][key] = value
    return next((fields for fields in groups if fields.get("name") == group), {})


def _sample_metrics() -> dict[str, object]:
    status, latency_ms, body = _get_brief()
    brief = json.loads(body) if status == 200 else {}
    row: dict[str, object] = {
        "sampled_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "brief_status": status,
        "brief_latency_ms": round(latency_ms, 1),
        "cache_version": brief.get("cache_version", ""),
        "brief_events": len(brief.get("events", [])) if brief else "",
    }
    for stream, group in PIPELINE_STREAMS.items():
        name = f"stream:{stream}"
        fields = _get_group(name, group)
        row[f"{stream}_length"] = _redis("XLEN", name)
        row[f"{stream}_pending"] = fields.get("pending", "")
        row[f"{stream}_lag"] = fields.get("lag", "")
    for layer in DEAD_LETTER_STREAMS:
        row[f"{layer}_dead_letter_length"] = _redis("XLEN", f"stream:{layer}_dead_letter")
    memory = dict(
        line.split(":", 1) for line in _redis("INFO", "memory").splitlines() if ":" in line
    )
    row["redis_used_memory_bytes"] = memory["used_memory"].strip()
    row["state_keys"] = _redis("-n", "1", "DBSIZE")
    return row


def _write_metrics() -> None:
    row = _sample_metrics()
    path = LOG_DIR / "run_metrics.csv"
    new_file = not path.exists()
    with path.open("a", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=COLUMNS)
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    print(
        f"{row['sampled_at']} metrics brief_status={row['brief_status']} "
        f"brief_latency_ms={row['brief_latency_ms']} cache_version={row['cache_version']}"
    )


def _write_brief() -> None:
    status, _latency_ms, body = _get_brief()
    if status != 200:
        raise SampleError(f"GET /v1/morning-brief returned {status}: {body[:200]!r}")
    path = LOG_DIR / "briefs" / f"{datetime.now(HKT):%Y-%m-%d}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    print(f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} brief saved to {path}")


def main() -> int:
    modes = {"metrics": _write_metrics, "brief": _write_brief}
    if len(sys.argv) != 2 or sys.argv[1] not in modes:
        print("Usage: sample_run.py <metrics | brief>", file=sys.stderr)
        return 2
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        modes[sys.argv[1]]()
    except SampleError as exc:
        print(
            f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} WARNING: sample_run {sys.argv[1]} "
            f"failed: {exc}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
