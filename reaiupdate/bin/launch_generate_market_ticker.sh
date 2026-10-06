#!/bin/bash

# 1. Navigate to the project directory
cd /REAIupdate

# 2. Activate the virtual environment and set PYTHONPATH
source reai-venv/bin/activate
export PYTHONPATH=/REAIupdate

# 3. Execute the script
nohup python3 intelligence/generate_market_tickerv2.py >> market_ticker.log 2>&1 &

# 4. Feedback
echo "Market Ticker updated"
echo "PID: $!"
