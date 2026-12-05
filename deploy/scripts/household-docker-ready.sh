#!/bin/sh
# Reconcile expected household services once after boot; do not expose new ports.
set -u
PATH=/usr/sbin:/usr/bin:/sbin:/bin
tag=household-boot-ready
services='homeassistant lan-clipboard beszel-agent reminders navidrome feishu-notify opencode door-monitor ipad4-dashboard uptime-kuma beszel ai-inbox music-dl songloft cups'
tail_ip=100.64.0.11
address_ready() { ip -4 -o addr show dev "$1" 2>/dev/null | awk -v ip="$2" '{split($4,a,"/"); if(a[1]==ip) found=1} END {exit !found}'; }
volume_ready() { awk -v p="$1" '$2==p && $4 ~ /(^|,)rw(,|$)/ {ready=1} END {exit !ready}' /proc/mounts; }
may_retry_nav() {
    case "$1" in
      *"failed to bind host port $tail_ip:4533"*'cannot assign requested address'*) return 0 ;;
      *) return 1 ;;
    esac
}
may_retry_household() {
    [ "$#" -eq 7 ] || return 1
    name_arg=$1
    case "$name_arg:$4" in
      homeassistant:255|lan-clipboard:255|reminders:255|feishu-notify:255|opencode:255|ai-inbox:255|door-monitor:255|door-monitor:1) ;;
      *) return 1 ;;
    esac
    [ "$2" = exited ] && [ "$3" = unless-stopped ] && [ -z "$5" ] || return 1
    case "$6" in ''|*[!0-9]*) return 1 ;; esac
    case "$7" in ''|*[!0-9]*) return 1 ;; esac
    [ "$7" -gt 0 ] && [ "$6" -ge "$(($7 - 120))" ] && [ "$6" -le "$(($7 + 180))" ]
}
docker_utc_epoch() {
    value=${1%%.*}
    value=${value%Z}
    date -u -D %Y-%m-%dT%H:%M:%S -d "$value" +%s 2>/dev/null
}
report() { printf '%s\n' "$*"; logger -t "$tag" -- "$*" 2>/dev/null || true; }
if [ "${1-}" = --self-test ]; then
    may_retry_nav "failed to bind host port 100.64.0.11:4533/tcp: cannot assign requested address" || exit 1
    if may_retry_nav "failed to bind host port 100.64.0.11:4533/tcp: address already in use"; then exit 1; fi
    if may_retry_nav "intentionally stopped"; then exit 1; fi
    may_retry_household door-monitor exited unless-stopped 1 '' 983 1000 || exit 1
    may_retry_household ai-inbox exited unless-stopped 255 '' 1019 1000 || exit 1
    for name in homeassistant lan-clipboard reminders feishu-notify opencode ai-inbox door-monitor; do
        may_retry_household "$name" exited unless-stopped 255 '' 1019 1000 || exit 1
    done
    if may_retry_household door-monitor exited unless-stopped 1 '' 879 1000 ||
       may_retry_household ai-inbox exited unless-stopped 255 '' 1181 1000 ||
       may_retry_household ai-inbox exited unless-stopped 0 '' 1019 1000 ||
       may_retry_household ai-inbox exited unless-stopped 255 'port conflict' 1019 1000 ||
       may_retry_household ai-inbox restarting unless-stopped 255 '' 1019 1000 ||
       may_retry_household ai-inbox exited no 255 '' 1019 1000 ||
       may_retry_household historical-container exited unless-stopped 255 '' 1019 1000 ||
       may_retry_household navidrome exited unless-stopped 255 '' 1019 1000 ||
       may_retry_household ai-inbox exited unless-stopped 255 '' invalid 1000; then exit 1; fi
    [ "$(docker_utc_epoch 2026-12-04T00:50:01.898171402Z)" = 1796345401 ] || exit 1
    printf 'retry classification: PASS\n'
    exit 0
fi
if [ "${1-}" = --check ]; then
    volume_ready /mnt/nvme_data && volume_ready /mnt/camera_rec &&
    address_ready br-lan 192.168.1.2 && address_ready tailscale0 "$tail_ip"
    exit $?
