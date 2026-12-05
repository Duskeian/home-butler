#!/bin/sh
set -eu
channel=x86_64
if [ -d /sys/firmware/efi ]; then channel=x86_64_efi; fi
exec /usr/bin/docker exec opencode python3 /workspace/household-monitor/release_radar.py "$channel" "$@"
