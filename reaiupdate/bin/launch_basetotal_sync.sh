#!/bin/bash
# Cron wrapper for sync_basetotal.py
# Runs from the project root, activates the venv.
cd /REAIupdate || exit 1
source reai-venv/bin/activate
python scripts/sync_basetotal.py >> data/logs/basetotal_sync.log 2>&1
