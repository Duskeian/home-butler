# Navidrome Smart Shuffle

[English](README.md) | [简体中文](README.zh-CN.md)

A **zero-dependency, pure Python standard library** adaptive playlist recommender and optional 5-star rating syncer for [Navidrome](https://www.navidrome.org/). Built to bring a **TikTok-style taste feed** and **smooth energy transitions** to your self-hosted music library—ideal for daily commutes and car audio.

No Navidrome source patches, no external databases, no track deletions. Runs cleanly on Raspberry Pi, NAS, OpenWrt routers, or Linux hosts.

---

## Key Features

1. **Implicit Feedback Scoring & Hysteresis 1–5 Star Sync**:
   - Incrementally parses Navidrome `Now Playing` and `Scrobbled` log events with multi-user isolation, player name normalization, and `[Unknown Artist]` `"Artist - Title"` fallback resolution.
   - **Independent Scrobble Attribution**: Supports offline cached batch scrobbles (`accept_offline_scrobbles`) and >15m paused resumes, deduplicates network retries by `timestamp`, ignores `<1.5s` preload flashes, and rolls back false skips on out-of-order async scrobbles.
   - **Balanced Long-Term Dynamics**: Diminishing upside gain (capped at `300`), repeat-play diminishing returns, and elapsed-day bidirectional mean reversion (`+1/day` recovery for low weights, `0.992^days` gentle reversion for high weights).
   - **Database rating sync is disabled by default** (`"sync_ratings": false`). When enabled, wide hysteresis deadbands prevent star flicker, `synced_ratings` tracking makes `preserve_manual_ratings: true` honor manual edits without freezing dynamic updates, and `rate_unplayed: false` keeps unplayed tracks unrated while preserving `play_count`, `play_date`, and `starred`.
2. **Exposure-Normalized 5D Taste Profile (Bayesian EMA `tag_scores`)**:
   - Tracks dynamic preference across `genre`, `energy` (`1–3`), `era`, `lang`, and `vocal` using exposure-normalized excess reward over a global baseline—preventing majority-tag monopoly and cron-frequency coupling.
   - Completing or skipping a track propagates taste updates to **similar tracks across your accessible library**.
3. **Two-Tier Never-Exhausted Explore + Smooth Flow**:
   - **Two-Tier Exploration**: Every 5th slot prioritizes unheard tracks (`explore`, `play_count == 0`), seamlessly falling back to long-unheard tracks (`revisit`) once new tracks are heard, with rookie protection for 1–2 play tracks.
   - **Anti-Fatigue Cooldown & $O(N \log K)$ Scaling**: Splits multi-artist collaborations (`、`, `/`, `&`, `feat.`), enforces hard-first cooldowns, adapts dominant-artist (>30%) spacing across Top-20 vs tail, and scales cleanly with adaptive `candidate_top_k: 0`.
   - **Energy & Genre Flow**: Reduces jarring `E1 ↔ E3` energy jumps and encourages gentle shifts after 3 consecutive same-energy or same-genre tracks.
4. **Near-Real-Time Idle Reordering (`--idle-minutes 15`)**:
   - Run every 15 minutes via cron: if new playback occurred and your session has been idle for at least 15 minutes (e.g., you parked the car), the playlist reshuffles and triggers `navidrome scan`.

---

## Architecture

```mermaid
flowchart LR
    A[Car / Mobile Client] --> B[Navidrome Logs: Now Playing / Scrobbled]
    B --> C[Behavior Parser: Scrobble vs Skip Interval]
    C --> D[Update Track Weights + 5D Taste Scores]
    D --> E["Optional: Sync 1-5 Star Ratings (off by default)"]
    D --> F[80/20 Safe-Explore + Smooth Flow Sequencing]
    F --> G[Atomic Write Playlist ★ Smart Favorites.m3u]
    G --> H[Trigger navidrome scan]
```

---

## Quick Start

### 1. Configure

```bash
git clone https://github.com/Duskeian/home-butler.git
cd home-butler/deploy/navidrome-smart-shuffle
cp config.example.json config.json
```

Edit `config.json` (if your Navidrome instance has only 1 user, `username` and `user_id` can be left empty for auto-detection):

```json
{
  "db_path": "/path/to/navidrome/data/navidrome.db",
  "playlist_path": "/path/to/music/★ Smart Favorites.m3u",
  "username": "your_navidrome_username",
  "player_filter": "",
  "sync_ratings": false
}
```

### 2. Build Track Profiles (`track_profiles.json`)

**Zero-dependency rule-based profiler:**

```bash
python3 tagger.py --config config.json
```

**Optional: OpenAI-compatible LLM batch profiler (Ollama / llama-swap / OpenAI):**

> Privacy note: `--llm` sends only track `id`, `artist`, `title`, `db_genre`, and `year` to `OPENAI_API_BASE` (default `https://api.openai.com/v1`). File paths, usernames, and playback history are never sent. Prefer passing `OPENAI_API_KEY` via environment variable.

```bash
OPENAI_API_BASE="http://127.0.0.1:11434/v1" \
OPENAI_API_KEY="sk-xxx" \
OPENAI_MODEL="qwen2.5:14b" \
python3 tagger.py --config config.json --llm --overwrite
```

### 3. Dry-Run & Schedule (Host Cron Recommended)

Preview without modifying your database, state, or playlist:

```bash
python3 navidrome_smart_shuffle.py --config config.json --force --dry-run
```

Run and install cron (avoids mounting `docker.sock` into a sidecar container):

```bash
chmod +x run.sh
./run.sh --force
```

```cron
*/15 * * * * /usr/bin/flock -n /tmp/nss.lock /bin/sh /path/to/navidrome-smart-shuffle/run.sh --idle-minutes 15 --quiet >> /path/to/navidrome-smart-shuffle/cron.log 2>&1
40 3 * * * /usr/bin/flock -n /tmp/nss.lock /bin/sh /path/to/navidrome-smart-shuffle/run.sh >> /path/to/navidrome-smart-shuffle/cron.log 2>&1
```

See [config.example.json](config.example.json) for all options (`NSS_*` environment variables supported, including `candidate_top_k: 0` auto-sizing, `min_skip_seconds`, `accept_offline_scrobbles`, and `rate_unplayed`) and [docker-compose.example.yml](docker-compose.example.yml) for an optional sidecar reference.

## Notes

- **Client caching**: Mobile/car clients typically cache the active queue locally; pull-to-refresh or reopen the playlist after a server-side update.
- **Backup**: Always back up `navidrome.db` before enabling `"sync_ratings": true`.

## License

[MIT](LICENSE)
