#!/usr/bin/env bash
set -e

# Kill any existing pm2 daemons
pkill -f "PM2.*God Daemon" 2>/dev/null || true
sleep 1

# Clean up old socket files
rm -f /home/admin/.pm2/*.sock /home/admin/.pm2/pm2.pid 2>/dev/null || true

# Start pm2 with the REAIupdate ecosystem config
cd /REAIupdate
pm2 start /REAIupdate/ecosystem.config.js

# Save the pm2 process list so it survives reboot
pm2 save

echo ""
echo "--- PM2 Status ---"
pm2 list
