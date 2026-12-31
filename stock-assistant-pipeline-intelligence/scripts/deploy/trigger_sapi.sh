#!/bin/bash
# Call one of SAPI's synchronous admin endpoints and log the response. Stands in for Admin's
# HK_STOCK_LIST_SYNC and MORNING_BRIEF_REFRESH jobs until Admin exists (admin-tad.md §1.2, §3.6).
#
# Usage: trigger_sapi.sh <hk-stock-list-sync | morning-brief-refresh>

set -euo pipefail

JOB="${1:?Usage: trigger_sapi.sh <hk-stock-list-sync | morning-brief-refresh>}"
LOGDIR="${LOGDIR:-/opt/wealthfinder/logs}"
mkdir -p "$LOGDIR"
LOGFILE="$LOGDIR/trigger_${JOB}_$(date +%F).log"

echo "$(date -u +%FT%TZ) ${JOB} start" | tee -a "$LOGFILE"
# Both calls return once the work is done; the refresh may first wait for a running cache build.
CURL_EXIT=0
RESPONSE=$(curl -sS --max-time 600 -w $'\n%{http_code}' -X POST "http://localhost:8001/v1/admin/${JOB}" 2>&1) \
  || CURL_EXIT=$?
HTTP_CODE="${RESPONSE##*$'\n'}"
echo "$(date -u +%FT%TZ) ${JOB} curl_exit=${CURL_EXIT} http_status=${HTTP_CODE} body=${RESPONSE%$'\n'*}" | tee -a "$LOGFILE"

if [ "$CURL_EXIT" != "0" ] || [ "$HTTP_CODE" != "200" ]; then
  echo "$(date -u +%FT%TZ) WARNING: ${JOB} failed (curl_exit=${CURL_EXIT}, status ${HTTP_CODE})" | tee -a "$LOGFILE"
  exit 1
fi
