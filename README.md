# Home Butler

**English** | [简体中文](README.zh-CN.md)

Multi-site home automation, security health checks, gas/to-do morning briefs, router anomaly monitoring, and encrypted off-site backups (**Primary Edge Router + Secondary Site + Cloud Guard Node + Feishu/Webhook Integration**).

> [!NOTE]
> This is a sanitized open-source release: all real IP addresses, domains, home addresses, member names, device IDs, MAC addresses, Wi-Fi SSIDs, and credentials have been replaced with example placeholders (RFC 5737 / RFC 6598 / RFC 1918 ranges). Replace them with your own environment values per `.env.example` before deploying.

## Architecture Overview

```mermaid
flowchart LR
    subgraph SiteA["Primary Edge Router · Site A (edge-site-a)"]
        direction TB
        A_INFO["LAN: 192.168.1.2 / TS: 100.64.0.11"]
        subgraph A_SVC["Local Services & Docker Containers"]
            direction LR
            S1["door-monitor\nDoor-access events & clip verification"]
            S2["gas-balance\nGas estimation & 09:00 morning brief"]
            S3["ai-inbox\nDocument / image archiving & due reminders"]
            S4["opencode + feishu-bridge\nAI chat & fixed commands"]
            S5["songloft / navidrome\nHome music & speaker playback"]
            S6["beszel + asus-log-monitor\nHost & router security monitoring"]
            S7["reader\nPrivate novel library & curated sources"]
            S8["door-identity\nLocal identity recognition"]
            S9["navidrome-smart-shuffle\nAdaptive playlist engine"]
        end
        A_INFO --- A_SVC
    end

    subgraph Cloud["Cloud Guard Node · Cloud (cloud-node)"]
        direction TB
        C_INFO["Public: 203.0.113.10 / TS: 100.64.0.10"]
        C_SVC["Scheduled health checks · Feishu alerts · Encrypted CMS backups"]
        C_INFO --- C_SVC
    end

    subgraph SiteB["Secondary Site · Site B (edge-site-b)"]
        direction TB
        B_INFO["TS: 100.64.0.12"]
        B_NVR["NVR: 10.10.0.100"]
        B_INFO --- B_NVR
    end

    SiteA <-->|"Tailscale (WireGuard)\nHeartbeats / Encrypted backups / State snapshots"| Cloud
    Cloud -->|"Scheduled health checks & Feishu alerts"| SiteB
```

> [!NOTE]
> The diagram shows the home system architecture, including third-party services (door-monitor, songloft, beszel, and Navidrome itself) whose code is not in this repo; `door-identity`, `reader`, and `navidrome-smart-shuffle` (the adaptive playlist engine running alongside Navidrome) are covered in their own sections below.

## Repository Layout

| Path | Description |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | Contributor & AI agent guidelines — reuse-first & privacy boundaries *(Chinese)* |
| [`.env.example`](.env.example) | Environment variable template (node IPs, site names, weather coordinates, recovery key dir) |
| [`docs/architecture-and-handoff.md`](docs/architecture-and-handoff.md) | Overall architecture, service entrypoints, module design, cron jobs, and ops constraints *(Chinese)* |
| [`docs/cloud-collaboration.md`](docs/cloud-collaboration.md) | Edge-to-cloud collaboration and OpenSSL CMS off-site backup design *(Chinese)* |
| [`docs/security-and-roadmap.md`](docs/security-and-roadmap.md) | Node roles, security hardening checklist, and roadmap *(Chinese)* |
| [`docs/weather-monitoring.md`](docs/weather-monitoring.md) | Outdoor weather and NVR sky-brightness monitoring *(Chinese)* |
| [`docs/esp32-ble-gateway.md`](docs/esp32-ble-gateway.md) | ESP32-C3 BLE gateway and Home Assistant / alarm notes *(Chinese)* |
| [`docs/opencode-backup-restore.md`](docs/opencode-backup-restore.md) | OpenCode session database encrypted backup and restore manual *(Chinese)* |
| [`deploy/scripts/`](deploy/scripts/) | Edge checks, cloud monitor, Feishu commands/briefs, backup verification, router inventory, Grok brief |
| [`deploy/systemd/`](deploy/systemd/) | `systemd` service units and OpenWrt/iStoreOS boot-readiness init script |
| [`deploy/readonly-butler/`](deploy/readonly-butler/) | Read-only home state aggregator and Feishu routing prototype with unit tests *(Chinese docs)* |
| [`deploy/door-identity/`](deploy/door-identity/) | **Bilingual (`EN`/`ZH`)** — Local-first door-access identity system v4.1 (pure-CPU 24×7 face + clothing ReID, optional local GPU vision, optional cloud fallback, review UI & unit tests) |
| [`deploy/reader/`](deploy/reader/) | **Bilingual (`EN`/`ZH`)** — Private novel reader module (Legado Web 3.0 Docker Compose, mobile/iOS PWA UI patch v5, eye-care default config, and serial-freshness book-source curation scripts) |
| [`deploy/navidrome-smart-shuffle/`](deploy/navidrome-smart-shuffle/) | **Bilingual (`EN`/`ZH`)** — Zero-dependency adaptive playlist engine for Navidrome (listening-behavior scoring, 5-dimension taste profile, 80/20 exploration with smooth energy transitions, optional 1–5 star rating sync, unit tests) |

