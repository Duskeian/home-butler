#!/bin/sh
set -eu
base=/mnt/nvme_data/docker/household-monitor
action=${1:?action required}
case "$action" in
  started|computed|sent|compute_failed|send_failed)
    day=${2:?date required}
    tmp="$base/gas.$$"
    printf '{"state":"%s","date":"%s"}' "$action" "$day" > "$tmp"
    mv -f "$tmp" "$base/gas.json"
    exit
    ;;
  heartbeat)
    set -- "$base/gas.json"
    [ -s "$1" ] || set -- "$base/empty.json"
    curl --silent --show-error --fail --max-time 12 --config "$base/ingest.curl" \
      --header 'Content-Type: application/json' --data-binary "@$1" \
      http://100.64.0.10:18740/heartbeat >/dev/null
    ;;
  backup|backup-local)
    backup_mode=$1
    work=$(mktemp -d "$base/snapshot.XXXXXX")
    trap 'rm -rf "$work"' EXIT
    umask 077
    gas=/mnt/nvme_data/docker/gas-balance
    snapshot_sqlite='
import sqlite3
import sys
from pathlib import Path
with sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True, timeout=5) as source:
    with sqlite3.connect(":memory:") as snapshot:
        source.backup(snapshot)
        if snapshot.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise SystemExit("invalid database snapshot")
        sys.stdout.buffer.write(snapshot.serialize())
'
    docker exec opencode python3 -c "$snapshot_sqlite" /workspace/gas-balance/readings.db > "$work/readings.db"
    docker exec ai-inbox python3 -c "$snapshot_sqlite" /data/.reminders.sqlite3 > "$work/inbox-reminders.sqlite3"
    docker exec opencode python3 -c "$snapshot_sqlite" /workspace/household-monitor/household-ops.sqlite3 > "$work/household-ops.sqlite3"
    cp "$gas/estimate.py" "$gas/gas_indoor.py" "$gas/gas_weather.py" "$gas/notify-door.sh" \
       "$gas/first-reading.json" "$work/"
    cp "$0" "$work/edge.sh"
    cp "$base/household_ops.py" "$base/run_household_ops.sh" \
       "$base/release_radar.py" "$base/release_radar.sh" "$work/"
    crontab -l | awk '/gas-balance\/notify-door[.]sh|household-monitor\/(edge|run_household_ops|release_radar)[.]sh/' > "$work/household-cron.txt"
    test -s "$work/household-cron.txt"
    printf '%s\n' 'smart-household-backup-v2' > "$work/format.txt"
    set -- format.txt readings.db inbox-reminders.sqlite3 household-ops.sqlite3 \
        estimate.py gas_indoor.py gas_weather.py notify-door.sh first-reading.json edge.sh household_ops.py \
        run_household_ops.sh release_radar.py release_radar.sh household-cron.txt
    if [ -s "$base/gas.json" ]; then
        cp "$base/gas.json" "$work/gas-notification-state.json"
        set -- "$@" gas-notification-state.json
    fi
    tar -czf "$work/snapshot.tar.gz" -C "$work" "$@"
    openssl cms -encrypt -binary -aes-256-gcm -outform DER -in "$work/snapshot.tar.gz" -out "$work/cloud.der" "$base/recovery.crt"
    if [ "$backup_mode" = backup-local ]; then
        cat "$work/cloud.der"
        exit 0
    fi
    hash=$(sha256sum "$work/cloud.der")
    curl --silent --show-error --fail --max-time 25 --config "$base/ingest.curl" \
      --header "X-Content-SHA256: ${hash%% *}" --data-binary "@$work/cloud.der" \
      http://100.64.0.10:18740/backup >/dev/null
    ;;
  *) exit 2 ;;
esac
