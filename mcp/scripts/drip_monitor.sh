#!/usr/bin/env bash
# Watch a running drip dry run: one status line per interval, final summary when it ends.
# Usage: scripts/drip_monitor.sh <pid> [site] [interval_seconds]
set -u
pid=${1:?pid}; site=${2:-costa-atlas-824e}; every=${3:-60}
cd "$(dirname "$0")/.." || exit 1
day=$(date -u +%F)
report="data/reports/drip-${site}-${day}"
err="logs/drip-dry-$(date +%Y%m%d).err"
log="logs/drip-monitor-$(date +%Y%m%d).log"
db="data/mcp_catalog.db"
start_calls=$(sqlite3 -readonly "$db" "select count(*) from model_calls where purpose='site_text' and substr(called_at,1,10)='$day'")
start_mtime=$(stat -c %Y "$report.json" 2>/dev/null || echo 0)

status() {
  read -r calls cost fails last < <(sqlite3 -readonly -separator ' ' "$db" \
    "select count(*), round(coalesce(sum(list_cost),0),4), coalesce(sum(ok=0),0), coalesce(substr(max(called_at),12,8),'-')
       from model_calls where purpose='site_text' and substr(called_at,1,10)='$day'")
  errs=$(wc -l < "$err" 2>/dev/null || echo 0)
  el=$(ps -p "$pid" -o etime= 2>/dev/null | tr -d ' ')
  echo "$(date +%T) pid=$pid up=${el:-ended} text_calls=+$((calls - start_calls)) (day $calls, \$$cost, failed $fails, last ${last}Z) err_lines=$errs"
}

while kill -0 "$pid" 2>/dev/null; do status | tee -a "$log"; sleep "$every"; done
status | tee -a "$log"
if [ "$(stat -c %Y "$report.json" 2>/dev/null || echo 0)" -gt "$start_mtime" ]; then
  echo "--- new report $report.md" | tee -a "$log"
  sed -n '/^## Counts/,/^## Items/p' "$report.md" | tee -a "$log"
else
  echo "--- no new report; last error lines:" | tee -a "$log"
  tail -20 "$err" 2>/dev/null | tee -a "$log"
fi