## Quick Start

1. **Prepare configuration**:
   ```bash
   cp .env.example .env
   ```
   Update `.env` with your own node IPs (`CLOUD_HOST`, `SITE_A_LAN_IP`, `SITE_B_NVR_IP`), weather coordinates (`WEATHER_LAT` / `WEATHER_LON`), and recovery key directory (`RECOVERY_KEY_DIR`).

2. **Deploy cloud guard & Feishu bridge**:
   - Adjust paths and node parameters in [`deploy/systemd/household-monitor.service`](deploy/systemd/household-monitor.service) and [`deploy/systemd/household-feishu.service`](deploy/systemd/household-feishu.service) before deploying to the cloud node.
   - Edge boot-wait and Docker-readiness scripts are in [`deploy/scripts/household-docker-ready.sh`](deploy/scripts/household-docker-ready.sh) and [`deploy/systemd/zz-household-ready.init`](deploy/systemd/zz-household-ready.init).

3. **Run read-only prototype unit tests locally**:
   ```bash
   cd deploy/readonly-butler
   python -m unittest discover -v
   ```

4. **Run cloud monitor unit tests locally**:
   ```bash
   cd deploy/scripts
   python check-monitor.py
   ```

5. **Run sub-project unit tests locally** (each is self-contained; no model weights or network needed):
   ```bash
   cd deploy/door-identity && PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -v
   cd ../reader && python -B -m unittest discover -s tests -v
   cd ../navidrome-smart-shuffle && python -m unittest discover -s tests -v
   ```

## Door-Access Identity (`deploy/door-identity/`)

[`deploy/door-identity/`](deploy/door-identity/) is a self-contained, local-first door-access identity and scene-reporting system (v4.1). It complements the `door-monitor` box in the architecture diagram above: `door-monitor` handles door-access events and clip verification, while `door-identity` handles local identity recognition.

- **Pure-CPU 24×7 recognition**: YOLOv8 person detection + SCRFD face detection + ArcFace face embedding + OSNet same-day clothing ReID — 4 lightweight ONNX models running continuously on a side-router or mini-PC with zero LLM dependency.
- **V4.1 anti-overconfidence tiered decision**: Strictly separates **Confirmed** vs. **Suspected** identities; suspected matches only notify and never enter the same-day clothing cache or auto-enroll.
- **Optional vision fallback**: Triggers a local LAN GPU host on demand for short action summaries, or an optional cloud VLM fallback (off by default, stripped low-res frames only, zero names or gallery embeddings).
- **Review UI & tests**: Includes a built-in web correction UI for one-click enrollment and offline unit tests requiring no model weights or network access.

See [`deploy/door-identity/README.md`](deploy/door-identity/README.md) and [`deploy/door-identity/docs/architecture.md`](deploy/door-identity/docs/architecture.md) *(architecture doc in Chinese)*.

## Private Reader Library (`deploy/reader/`)

[`deploy/reader/`](deploy/reader/) packages the private mobile novel reader (`reader` in the architecture diagram above), built on Legado Web 3.0 (`ddsderek/reader`, pinned to a fixed image digest at deploy time) with zero-password LAN/Tailscale isolation.

