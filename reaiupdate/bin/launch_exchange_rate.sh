#!/bin/bash
# Fetch and cache latest exchange rates for USD → MXN, CAD, EUR.
# Runs daily via cron. The cache file is used by pipeline scripts
# (standalone_enricher, seo_listings_sync, etc.)

cd /REAIupdate || exit 1

# Load .env so EXCHANGE_RATE_API_KEY is available (cron doesn't source .env).
set -a
[ -f .env ] && . ./.env
set +a

# Activate venv and run the exchange rate manager to refresh cache
PYTHONPATH=/REAIupdate /REAIupdate/reai-venv/bin/python -c "
from lib.exchange_rate_manager import get_exchange_rate
rates = get_exchange_rate()
if rates:
    print(f'Exchange rates updated: {rates}')
else:
    print('Failed to fetch exchange rates')
    exit(1)
" 2>&1

# Also copy to web assets for other services
if [ -f data/exchange_rates.json ]; then
    cp data/exchange_rates.json /var/www/reai_assets/ 2>/dev/null || true
    echo "Copied to web assets."
fi
