#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON_BIN=${READER_PYTHON:-python3}
IMAGE=${READER_IMAGE:-ddsderek/reader@sha256:85b965fe4e024c863286a5b0c40ccd577979ea8eb0e7128fdc9a99948158b435}
SANDBOX_NAME=${READER_SANDBOX_NAME:-reader-sandbox-$$}
SANDBOX_PORT=${READER_SANDBOX_PORT:-14396}
case "$SANDBOX_PORT" in
    *[!0-9]*|'') echo "ERROR: invalid READER_SANDBOX_PORT: $SANDBOX_PORT" >&2; exit 2 ;;
esac
tmp_dir=$(mktemp -d /tmp/reader-sandbox.XXXXXX)
container_id=""

cleanup() {
    if [ -n "$container_id" ]; then
        docker rm -f "$container_id" >/dev/null 2>&1 || true
    fi
    rm -rf "$tmp_dir"
}
trap cleanup EXIT INT TERM

mkdir -p "$tmp_dir/storage" "$tmp_dir/logs"
chown -R 1000:1000 "$tmp_dir/storage" "$tmp_dir/logs" 2>/dev/null || chmod 777 "$tmp_dir/storage" "$tmp_dir/logs"

container_id=$(docker run -d --rm \
    --name "$SANDBOX_NAME" \
    --memory=768m \
    -p "127.0.0.1:${SANDBOX_PORT}:8080" \
    -e TZ=Asia/Shanghai \
    -e SPRING_PROFILES_ACTIVE=prod \
    -e READER_APP_SECURE=false \
    -e READER_APP_CACHECHAPTERCONTENT=false \
    -v "$tmp_dir/logs:/logs" \
    -v "$tmp_dir/storage:/storage" \
    "$IMAGE" \
    java -Xmx384m -jar /app/bin/reader.jar)

ready=0
i=0
while [ "$i" -lt 60 ]; do
    if "$PYTHON_BIN" -c 'import sys, urllib.request; urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/reader3/getUserInfo", timeout=2).read()' "$SANDBOX_PORT" >/dev/null 2>&1; then
        ready=1
        break
    fi
    i=$((i + 1))
    sleep 1
done

if [ "$ready" -ne 1 ]; then
    echo "ERROR: $SANDBOX_NAME failed to become ready within 60s" >&2
    exit 1
fi

"$PYTHON_BIN" -B "$SCRIPT_DIR/monthly_expand_sources.py" \
    --sandbox-base "http://127.0.0.1:${SANDBOX_PORT}/reader3" \
    "$@"