- **Isolated Docker Compose (`1 GiB` cap)**: Binds only to LAN/localhost (and optional Tailscale IP) with a `1024m` memory limit (~400 MiB idle RAM, <1% CPU).
- **Non-invasive UI patch (`reader-custom.jar`)**: Injects 5 themes, explicit search buttons, pure-CSS mobile default-collapsed sidebar, and iOS Home Screen PWA auto-update + refresh button into `index.html` without touching backend code.
- **Serial-freshness source curation**: A 4-stage pipeline (`curate_book_sources.py` + `verify_serial_all.py`) filters public feeds at low concurrency (`workers=3`) against live ongoing serials to eliminate stale/abandoned sites while protecting active bookshelf origins.

See [`deploy/reader/README.md`](deploy/reader/README.md) and [`deploy/reader/docs/architecture.md`](deploy/reader/docs/architecture.md) *(architecture doc in Chinese)*.

## Navidrome Smart Shuffle (`deploy/navidrome-smart-shuffle/`)

[`deploy/navidrome-smart-shuffle/`](deploy/navidrome-smart-shuffle/) is a zero-dependency, pure-Python adaptive playlist engine that runs alongside the Navidrome music server (`songloft / navidrome` in the architecture diagram above), giving a private music library a TikTok-style taste feed with smooth track transitions — built for car commutes and daily listening. It does not patch Navidrome, delete tracks, or need an external database, and runs on a Raspberry Pi, NAS, OpenWrt side router, or any Docker host.

- **Listening-behavior scoring**: Incrementally parses `Now Playing` / `Scrobbled` events from Navidrome logs (multi-user isolation, per-client filtering): a scrobble scores +15, skipping within 15 s scores −25, skipping at 15–60 s scores −10, with gentle daily recovery for low-scored tracks. Optional 1–5 star sync back to `navidrome.db` is off by default and preserves manual ratings, play counts, and starred flags.
- **5-dimension taste profile**: Tracks real-time preference across genre, energy (1–3), era, language, and vocal dimensions with per-batch decay, so feedback on one track diffuses to similar tracks.
- **80/20 exploration + smooth energy flow**: Every 5th slot preferentially probes an unplayed track that fits the current taste; hard E1↔E3 energy jumps are damped, and artist/album cooldowns prevent fatigue.
- **Idle-aware re-ranking**: With `--idle-minutes 15`, the playlist is re-ranked and `navidrome scan` triggered only after the session has been idle for 15 minutes (e.g. parked and out of the car); it stays silent while you are still listening.

See [`deploy/navidrome-smart-shuffle/README.md`](deploy/navidrome-smart-shuffle/README.md).

## Grok Integration

[`deploy/scripts/grok_brief.py`](deploy/scripts/grok_brief.py) uses the xAI Grok API to turn a read-only household state snapshot into a concise morning or evening brief, using only the Python standard library.

- **Input**: A snapshot matching [`deploy/readonly-butler/sample.json`](deploy/readonly-butler/sample.json) (`services`, `backup`, `door`, `inbox`, with `observed_at`).
- **Privacy**: Sends only aggregated facts — health check pass/fail counts, backup timestamp, door event stage, and pending item count; no names, addresses, credentials, or raw messages. API keys are read exclusively from environment variables.
- **Environment variables**: `GROK_API_KEY` (required, from <https://console.x.ai/>); `GROK_MODEL` (optional, defaults to `grok-4`).

```bash
# Preview the prompt sent to Grok without calling the API
python deploy/scripts/grok_brief.py deploy/readonly-butler/sample.json --dry-run

# Generate a morning brief
GROK_API_KEY="xai-..." python deploy/scripts/grok_brief.py deploy/readonly-butler/snapshot.json --type morning

# Generate an evening brief
GROK_API_KEY="xai-..." python deploy/scripts/grok_brief.py deploy/readonly-butler/snapshot.json --type evening
```

If `GROK_API_KEY` is unset, the script prints setup instructions and exits cleanly without crashing.

## Privacy & Security Principles

- **No credentials in Git**: Feishu `App Secret`, Mijia `auth.json`, NVR RTSP passwords, and OpenSSL recovery private keys live only in runtime environments or a dedicated protected directory (e.g. `~/.home-butler-recovery-keys`).
- **Encrypted off-site backups**: Edge SQLite databases (snapshotted safely via the online backup API) and key scripts are encrypted with OpenSSL CMS (`AES-256-GCM`) before upload; the cloud node stores only ciphertext and never holds the private key.
- **Read-only first**: Status queries against door access, routers, and Home Assistant use read-only snapshots or isolated checks, while high-risk control actions require explicit confirmation.

## License

[MIT](LICENSE)
