#!/bin/bash
# Daily USD -> MXN, CAD, EUR rates for the pipeline (data/exchange_rates.json).
#
# The rate is fetched once a day by the Cloudflare Worker `fx-rates`
# (ops/fx-rates-worker, cron 07:00 UTC, KV history per day). This script only
# copies the Worker's latest record into the local cache file that
# standalone_enricher, mcp_server.currency, etc. read. `last_updated` is written
# as local naive time, the format lib/exchange_rate_manager.py compares against.
# If the Worker cannot be reached, the existing file is left untouched.

cd /REAIupdate || exit 1
set -a
[ -f /SOCIAL/configs/fx-rates.env ] && . /SOCIAL/configs/fx-rates.env
set +a
URL="${FX_RATES_URL:-https://fx-rates.weareheadless.workers.dev}/latest"

/REAIupdate/reai-venv/bin/python - "$URL" <<'PY' || exit 1
import json, os, sys, tempfile, urllib.request
from datetime import datetime

url = sys.argv[1]
req = urllib.request.Request(url, headers={"User-Agent": "reai-fx-sync/1.0"})
with urllib.request.urlopen(req, timeout=30) as r:
    record = json.load(r)
rates = record.get("rates") or {}
if not all(isinstance(rates.get(k), (int, float)) and rates[k] > 0 for k in ("MXN", "CAD", "EUR")):
    sys.exit(f"incomplete rates from {url}: {rates}")
stamp = datetime.fromisoformat(record["last_updated"].replace("Z", "+00:00"))
out = {
    "last_updated": stamp.astimezone().replace(tzinfo=None).isoformat(),
    "base_code": "USD",
    "rates": {k: rates[k] for k in ("MXN", "CAD", "EUR")},
    "source": record.get("source"),
    "source_updated": record.get("source_updated"),
    "fetched_from": url,
}
os.makedirs("data", exist_ok=True)
fd, tmp = tempfile.mkstemp(dir="data", prefix=".exchange_rates.")
with os.fdopen(fd, "w") as f:
    json.dump(out, f, indent=4)
os.replace(tmp, "data/exchange_rates.json")
os.chmod("data/exchange_rates.json", 0o644)
print(f"Exchange rates updated: {out['rates']} ({record['last_updated']})")
PY

if [ -f data/exchange_rates.json ]; then
    cp data/exchange_rates.json /var/www/reai_assets/ 2>/dev/null || true
    echo "Copied to web assets."
fi
