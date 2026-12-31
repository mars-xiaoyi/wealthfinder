#!/bin/bash
# Takes a fresh production-like VM from bare OS to the whole pipeline running (SADI, SAPI,
# Postgres, Redis), with Admin's scheduled jobs and the run sampler in cron. Safe to re-run:
# every step is a no-op when already done.
#
# Usage: cd /opt/wealthfinder && stock-assistant-pipeline-intelligence/scripts/deploy/deploy.sh
#
# Manual steps first: create the VM (GCP, in the Vertex AI project; its service account needs
# the Vertex AI User role and the cloud-platform access scope), and get the repository onto it
# at /opt/wealthfinder, owned by the user who runs this script and its cron jobs:
#   sudo mkdir -p /opt/wealthfinder && sudo chown "$USER": /opt/wealthfinder
#   git clone <repo-url> /opt/wealthfinder

set -euo pipefail

REPO_DIR="/opt/wealthfinder"
SADI_DIR="$REPO_DIR/stock-assistant-data-ingestion"
SAPI_DIR="$REPO_DIR/stock-assistant-pipeline-intelligence"
SCRIPT_DIR="$SAPI_DIR/scripts/deploy"
COMPOSE_FILE="$REPO_DIR/docker-compose.yml"
cd "$REPO_DIR"
# Checked before anything changes on the machine: this script and the cron jobs write .env
# files and logs here as the current user.
[ -w "$REPO_DIR" ] || { echo "FAILED: $REPO_DIR is not writable by $USER — see the header"; exit 1; }

echo "=== 1/9: Timezone -> Asia/Hong_Kong (cron times and crawl dates are HKT) ==="
sudo timedatectl set-timezone Asia/Hong_Kong

echo "=== 2/9: Docker install + group membership ==="
if ! command -v docker &>/dev/null; then
  curl -fsSL https://get.docker.com | sudo sh
fi
sudo usermod -aG docker "$USER"
# `sg docker` applies the new group membership to this script's docker commands without a
# fresh login; cron jobs read it at launch, so they need nothing equivalent.
dc() { sg docker -c "docker compose -f $COMPOSE_FILE $*"; }

echo "=== 3/9: .env files and the host journal for container logs ==="
# The tuning runs read their numbers from these logs: the journal keeps them across container
# recreates. A /var/log/journal directory makes journald store them on disk (Storage=auto).
if [ ! -d /var/log/journal ]; then
  sudo mkdir -p /var/log/journal
  sudo systemctl restart systemd-journald
fi
[ -f "$REPO_DIR/.env" ] || touch "$REPO_DIR/.env"
grep -q '^LOG_DRIVER=' "$REPO_DIR/.env" || echo 'LOG_DRIVER=journald' >> "$REPO_DIR/.env"
[ -f "$SADI_DIR/.env" ] || cp "$SADI_DIR/.env.example" "$SADI_DIR/.env"
[ -f "$SAPI_DIR/.env" ] || cp "$SAPI_DIR/.env.example" "$SAPI_DIR/.env"
if ! grep -q '^VERTEX_AI_PROJECT=.' "$SAPI_DIR/.env"; then
  PROJECT_ID="$(curl -sf -H 'Metadata-Flavor: Google' \
    http://metadata.google.internal/computeMetadata/v1/project/project-id || true)"
  [ -n "$PROJECT_ID" ] || { echo "  FAILED: set VERTEX_AI_PROJECT in $SAPI_DIR/.env"; exit 1; }
  echo "VERTEX_AI_PROJECT=$PROJECT_ID" >> "$SAPI_DIR/.env"
fi

echo "=== 4/9: Starting Postgres, Redis and SADI ==="
dc "up -d --build --wait postgres redis sadi"

echo "=== 5/9: SADI migrations ==="
dc "exec -T sadi alembic upgrade head"

echo "=== 6/9: SAPI database and Entity Analysis consumer group ==="
# The init script creates `sapi` only on a fresh volume, not on one SADI already uses.
if [ "$(dc "exec -T postgres psql -U postgres -tAc \"SELECT 1 FROM pg_database WHERE datname = 'sapi'\"")" != "1" ]; then
  dc "exec -T postgres createdb -U postgres sapi"
fi
# Created at the stream's current end before SAPI first starts, so SAPI skips the backlog SADI
# published before it; SAPI's own creation would start from the beginning.
GROUP_OUT="$(dc "exec -T redis redis-cli -n 0 XGROUP CREATE stream:raw_news_cleaned sapi-entity-analysis '\$' MKSTREAM" 2>&1 || true)"
case "$GROUP_OUT" in
  OK) echo "  consumer group created at the stream's end" ;;
  *BUSYGROUP*) echo "  consumer group already exists" ;;
  *) echo "  FAILED: $GROUP_OUT"; exit 1 ;;
esac

echo "=== 7/9: SAPI image and migrations ==="
dc "build sapi"
dc "run --rm --no-deps sapi alembic upgrade head"

echo "=== 8/9: Starting SAPI and smoke test ==="
# --wait returns once the health check passes: healthy after the HK Stock List has loaded.
dc "up -d --wait sapi"
HEALTH="$(curl -sf http://localhost:8001/v1/health || true)"
echo "  /v1/health: $HEALTH"
case "$HEALTH" in
  *'"status":"healthy"'*) ;;
  *) echo "  FAILED: SAPI not healthy — check 'docker compose logs sapi'"; exit 1 ;;
esac

BRIEF_URL='http://localhost:8001/v1/morning-brief?stocks=00700&k=50'
# Event ids the Morning Brief already serves (none on a fresh install, or 503 before the first build).
BEFORE="$(curl -sf "$BRIEF_URL" || true)"
echo "  triggering one AASTOCKS crawl, then waiting up to 15 min for a new event in the Morning Brief..."
mkdir -p "$REPO_DIR/logs"
"$SCRIPT_DIR/trigger_crawl.sh" AASTOCKS || true
FOUND=""
for _ in $(seq 1 30); do
  sleep 30
  BRIEF="$(curl -sf "$BRIEF_URL" || true)"
  FOUND="$(printf '%s' "$BRIEF" | python3 -c '
import json, sys

def event_ids(body):
    try:
        return {e["event_id"]: e for e in json.loads(body)["events"]}
    except Exception:
        return {}

before = event_ids(sys.argv[1])
new = [e for event_id, e in event_ids(sys.stdin.read()).items() if event_id not in before]
if new:
    first = new[0]
    print("%d new event(s), e.g. %s: %s" % (len(new), first["stock_code"], first["event"]["summary_short"]))
' "$BEFORE")"
  [ -n "$FOUND" ] && break
done
if [ -n "$FOUND" ]; then
  echo "  Morning Brief: $FOUND"
else
  echo "  WARNING: no event from the smoke-test crawl reached the Morning Brief's top 50."
  echo "  Expected on a re-run the same day (SADI skips articles it already saved) or when"
  echo "  new events rank below the top 50; on a fresh install, check"
  echo "  'docker compose logs sapi sadi' before trusting the unattended run."
fi

echo "=== 9/9: Installing cron schedule ==="
crontab "$SCRIPT_DIR/crontab.txt"
echo "Installed crontab:"
crontab -l

echo
echo "Done. Review the smoke-test output above before walking away from this box."
