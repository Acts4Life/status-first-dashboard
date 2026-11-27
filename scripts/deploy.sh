#!/usr/bin/env bash
# Deploy the dashboard page and collector to app-server.
# First run only: creates the HA www folder (it is root-owned) and installs the cron job.
set -euo pipefail
cd "$(dirname "$0")/.."

HOST=app-server
WWW=/opt/homeassistant/www/status-board
APP=/opt/status-board

ssh "$HOST" "mkdir -p $APP"
if ! ssh "$HOST" "test -w $WWW"; then
  ssh "$HOST" "docker exec homeassistant sh -c 'mkdir -p /config/www/status-board && chown 1000:1000 /config/www/status-board'"
fi

scp -q collector/collector.py "$HOST:$APP/collector.py"
scp -q web/index.html "$HOST:$WWW/index.html"

CRON="* * * * * flock -n $APP/lock /usr/bin/python3 $APP/collector.py >> $APP/collector.log 2>&1"
ssh "$HOST" "(crontab -l 2>/dev/null | grep -v status-board/collector.py; echo '$CRON') | crontab -"
echo "Deployed. Page: /local/status-board/index.html"
