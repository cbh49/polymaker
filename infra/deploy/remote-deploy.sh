#!/usr/bin/env bash
# Runs ON the EC2 host (via SSM from .github/workflows/deploy-ec2.yml) after
# /opt/polymaker has been reset to origin/main. Rebuilds the image, refreshes
# the systemd units, and restarts the long-running monitor.
set -euo pipefail

APP_ROOT=/opt/polymaker
cd "$APP_ROOT"

# Don't swap the image under a sharp/EV run that is mid-flight.
for unit in polymaker-sharp.service polymaker-ev.service; do
  for _ in $(seq 1 40); do   # up to ~20 minutes
    systemctl is-active --quiet "$unit" || break
    echo "waiting for $unit to finish"
    sleep 30
  done
  if systemctl is-active --quiet "$unit"; then
    echo "$unit still running after 20 minutes; aborting deploy" >&2
    exit 1
  fi
done

echo "building image from $(git rev-parse --short HEAD)"
docker build -f infra/Dockerfile -t polymaker:latest .
docker image prune -f >/dev/null

install -d /etc/systemd/system
cp infra/systemd/*.service infra/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload

systemctl enable --now polymaker-sharp.timer polymaker-ev.timer
# Monitor is long-running; restart so it loads the new image.
systemctl enable polymaker-monitor.service
systemctl restart polymaker-monitor.service

echo "--- status"
systemctl is-active polymaker-monitor.service
systemctl list-timers polymaker-sharp.timer polymaker-ev.timer --no-pager
docker image inspect polymaker:latest --format 'image created {{.Created}}'
