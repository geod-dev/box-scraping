#!/bin/sh
# Entry point of the shop-init service: runs the Shopware Deployment Helper (install on the
# first deployment, update afterwards), with one retry: the first install, right after the
# image builds on a busy server, failed once in production (2026-12-08) and passed on retry.
set -u

status=1
for attempt in 1 2; do
  php vendor/bin/shopware-deployment-helper run
  status=$?
  [ "$status" -eq 0 ] && break
  echo "deployment helper failed with exit code $status (attempt $attempt)"
  [ "$attempt" -lt 2 ] && sleep 30
done
exit "$status"
