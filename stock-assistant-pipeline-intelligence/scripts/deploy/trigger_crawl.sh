#!/bin/bash
# Trigger one SADI crawl (POST /v1/crawl, api.md §2.3) for today's HKT date and log the response.
# Stands in for Admin's crawl jobs until Admin exists.
#
# Usage: trigger_crawl.sh <SOURCE_NAME>   (HKEX | MINGPAO | AASTOCKS | YAHOO_HK)

set -euo pipefail

SOURCE_NAME="${1:?Usage: trigger_crawl.sh <SOURCE_NAME>}"
LOGDIR="${LOGDIR:-/opt/wealthfinder/logs}"
mkdir -p "$LOGDIR"

# Kernel UUID source: no dependency on uuidgen being installed.
EXECUTION_ID="$(cat /proc/sys/kernel/random/uuid)"
TODAY="$(date +%F)"
LOGFILE="$LOGDIR/trigger_${SOURCE_NAME}_${TODAY}.log"

echo "$(date -u +%FT%TZ) crawl source=${SOURCE_NAME} execution_id=${EXECUTION_ID} date=${TODAY}" | tee -a "$LOGFILE"
# POST /v1/crawl only accepts the job (202); the crawl itself runs in the background.
CURL_EXIT=0
HTTP_CODE=$(curl -sS --max-time 30 -o "$LOGDIR/response_${SOURCE_NAME}_${TODAY}.json" -w "%{http_code}" \
  -X POST "http://localhost:8000/v1/crawl" \
  -H "Content-Type: application/json" \
  -d "{\"execution_id\": \"${EXECUTION_ID}\", \"source_name\": \"${SOURCE_NAME}\", \"date\": \"${TODAY}\"}" \
  2>>"$LOGFILE") || CURL_EXIT=$?
echo "$(date -u +%FT%TZ) crawl source=${SOURCE_NAME} curl_exit=${CURL_EXIT} http_status=${HTTP_CODE}" | tee -a "$LOGFILE"

if [ "$CURL_EXIT" != "0" ] || [ "$HTTP_CODE" != "202" ]; then
  echo "$(date -u +%FT%TZ) WARNING: crawl ${SOURCE_NAME} failed (curl_exit=${CURL_EXIT}, status ${HTTP_CODE})" | tee -a "$LOGFILE"
  exit 1
fi
