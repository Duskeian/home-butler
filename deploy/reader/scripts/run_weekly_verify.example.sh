#!/bin/sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON_BIN=${READER_PYTHON:-python3}
exec "$PYTHON_BIN" -B "$SCRIPT_DIR/weekly_verify_sources.py" "$@"
