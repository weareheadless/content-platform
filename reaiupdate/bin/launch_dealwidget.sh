#!/bin/bash

# 1. Navigate to the project directory
# (Using absolute path is safer for background tasks)
cd /REAIupdate

# 2. Activate the virtual environment and set PYTHONPATH
source reai-venv/bin/activate
export PYTHONPATH=/REAIupdate

# 3. Execute the script
nohup python3 intelligence/generate_daily_pickv2.py >> dailypick.log 2>&1 &

# 4. Feedback
echo "News Processor started in background."
echo "PID: $!"
echo "Logs are being written to: /REAIupdate/dealwidget.log"
