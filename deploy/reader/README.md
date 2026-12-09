# Private Reader Library (`deploy/reader/`)

**English** | [简体中文](README.zh-CN.md)

A self-contained, LAN/Tailscale-only mobile novel reading module built on Legado Web 3.0 ([`ddsderek/reader`](https://hub.docker.com/r/ddsderek/reader), pinned to a fixed image digest at deploy time), enhanced with a non-invasive frontend UI patch (`v5`), an eye-care green default reading config, and a serial-novel freshness book-source curation toolkit.

> [!WARNING]
> **Security & Copyright Notice**
> - This setup uses `READER_APP_SECURE=false` for passwordless private access inside your LAN/Tailscale mesh. **Never** expose `READER_PORT` directly to the public internet or forward it on your router.
> - No book sources, copyrighted novel text, or prebuilt JAR binaries are bundled in this repository. Users configure their own source feeds and are responsible for complying with local laws and source-site terms.

## Prerequisites

- Docker Engine + Docker Compose v2 (`docker compose`)
- Python **3.10+** (standard library only; zero `pip` dependencies)
- JDK (`jar` command) if you build the optional `reader-custom.jar` UI patch

## Features

1. **Isolated & Hardened Docker Compose (`1 GiB` container / `512 MiB` JVM heap cap)**
   - Runs independently in its own directory (`mem_limit: 1024m`, `java -Xmx512m`, pinned image digest, read-only `reader-custom.jar` mount, `json-file` log rotation `10m x 3`; idle RAM ~350–450 MiB, CPU < 1%).
   - Binds strictly to LAN/localhost (plus optional Tailscale IP).
2. **Non-Invasive UI Patch (`scripts/build_ui_patch.py`, UI version `20261208-v5`)**
   - Patches `BOOT-INF/classes/web/index.html` inside `reader.jar` without modifying backend Java code:
     - **5 Themes**: Apple White, WeRead, Parchment, Eye-Care Sage, Midnight Dark (`🎨 换肤`, stored in browser `localStorage`).
     - **Explicit Search Buttons**: Adds visible search buttons and `enterkeyhint="search"` for mobile keyboards.
     - **Pure-CSS Mobile Collapse**: Collapses sidebar settings by default on `<= 768px` viewports so the bookshelf appears immediately on the first screen.
     - **iOS Home Screen PWA Auto-Update**: Compares `<meta name="reader-ui-ver">` and `/reader3/getUserConfig` `@updateTime` on open/resume, clears stale Service Worker caches asynchronously, and provides a manual `🔄 刷新` button.
3. **Eye-Care Default Reading Config (`config/userConfig.example.json`)**
   - Pre-configures `"Eye-Care Green"` (`#C8ECC8` background, `#162B16` text, `20px` font, `1.7` line height, `animateMSTime: 0` for lag-free horizontal swipe).
4. **Serial-Novel Freshness Curation (`scripts/curate_book_sources.py` & `scripts/verify_serial_all.py`)**
   - Aggregates public Legado feeds, probes public HTTP endpoints (blocking loopback/private/link-local SSRF targets by default), imports candidates into a disposable/test Reader instance, and benchmarks sources at low concurrency (`workers=3`, `timeout=8s`, scoped checkpoints every 60 sources) against user-chosen **active ongoing serial novels**.
   - Drops lagging/abandoned scraper sites below `75%` of the top-5 median chapter count while protecting active bookshelf origins.
5. **Automated 7-Day Health Check & 30-Day Isolated Sandbox Expansion**
   - **Weekly check (`scripts/weekly_verify_sources.py`, `scripts/run_weekly_verify.example.sh`)**: Dynamically picks benchmark titles from the bookshelf (falling back to `config/benchmark_books.example.json`), aborts safely on zero-hit outages, protects shelf origins and light-novel sources, and auto-disables (`enabled: false`) sources only after **2 consecutive weekly failures** (saving pre-write backups and updating `latest_benchmark_ref.json`).
   - **Monthly sandbox expansion (`scripts/monthly_expand_sources.py`, `scripts/run_monthly_expand.example.sh`)**: Spins up an ephemeral `--rm` `reader-sandbox` container (`127.0.0.1:14396`, `-Xmx384m`) to benchmark incremental upstream sources against `max(sandbox_ref, weekly_ref)`, archives `candidates_YYYYMM.json`, and auto-replenishes production up to `monthly_target_enabled` (capped by `monthly_max_add`) only when active normal sources drop below `monthly_min_enabled` (default `40`). Optional webhook notifications via `READER_NOTIFY_WEBHOOK`.

## Quick Start

### 1. Start the Container

```bash
cd deploy/reader
cp .env.example .env
# Edit .env with your READER_LAN_IP, READER_DATA_DIR, and READER_PORT
set -a && . ./.env && set +a
DATA_DIR="${READER_DATA_DIR:-./data}"
mkdir -p "$DATA_DIR/logs" "$DATA_DIR/storage"
chown -R 1000:1000 "$DATA_DIR/logs" "$DATA_DIR/storage"
chmod 750 "$DATA_DIR/logs" "$DATA_DIR/storage"
docker compose -f docker-compose.example.yml --env-file .env up -d
```

Verify the API responds (replace port if customized in `.env`):

```bash
curl -s "http://127.0.0.1:${READER_PORT:-4396}/reader3/getBookSources" | head -c 200
```

### 2. (Optional) Apply the Mobile & PWA UI Patch

Extract `reader.jar` from your running container and patch its exact `index.html` (avoiding image tag drift):

```bash
mkdir -p out/jar/BOOT-INF/classes/web
docker cp reader:/app/bin/reader.jar "$DATA_DIR/reader-custom.jar"
python scripts/build_ui_patch.py --input-jar "$DATA_DIR/reader-custom.jar" --output out/index.html
cp out/index.html out/jar/BOOT-INF/classes/web/index.html
jar uf "$DATA_DIR/reader-custom.jar" -C out/jar BOOT-INF/classes/web/index.html
chown 1000:1000 "$DATA_DIR/reader-custom.jar"
```

Then uncomment the `reader-custom.jar:/app/bin/reader.jar:ro` mount in `docker-compose.example.yml` and recreate the container (`docker compose -f docker-compose.example.yml --env-file .env up -d`).

### 3. (Optional) Apply the Eye-Care Default Config

Always stop the container before editing JSON files directly on disk:

```bash
docker stop reader
mkdir -p "$DATA_DIR/storage/data/default"
if [ -f "$DATA_DIR/storage/data/default/userConfig.json" ]; then cp "$DATA_DIR/storage/data/default/userConfig.json" "$DATA_DIR/storage/data/default/userConfig.json.bak"; fi
cp config/userConfig.example.json "$DATA_DIR/storage/data/default/userConfig.json"
chown 1000:1000 "$DATA_DIR/storage/data/default/userConfig.json"
chmod 600 "$DATA_DIR/storage/data/default/userConfig.json"
docker start reader
```

### 4. (Optional) Curate Book Sources

Run live validation against a **disposable, network-restricted test Reader instance** (e.g. bound to `127.0.0.1:4397`) rather than your main library when evaluating untrusted third-party source rules:

```bash
# Start a temporary isolated Reader instance for untrusted rule evaluation
# (uses :latest on purpose: disposable sandbox; production pins a digest — see docker-compose.example.yml)
docker run -d --name reader-sandbox --rm --memory=1024m -p 127.0.0.1:4397:8080 ddsderek/reader:latest

# Stage 1: Aggregate public feeds & HTTP liveness probe -> ./cache/http_alive.json
python scripts/curate_book_sources.py --reader-base http://127.0.0.1:4397/reader3 --allow-empty-shelf --stage http-only

# Stage 2: Explicitly opt in to importing candidates into the sandbox & benchmark serial freshness
python scripts/verify_serial_all.py \
  --reader-base http://127.0.0.1:4397/reader3 \
  --import-to-reader --allow-empty-shelf \
  --serial-books "OngoingBookA,OngoingBookB"

docker stop reader-sandbox
```

### 5. (Optional) Scheduled Weekly Check & Monthly Sandbox Expansion

Copy `config/benchmark_books.example.json` to `config/benchmark_books.json` and customize `fallback_books`, then run or schedule via `cron`:

```bash
# Weekly health check (dry-run first)
sh scripts/run_weekly_verify.example.sh --dry-run

# Monthly isolated sandbox expansion (use --allow-fake-ip if behind transparent proxy 198.18.0.0/15)
sh scripts/run_monthly_expand.example.sh --dry-run
```

## Offline Unit Tests

```bash
cd deploy/reader
python -B -m unittest discover -s tests -v
```

For full architecture, rollback, and JVM memory-protection details, see [`docs/architecture.md`](docs/architecture.md) *(Chinese)*.
