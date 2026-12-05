#!/bin/sh
set -eu
root=/mnt/nvme_data/docker/household-monitor
gas=/mnt/nvme_data/docker/gas-balance/notify-door.sh
umask 077
mkdir -p "$root/original"
if ! grep -q 'household-monitor/edge.sh' "$gas"; then
  cp -p "$gas" "$root/original/notify-door.sh"
  awk '
    /^GAS_WEATHER_JSON=/ {
      print "reporter=/mnt/nvme_data/docker/household-monitor/edge.sh"
      print "report_date=$(date +%F)"
      print "report() { [ \"$mode\" != send ] || /bin/sh \"$reporter\" \"$1\" \"$report_date\" || echo \"Household status recording failed: $1\" >&2; }"
      print "phase=compute_failed"
      print "trap '\''rc=$?; [ \"$rc\" = 0 ] || report \"$phase\"'\'' EXIT"
      print "report started"
    }
    /^"\$docker" exec feishu-notify python3 -c/ {
      print "report computed"
      print "phase=send_failed"
    }
    { print }
    END { print "report sent" }
  ' "$gas" > "$gas.next"
  grep -q '^report computed$' "$gas.next"
  grep -q '^report started$' "$gas.next"
  /bin/sh -n "$gas.next"
  chmod 700 "$gas.next"
  mv -f "$gas.next" "$gas"
fi
crontab -l > "$root/cron.current"
test -e "$root/original/crontab" || cp "$root/cron.current" "$root/original/crontab"
awk '!/household-monitor\/edge[.]sh /' "$root/cron.current" > "$root/cron.next"
cat >> "$root/cron.next" <<'CRON'
* * * * * /bin/sh /mnt/nvme_data/docker/household-monitor/edge.sh heartbeat 2>/dev/null
25 3 * * * /bin/sh /mnt/nvme_data/docker/household-monitor/edge.sh backup > /mnt/nvme_data/docker/household-monitor/backup.log 2>&1
CRON
crontab "$root/cron.next"
rm -f "$root/cron.current" "$root/cron.next"
/bin/sh "$gas" --dry-run >/dev/null
/bin/sh "$root/edge.sh" heartbeat
