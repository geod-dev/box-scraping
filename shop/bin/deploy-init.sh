#!/bin/sh
# Entry point of the shop-init service: runs the Shopware Deployment Helper (install on the
# first deployment, update afterwards), with one retry, since a first install right after the
# image builds can fail on a loaded server.
#
# Container logs of a one-shot service are hard to reach from Coolify, so the output of the
# last run is also written to the media volume, at a path only the deployer knows
# (INIT_LOG_TOKEN), with the administrator password masked. Without the token, no file.
set -u

log_file=""
if [ -n "${INIT_LOG_TOKEN:-}" ]; then
  mkdir -p /var/www/html/public/media/_deploy
  log_file="/var/www/html/public/media/_deploy/${INIT_LOG_TOKEN}.log"
fi

status=1
for attempt in 1 2; do
  php vendor/bin/shopware-deployment-helper run > /tmp/deploy-init.log 2>&1
  status=$?
  cat /tmp/deploy-init.log
  [ "$status" -eq 0 ] && break
  echo "deployment helper failed with exit code $status (attempt $attempt)"
  [ "$attempt" -lt 2 ] && sleep 30
done

if [ -n "$log_file" ]; then
  if [ -n "${INSTALL_ADMIN_PASSWORD:-}" ]; then
    sed "s|${INSTALL_ADMIN_PASSWORD}|***|g" /tmp/deploy-init.log > "$log_file"
  else
    cp /tmp/deploy-init.log "$log_file"
  fi
  echo "exit code: $status ($(date -u +%Y-%m-%dT%H:%M:%SZ))" >> "$log_file"
fi

exit "$status"
