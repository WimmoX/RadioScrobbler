#!/usr/bin/env bash
# Full daily cycle: scrape every station -> match -> refresh every
# "RadioScrobbler - " playlist. Works on the Mac (uses .venv) and in the
# container (system python). One failing step does not stop the rest; the
# exit code is the number of failed steps (0 = all good).
#
# Optional: HC_PING_URL (healthchecks.io ping URL). The run pings /start,
# then /<number of failed steps> with the tail of the log, so a missed or
# failed run turns into a notification. Without it the script just runs.
#
# Usage: ./full_sync.sh            (Mac or inside the container)
#        docker exec radioscrobbler ./full_sync.sh

set -u
cd "$(dirname "$0")"

if [ -x .venv/bin/python3 ]; then PY=.venv/bin/python3; else PY=python3; fi
LOG_DIR=${LOG_DIR:-logs}
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/full_sync_$(date +%Y%m%d_%H%M%S).log"

# Never two runs at once: they would share one Spotify budget and one database.
# (flock is in the container; macOS has none, there the check is skipped.)
if command -v flock >/dev/null; then
  exec 9>"$LOG_DIR/.full_sync.lock"
  if ! flock -n 9; then
    echo "Another full_sync is still running, skipping this one."
    exit 0
  fi
fi

exec > >(tee -a "$LOG") 2>&1

hc_ping() {  # $1 = /start or /<exit code>; sends the log tail as body
  [ -n "${HC_PING_URL:-}" ] || return 0
  tail -c 10000 "$LOG" | "$PY" -c '
import sys, urllib.request
try:
    urllib.request.urlopen(sys.argv[1], data=sys.stdin.buffer.read(), timeout=15)
except Exception as e:
    print(f"(healthchecks ping failed: {e})")
' "${HC_PING_URL%/}$1"
}

failures=0
step() {
  echo "=== $(date '+%H:%M:%S') $*"
  "$@" || { echo "!!! failed: $*"; failures=$((failures + 1)); }
}

echo "full_sync started $(date '+%Y-%m-%d %H:%M:%S %Z')"
hc_ping /start

# Every known station; add_station.py / remove_station.py keep this list current.
# A source that's briefly down (relisten.nl gave 508s on 2026-12-06) gets a few
# more tries, SCRAPE_RETRY_WAITS seconds apart, before matching starts; only the
# last try counts. A relisten station still failing then falls back to
# OnlineRadioBox (7 days, not every station has data there); when that works
# it is a warning ("~~~ fallback used"), not a failed step.
SCRAPE_RETRY_WAITS=${SCRAPE_RETRY_WAITS:-"180 300 600"}
retry=()
for s in $("$PY" -c 'import stations; print(" ".join(stations.STATIONS))'); do
  echo "=== $(date '+%H:%M:%S') $PY scrape.py $s"
  "$PY" scrape.py "$s" || { echo "--- scrape $s failed, will retry"; retry+=("$s"); }
done
for wait in $SCRAPE_RETRY_WAITS; do
  [ ${#retry[@]} -gt 0 ] || break
  echo "--- waiting ${wait}s before retrying: ${retry[*]}"
  sleep "$wait"
  left=()
  for s in "${retry[@]}"; do
    echo "=== $(date '+%H:%M:%S') $PY scrape.py $s (retry)"
    "$PY" scrape.py "$s" || left+=("$s")
  done
  retry=(${left[@]+"${left[@]}"})
done
for s in ${retry[@]+"${retry[@]}"}; do
  if "$PY" -c "import sys, stations; sys.exit(sys.argv[1] not in stations.RELISTEN_SLUGS)" "$s"; then
    echo "=== $(date '+%H:%M:%S') fallback: $PY scrape.py $s --source onlineradiobox"
    if "$PY" scrape.py "$s" --source onlineradiobox; then
      echo "~~~ fallback used: $s via onlineradiobox (relisten kept failing)"
      continue
    fi
    echo "--- no OnlineRadioBox fallback for $s either"
  fi
  echo "!!! failed: scrape.py $s (after retries)"
  failures=$((failures + 1))
done

step "$PY" match_relisten.py
step "$PY" match_tracks.py

# Remember what the playlists hold now, so the report can name what changed.
"$PY" report.py snapshot || echo "(playlist snapshot failed; the report will show counts only)"

# The maintained playlists (see PROGRESS.md, "Welke playlists worden bijgehouden").
b() { step "$PY" build_playlist.py "$@"; }
# A top 90 per station, for every station in stations.py (top90_playlists).
while IFS=$'\t' read -r name station; do
  b "$name" --top 90 --station "$station" < /dev/null
done < <("$PY" stations.py top90)
# The extra ones:
b "RadioScrobbler - Kink Distortion Sunday morning" --daynr 7 --daypart 1 --top 90 --station kinkdistortion
b "RadioScrobbler - Vrijdagavond" --daynr 5 --daypart 3 --top 90 \
  --station pingclass --station kinkclassics --station radio2
b "RadioScrobbler - StuBru Top 90 Zondagochtend" --daynr 7 --daypart 1 --top 90 --station be/studiobrussel
b "RadioScrobbler - Zeilsteen Top 90 Zondagochtend" --daynr 7 --daypart 1 --top 90 --station zeilsteen
b "RadioScrobbler - NPO Radio 2 Top 90 Zondagochtend" --daynr 7 --daypart 1 --top 90 --station radio2

# Daily report mail (only sends when SMTP_PASSWORD is set; see report.py).
step "$PY" report.py send "$LOG" "$failures"

echo "full_sync finished $(date '+%Y-%m-%d %H:%M:%S %Z'): $failures failed step(s). Log: $LOG"
code=$(( failures > 255 ? 255 : failures ))
hc_ping "/$code"
exit "$code"
