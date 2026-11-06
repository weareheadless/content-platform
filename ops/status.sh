#!/usr/bin/env bash
# Print the live casamigo operational state (PM2 + cron) without secrets.
# Compare against the 2026-10-06 operations map in git history — anything unexpected is drift.
set -euo pipefail

echo "== PM2 (casamigo-related) =="
pm2 jlist 2>/dev/null | jq -r '
  .[] | select(.name | test("^(mcp_|news_processor|admin_app|city_brochures)"))
  | [.name, .pm2_env.status,
     ((.pm2_env.args // []) | join(" ")),
     (.pm2_env.cron_restart // "-"),
     (.pm2_env.restart_time | tostring)] | @tsv' \
| column -t -s $'\t'

echo
echo "== cron (REAIupdate / MCP) =="
crontab -l 2>/dev/null | grep -E 'REAIupdate|/MCP' | grep -v '^\s*#' || true

echo
echo "== disabled entries still present (expected) =="
crontab -l 2>/dev/null | grep -B0 -A0 'DISABLED' || true
