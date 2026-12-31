#!/bin/bash
# Trigger one SADI crawl (POST /v1/crawl, api.md §2.3) and log the response. Stands in for
# Admin's crawl jobs until Admin exists.
#
# Usage: trigger_crawl.sh <SOURCE_NAME> [WINDOW_START]   (HKEX | MINGPAO | AASTOCKS | YAHOO_HK)
#   WINDOW_START: required for HKEX, any GNU `date -d` time such as 'yesterday 22:00' (the
#   previous scheduled HKEX crawl). An HKEX window starts where the last successful HKEX
#   crawl's window ended, and at WINDOW_START only when there is none; it ends at the
#   current minute.

set -euo pipefail

SOURCE_NAME="${1:?Usage: trigger_crawl.sh <SOURCE_NAME> [WINDOW_START]}"
WINDOW_START="${2:-}"
LOGDIR="${LOGDIR:-/opt/wealthfinder/logs}"
COMPOSE_FILE="${COMPOSE_FILE:-/opt/wealthfinder/docker-compose.yml}"
# One line per accepted HKEX crawl: its execution_id and the end of its window.
HKEX_WINDOWS="$LOGDIR/hkex_windows.log"
mkdir -p "$LOGDIR"

# The end of the last HKEX window whose crawl SADI reported SUCCESS on stream:crawl_completed;
# empty if there is none or Redis can't be read.
get_last_successful_window_end() {
  [ -f "$HKEX_WINDOWS" ] || return 0
  local succeeded
  succeeded="$(docker compose -f "$COMPOSE_FILE" exec -T redis redis-cli -e \
      XREVRANGE stream:crawl_completed + - COUNT 1000 2>/dev/null \
    | awk 'prev == "execution_id" { id = $0 } prev == "status" && $0 == "SUCCESS" { print id }
           { prev = $0 }')" || return 0
  tac "$HKEX_WINDOWS" | while read -r execution_id window_end; do
    if grep -qxF "$execution_id" <<<"$succeeded"; then
      echo "$window_end"
      break
    fi
  done
}

# Kernel UUID source: no dependency on uuidgen being installed.
EXECUTION_ID="$(cat /proc/sys/kernel/random/uuid)"
TODAY="$(date +%F)"
LOGFILE="$LOGDIR/trigger_${SOURCE_NAME}_${TODAY}.log"

BODY="{\"execution_id\": \"${EXECUTION_ID}\", \"source_name\": \"${SOURCE_NAME}\""
WINDOW=""
if [ -n "$WINDOW_START" ]; then
  FROM="$(get_last_successful_window_end)"
  [ -n "$FROM" ] || FROM="$(date -d "$WINDOW_START" +%FT%T%:z)"
  TO="$(date +%FT%H:%M:00%:z)"
  BODY="${BODY}, \"from\": \"${FROM}\", \"to\": \"${TO}\""
  WINDOW=" from=${FROM} to=${TO}"
fi
BODY="${BODY}}"

echo "$(date -u +%FT%TZ) crawl source=${SOURCE_NAME} execution_id=${EXECUTION_ID}${WINDOW}" | tee -a "$LOGFILE"
# POST /v1/crawl only accepts the job (202); the crawl itself runs in the background.
CURL_EXIT=0
HTTP_CODE=$(curl -sS --max-time 30 -o "$LOGDIR/response_${SOURCE_NAME}_${TODAY}.json" -w "%{http_code}" \
  -X POST "http://localhost:8000/v1/crawl" \
  -H "Content-Type: application/json" \
  -d "$BODY" \
  2>>"$LOGFILE") || CURL_EXIT=$?
echo "$(date -u +%FT%TZ) crawl source=${SOURCE_NAME} curl_exit=${CURL_EXIT} http_status=${HTTP_CODE}" | tee -a "$LOGFILE"

if [ "$CURL_EXIT" != "0" ] || [ "$HTTP_CODE" != "202" ]; then
  echo "$(date -u +%FT%TZ) WARNING: crawl ${SOURCE_NAME} failed (curl_exit=${CURL_EXIT}, status ${HTTP_CODE})" | tee -a "$LOGFILE"
  exit 1
fi
if [ -n "$WINDOW_START" ]; then
  echo "${EXECUTION_ID} ${TO}" >> "$HKEX_WINDOWS"
fi
