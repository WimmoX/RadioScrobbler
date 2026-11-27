#!/usr/bin/env bash
# Container entrypoint: run full_sync.sh once a day at RUN_AT (local time,
# TZ is set in the image). A missed day (container down) is not caught up
# here; healthchecks.io notices it instead (see full_sync.sh).

set -u
RUN_AT=${RUN_AT:-06:00}
cd "$(dirname "$0")"

echo "scheduler: daily run at $RUN_AT ($(date +%Z)); manual run: docker exec radioscrobbler ./full_sync.sh"
while true; do
  now=$(date +%s)
  next=$(date -d "today $RUN_AT" +%s)
  [ "$next" -le "$now" ] && next=$(date -d "tomorrow $RUN_AT" +%s)
  echo "scheduler: next run $(date -d "@$next" '+%Y-%m-%d %H:%M %Z')"
  sleep $(( next - now ))
  ./full_sync.sh || true
done
