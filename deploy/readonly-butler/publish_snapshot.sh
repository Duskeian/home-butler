#!/bin/sh
# Host-owned, fixed allowlist. Never run from the chat request handler.
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
root=/mnt/nvme_data/butler-pilot
collector="$root/snapshot_readonly.py"
out="$root/export"
[ -f "$collector" ] && [ -d "$out" ] || exit 1
exec 9>"$root/publish.lock"
flock -n 9 || exit 0
tmp=$(mktemp "$out/.snapshot.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
collect() {
    dest=$1
    name=$2
    if value=$(docker exec -i "$dest" python3 - "$name" < "$collector" 2>/dev/null) &&
       printf '%s\n' "$value" | jsonfilter -e '@.observed_at' >/dev/null 2>&1; then
        printf '%s' "$value"
    else
        printf '{}'
    fi
}
{
    printf '{"schema_version":1,"services":'
    collect opencode services
    printf ',"backup":'
    collect opencode backup
    printf ',"door":'
    collect door-monitor door
    printf ',"inbox":'
    collect ai-inbox inbox
    printf '}\n'
} > "$tmp"
jsonfilter -i "$tmp" -e '@.schema_version' | grep -qx 1
mv -f -- "$tmp" "$out/butler-snapshot.json"
