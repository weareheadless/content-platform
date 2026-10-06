#!/bin/bash
# Cron wrapper for check_locked_drives.py
# Runs from the project root, activates the venv.
cd /REAIupdate || exit 1
source reai-venv/bin/activate
python scripts/check_locked_drives.py >> data/logs/check_locked_drives.log 2>&1