fi
[ "$#" -eq 0 ] || exit 2
exec 9>/var/lock/household-boot-ready.lock
flock -n 9 || exit 0
boot_epoch=$(awk '$1 == "btime" { print $2; exit }' /proc/stat)
boot_age=$(cut -d. -f1 /proc/uptime)
case "$boot_age" in ''|*[!0-9]*) boot_age=999999 ;; esac
attempt=0
missing=''
while [ "$attempt" -lt 48 ]; do
    attempt=$((attempt+1))
    missing=''
    if ! volume_ready /mnt/nvme_data || ! volume_ready /mnt/camera_rec; then
        missing='persistent storage not mounted'
    elif ! address_ready br-lan 192.168.1.2 || ! address_ready tailscale0 "$tail_ip"; then
        missing='expected LAN or Tailscale address not available'
    elif ! docker info >/dev/null 2>&1; then
        missing='Docker not ready'
    else
        for name in $services; do
            status=$(docker inspect --format '{{.State.Status}}' "$name" 2>/dev/null) || status=missing
            if [ "$name" = navidrome ] && [ "$status" != running ]; then
                error=$(docker inspect --format '{{.State.Error}}' navidrome 2>/dev/null || true)
                if may_retry_nav "$error"; then
                    if docker start navidrome >/dev/null 2>&1; then
                        status=$(docker inspect --format '{{.State.Status}}' navidrome 2>/dev/null || true)
                        report 'Navidrome started after its Tailscale bind address became available'
                    fi
                fi
            fi
            # Only the affected always-on household services, only once per real boot.
            # Create /etc/household-boot-skip/NAME to keep a service stopped for maintenance.
            if [ "$name" != navidrome ] && [ "$status" = exited ] && [ "$boot_age" -le 300 ] &&
               [ ! -e "/etc/household-boot-skip/$name" ] && [ ! -e "/var/run/household-boot-tried-$name" ]; then
                policy=$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$name" 2>/dev/null || true)
                exit_code=$(docker inspect --format '{{.State.ExitCode}}' "$name" 2>/dev/null || true)
                state_error=$(docker inspect --format '{{.State.Error}}' "$name" 2>/dev/null || true)
                finished=$(docker inspect --format '{{.State.FinishedAt}}' "$name" 2>/dev/null || true)
                finished_epoch=$(docker_utc_epoch "$finished" || true)
                if may_retry_household "$name" "$status" "$policy" "$exit_code" "$state_error" "$finished_epoch" "$boot_epoch" &&
                   (set -C; : > "/var/run/household-boot-tried-$name") 2>/dev/null; then
                    if docker start "$name" >/dev/null 2>&1; then
                        status=$(docker inspect --format '{{.State.Status}}' "$name" 2>/dev/null || true)
                        report "Boot recovery started $name (previous exit $exit_code)"
                    else
                        report "Boot recovery could not start $name; not retrying this boot"
                    fi
                fi
            fi
            if [ "$name" = navidrome ] && [ "$status" = running ]; then
                mode=$(docker inspect --format '{{.HostConfig.NetworkMode}}' navidrome 2>/dev/null || true)
                nets=$(docker inspect --format '{{len .NetworkSettings.Networks}}' navidrome 2>/dev/null || true)
                wanted=$(docker inspect --format '{{range index .HostConfig.PortBindings "4533/tcp"}}{{.HostIp}}:{{.HostPort}} {{end}}' navidrome 2>/dev/null || true)
                if [ "$mode" = bridge ] && [ "$nets" = 0 ] &&
                   [ "$wanted" = '127.0.0.1:4533 192.168.1.2:4533 100.64.0.11:4533 ' ]; then
                    if docker network connect bridge navidrome >/dev/null 2>&1; then
                        report 'Restored Navidrome original Docker bridge endpoint'
                    fi
                fi
                status_code=$(curl --noproxy '*' --max-time 3 -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4533/ || true)
                case "$status_code" in 2??|3??) ;; *) missing="$missing navidrome(http:$status_code)";; esac
            fi
            health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null || true)
            if [ "$status" != running ] || { [ "$health" != none ] && [ "$health" != healthy ]; }; then
                missing="$missing $name($status/$health)"
            fi
        done
        if [ -z "$missing" ]; then
            report 'Boot readiness: all 15 expected containers running; configured Docker health checks healthy'
            exit 0
        fi
    fi
    sleep 5
done
report "Boot readiness incomplete:$missing"
exit 1
