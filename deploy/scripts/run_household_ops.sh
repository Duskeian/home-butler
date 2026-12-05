#!/bin/sh
set -eu
base=/mnt/nvme_data/docker/household-monitor
www=/mnt/nvme_data/www/ipad4-dashboard
case "${1:-}" in
  collect)
    tmp=$(mktemp "$www/.household.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    docker exec -i opencode python3 /workspace/household-monitor/household_ops.py collect < "$www/env.json" > "$tmp"
    test -s "$tmp"
    chmod 644 "$tmp"
    mv -f "$tmp" "$www/household.json"
    snapshot=$(docker exec -i opencode python3 /workspace/household-monitor/household_ops.py snapshot < "$www/household.json")
    printf '%s' "$snapshot" | curl --silent --show-error --fail --max-time 12 \
      --config "$base/ingest.curl" --header 'Content-Type: application/json' --data-binary @- \
      http://100.64.0.10:18740/snapshot >/dev/null
    ;;
  daily)
    docker exec opencode python3 /workspace/household-monitor/household_ops.py daily
    ;;
  *) exit 2 ;;
esac
