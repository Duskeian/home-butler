#!/bin/sh
set -eu
umask 077

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$SCRIPT_DIR"

CONFIG_FILE="${NSS_CONFIG:-$SCRIPT_DIR/config.json}"
NAVIDROME_CONTAINER="${NAVIDROME_CONTAINER:-navidrome}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
LOG_FILE="${NSS_LOG_PATH:-$SCRIPT_DIR/latest_events.log}"

QUIET=0
for arg in "$@"; do
    if [ "$arg" = "--quiet" ]; then
        QUIET=1
    fi
done

if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -qx "$NAVIDROME_CONTAINER"; then
    TMP_LOG="${LOG_FILE}.tmp"
    if docker logs "$NAVIDROME_CONTAINER" > "${TMP_LOG}.raw" 2>&1; then
        grep -E 'msg=("Now Playing"|Now Playing|"Scrobbled"|Scrobbled)' "${TMP_LOG}.raw" > "$TMP_LOG" || true
        mv "$TMP_LOG" "$LOG_FILE"
        rm -f "${TMP_LOG}.raw"
    else
        rm -f "$TMP_LOG" "${TMP_LOG}.raw"
        printf 'Warning: failed to read logs from container %s\n' "$NAVIDROME_CONTAINER" >&2
    fi
fi

OUT=$("$PYTHON_BIN" "$SCRIPT_DIR/navidrome_smart_shuffle.py" --config "$CONFIG_FILE" "$@")

if [ -z "$OUT" ] || printf '%s\n' "$OUT" | grep -qE "skipping update\.|deferring update\."; then
    if [ "$QUIET" -eq 0 ] && [ -n "$OUT" ]; then
        printf '%s\n' "$OUT"
    fi
    exit 0
fi

printf '=== [%s] ===\n' "$(date '+%Y-%m-%d %H:%M:%S')"
printf '%s\n' "$OUT"

if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -qx "$NAVIDROME_CONTAINER"; then
    docker exec "$NAVIDROME_CONTAINER" /app/navidrome scan >/dev/null 2>&1
fi
