#!/usr/bin/env bash
set -e

cd /REAIupdate
source reai-venv/bin/activate

export GOOGLE_APPLICATION_CREDENTIALS="/REAIupdate/service-account.json"

exec uvicorn orchestrators.app:app --host 127.0.0.1 --port 8002 --workers 2
