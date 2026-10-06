#!/usr/bin/env bash
export GOOGLE_APPLICATION_CREDENTIALS="/REAIupdate/service-account.json"

# Path to your virtual environment
VENV_PATH="/REAIupdate/reai-venv"

# Path to your update script
UPDATE_SCRIPT="/REAIupdate/update-qdrantv2.py"

# Path to your log file
LOG_FILE="/REAIupdate/update.log"

# Activate the virtual environment
source "${VENV_PATH}/bin/activate"

# Run the update script, appending stdout and stderr to the log
#python "${UPDATE_SCRIPT}" >> "${LOG_FILE}" 2>&1

# If you prefer to run it in the background, add 'nohup' and '&', like:
nohup python "${UPDATE_SCRIPT}" >> "${LOG_FILE}" 2>&1 &

