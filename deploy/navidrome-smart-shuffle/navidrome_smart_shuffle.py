#!/usr/bin/env python3
"""
Navidrome Smart Shuffle
-----------------------
Zero-dependency, TikTok-style adaptive playlist recommender & optional 5-star
rating syncer for Navidrome.
"""

import argparse
import hashlib
import heapq
import json
import os
import random
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

TAG_DIMS = ("genre", "energy", "era", "lang", "vocal")
COLD_START_COEFF = {"genre": 1.5, "energy": 0.9, "era": 0.6, "lang": 0.6, "vocal": 0.5}
SCROBBLE_DELTA = {"genre": 2.5, "energy": 1.5, "era": 1.0, "lang": 1.0, "vocal": 0.8}
SKIP_FAST_DELTA = {"genre": -2.5, "energy": -1.5, "era": -0.8, "lang": -0.8, "vocal": -0.6}
TASTE_BONUS_WEIGHTS = {"genre": 0.45, "energy": 0.25, "era": 0.12, "lang": 0.10, "vocal": 0.08}

DEFAULT_CONFIG: Dict[str, Any] = {
    "db_path": "/data/navidrome.db",
    "log_path": "./latest_events.log",
    "state_path": "./state.json",
    "profiles_path": "./track_profiles.json",
    "playlist_path": "/music/★ Smart Favorites.m3u",
    "username": "",
    "user_id": "",
    "library_ids": [],
    "player_filter": "",
    "sync_ratings": False,
    "preserve_manual_ratings": True,
    "local_tz_offset_hours": 8,
    "explore_interval": 5,
    "artist_cooldown": 6,
    "album_cooldown": 2,
    "candidate_top_k": 25,
    "fast_skip_seconds": 15.0,
    "medium_skip_seconds": 60.0,
    "max_scrobble_gap_seconds": 900.0,
}


def parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default


def resolve_rel_path(base_dir: str, p: str) -> str:
    if not p:
        return p
    if os.path.isabs(p):
        return p
    return os.path.normpath(os.path.join(base_dir, p))


def load_config(config_path: Optional[str]) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    base_dir = os.getcwd()
    if config_path:
        abs_cfg = os.path.abspath(config_path)
        if os.path.exists(abs_cfg):
            base_dir = os.path.dirname(abs_cfg)
            with open(abs_cfg, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)

    env_map = {
        "NSS_DB_PATH": ("db_path", str),
        "NSS_LOG_PATH": ("log_path", str),
        "NSS_STATE_PATH": ("state_path", str),
        "NSS_PROFILES_PATH": ("profiles_path", str),
        "NSS_PLAYLIST_PATH": ("playlist_path", str),
        "NSS_USERNAME": ("username", str),
        "NSS_USER_ID": ("user_id", str),
        "NSS_PLAYER_FILTER": ("player_filter", str),
        "NSS_SYNC_RATINGS": ("sync_ratings", lambda v: parse_bool(v, False)),
        "NSS_PRESERVE_MANUAL_RATINGS": ("preserve_manual_ratings", lambda v: parse_bool(v, True)),
        "NSS_TZ_OFFSET_HOURS": ("local_tz_offset_hours", float),
        "NSS_EXPLORE_INTERVAL": ("explore_interval", int),
        "NSS_ARTIST_COOLDOWN": ("artist_cooldown", int),
        "NSS_ALBUM_COOLDOWN": ("album_cooldown", int),
        "NSS_CANDIDATE_TOP_K": ("candidate_top_k", int),
        "NSS_FAST_SKIP_SECONDS": ("fast_skip_seconds", float),
        "NSS_MEDIUM_SKIP_SECONDS": ("medium_skip_seconds", float),
        "NSS_MAX_SCROBBLE_GAP_SECONDS": ("max_scrobble_gap_seconds", float),
    }
    for env_key, (cfg_key, caster) in env_map.items():
        val = os.environ.get(env_key)
        if val is not None and val != "":
            cfg[cfg_key] = caster(val)

    cfg["sync_ratings"] = parse_bool(cfg.get("sync_ratings"), False)
    cfg["preserve_manual_ratings"] = parse_bool(cfg.get("preserve_manual_ratings"), True)

    for path_key in ("db_path", "log_path", "state_path", "profiles_path", "playlist_path"):
        cfg[path_key] = resolve_rel_path(base_dir, str(cfg[path_key]))

    return cfg


def open_navidrome_db(db_path: str, readonly: bool = False) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Navidrome database not found: {db_path}")
    abs_path = os.path.abspath(db_path).replace("\\", "/")
    mode = "ro" if readonly else "rw"
    uri = f"file:{abs_path}?mode={mode}"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def check_db_schema(cur: sqlite3.Cursor, require_rating_write: bool) -> Dict[str, Any]:
    tables = {
        r[0]
        for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    for req in ("user", "media_file", "annotation"):
        if req not in tables:
            raise RuntimeError(f"Incompatible Navidrome DB: missing table '{req}'.")

    mf_cols = {r[1] for r in cur.execute("PRAGMA table_info(media_file)").fetchall()}
    ann_cols = {r[1] for r in cur.execute("PRAGMA table_info(annotation)").fetchall()}

    if require_rating_write:
        for col in ("user_id", "item_id", "item_type", "rating", "rated_at"):
            if col not in ann_cols:
                raise RuntimeError(
                    f"Incompatible annotation schema: missing column '{col}'. "
                    "Disable sync_ratings or upgrade Navidrome."
                )

    return {
        "has_library_id": "library_id" in mf_cols,
        "has_user_library": "user_library" in tables,
    }


def resolve_user(cur: sqlite3.Cursor, cfg: Dict[str, Any]) -> Tuple[str, str, int]:
    explicit_id = (cfg.get("user_id") or "").strip()
    username = (cfg.get("username") or "").strip()

    if explicit_id and username:
        row = cur.execute(
            "SELECT id, user_name, COALESCE(is_admin, 0) FROM user WHERE id = ? AND user_name = ?",
            (explicit_id, username),
        ).fetchone()
        if not row:
            raise RuntimeError("Configured 'user_id' and 'username' do not match any single user.")
        return str(row[0]), str(row[1]), int(row[2])

    if explicit_id:
        row = cur.execute(
            "SELECT id, user_name, COALESCE(is_admin, 0) FROM user WHERE id = ?",
            (explicit_id,),
        ).fetchone()
        if not row:
            raise RuntimeError("Configured 'user_id' not found in Navidrome user table.")
        return str(row[0]), str(row[1]), int(row[2])

    if username:
        row = cur.execute(
            "SELECT id, user_name, COALESCE(is_admin, 0) FROM user WHERE user_name = ?",
            (username,),
        ).fetchone()
        if not row:
            raise RuntimeError(f"User '{username}' not found in Navidrome user table.")
        return str(row[0]), str(row[1]), int(row[2])

    rows = cur.execute("SELECT id, user_name, COALESCE(is_admin, 0) FROM user").fetchall()
    if len(rows) == 1:
        return str(rows[0][0]), str(rows[0][1]), int(rows[0][2])
    if not rows:
        raise RuntimeError("No users found in Navidrome database.")
    raise RuntimeError(f"Multiple users ({len(rows)}) found; please set 'username' or 'user_id' in config.")


def fetch_accessible_tracks(
    cur: sqlite3.Cursor,
    schema_info: Dict[str, Any],
    user_id: str,
    is_admin: int,
    library_ids: Optional[List[int]] = None,
) -> Dict[str, Dict[str, Any]]:
    where_clauses = ["m.missing = 0"]
    params: List[Any] = [user_id]

    explicit_libs = [int(x) for x in (library_ids or [])]
    if schema_info["has_library_id"]:
        if explicit_libs:
            placeholders = ",".join("?" for _ in explicit_libs)
            where_clauses.append(f"m.library_id IN ({placeholders})")
            params.extend(explicit_libs)
        elif schema_info["has_user_library"] and not is_admin:
            where_clauses.append(
                "m.library_id IN (SELECT library_id FROM user_library WHERE user_id = ?)"
            )
            params.append(user_id)

    sql = f"""
        SELECT m.id, m.path, m.artist, m.title, m.album,
               COALESCE(m.genre, '') AS db_genre,
               COALESCE(m.year, 0) AS db_year,
               COALESCE(a.play_count, 0) AS play_count,
               a.play_date,
               COALESCE(a.rating, 0) AS rating
        FROM media_file m
        LEFT JOIN annotation a
          ON a.item_id = m.id AND a.item_type = 'media_file' AND a.user_id = ?
        WHERE {' AND '.join(where_clauses)}
        ORDER BY m.path
    """
    rows = cur.execute(sql, tuple(params)).fetchall()
    return {r["id"]: dict(r) for r in rows}


def weight_to_stars(w: float) -> int:
    if w >= 130.0:
        return 5
    if w >= 110.0:
        return 4
    if w >= 85.0:
        return 3
    if w >= 60.0:
        return 2
    return 1


def atomic_write_text(path: str, content: str, mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def parse_logfmt_line(line: str) -> Dict[str, str]:
    fields: Dict[str, str] = {}
    i = 0
    n = len(line)
    while i < n:
        while i < n and line[i].isspace():
            i += 1
        if i >= n:
            break
        eq = line.find("=", i)
        if eq == -1:
            break
        key = line[i:eq].strip()
        i = eq + 1
        if i < n and line[i] == '"':
            i += 1
            buf = []
            while i < n:
                ch = line[i]
                if ch == "\\" and i + 1 < n:
                    nxt = line[i + 1]
                    if nxt == '"':
                        buf.append('"')
                    elif nxt == "\\":
                        buf.append("\\")
                    elif nxt == "n":
                        buf.append("\n")
                    else:
                        buf.append(nxt)
                    i += 2
                elif ch == '"':
                    i += 1
                    break
                else:
                    buf.append(ch)
                    i += 1
            val = "".join(buf)
        else:
            start = i
            while i < n and not line[i].isspace():
                i += 1
            val = line[start:i]
        if key:
            fields[key] = val
    return fields


def event_fingerprint(ts_str: str, msg: str, artist: str, title: str, player: str, user: str) -> str:
    raw = f"{ts_str}|{msg}|{artist}|{title}|{player}|{user}"
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def parse_events(log_path: str) -> Tuple[List[Dict[str, Any]], int]:
    events: List[Dict[str, Any]] = []
    parse_errors = 0
    if not os.path.exists(log_path):
        return events, parse_errors

    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            fields = parse_logfmt_line(line)
            msg = fields.get("msg", "")
            if msg not in ("Now Playing", "Scrobbled"):
                continue
            ts_str = fields.get("time", "")
            title = fields.get("title", "")
            if not ts_str or not title:
                parse_errors += 1
                continue
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
            except Exception:
                parse_errors += 1
                continue

            artist = fields.get("artist", "")
            player = fields.get("player", "")
            user = fields.get("user", "")
            events.append(
                {
                    "ts": ts,
                    "ts_str": ts_str,
                    "msg": msg,
                    "artist": artist,
                    "title": title,
                    "player": player,
                    "user": user,
                    "fp": event_fingerprint(ts_str, msg, artist, title, player, user),
                }
            )
    events.sort(key=lambda x: (x["ts"], x["fp"]))
    return events, parse_errors


def parse_play_date(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        s_clean = s.replace("Z", "+00:00").replace(" ", "T", 1)
        dt = datetime.fromisoformat(s_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def infer_fallback_profile(
    artist: str,
    title: str,
    path: str = "",
    db_genre: str = "",
    db_year: int = 0,
) -> Dict[str, Any]:
    text = f"{artist} {title} {path} {db_genre}".lower()
    has_jp = bool(re.search(r"[\u3040-\u30ff]", text))
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", text))
    is_ascii = not has_cjk and not has_jp and bool(re.search(r"[a-z]", text))

    if re.search(r"\b(dj|remix|edm|dance|electro|disco|club)\b", text) or any(k in text for k in ("电音", "舞曲")):
        genre, energy = "dj_dance", 3
    elif has_jp or re.search(r"\b(anime|ost|op|ed)\b", text):
        genre, energy = "anime_jp", 3
    elif re.search(r"\b(rock|metal|punk)\b", text) or any(k in text for k in ("摇滚", "乐队")):
        genre, energy = "rock", 3
    elif re.search(r"\b(instrumental|piano|violin|soundtrack|score|bgm)\b", text) or any(
        k in text for k in ("纯音乐", "钢琴", "古筝")
    ):
        genre, energy = "epic_inst", 2
    elif re.search(r"\b(folk|acoustic|ballad)\b", text) or "民谣" in text:
        genre, energy = "folk_ballad", 1
    elif any(k in text for k in ("国风", "古风", "江湖", "侠", "长安", "戏腔")):
        genre, energy = "guofeng", 2
    elif is_ascii:
        genre, energy = "western_pop", 2
    elif db_year and db_year < 2000:
        genre, energy = "classic_90s", 2
    else:
        genre, energy = "pop_00s", 2

    if has_jp:
        lang = "japanese"
    elif genre == "epic_inst":
        lang = "instrumental"
    elif is_ascii:
        lang = "english"
    elif any(k in text for k in ("粤", "cantonese")):
        lang = "cantonese"
    else:
        lang = "mandarin"

    vocal = "instrumental" if lang == "instrumental" else "male"
    if genre == "epic_inst":
        era = "timeless"
    elif db_year and db_year < 2000:
        era = "classic"
    elif db_year and db_year < 2012:
        era = "2000s"
    else:
        era = "modern"

    return {
        "artist": artist,
        "title": title,
        "genre": genre,
        "energy": energy,
        "era": era,
        "lang": lang,
        "vocal": vocal,
    }


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def weighted_pick(candidates: List[Tuple[float, str]]) -> str:
    total = sum(max(0.001, s) for s, _ in candidates)
    r = random.uniform(0.0, total)
    upto = 0.0
    for s, tid in candidates:
        upto += max(0.001, s)
        if upto >= r:
            return tid
    return candidates[-1][1]


def run_engine(
    cfg: Dict[str, Any],
    force: bool = False,
    idle_minutes: int = 0,
    dry_run: bool = False,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    db_path = cfg["db_path"]
    log_path = cfg["log_path"]
    state_path = cfg["state_path"]
    profiles_path = cfg["profiles_path"]
    playlist_path = cfg["playlist_path"]
    player_filter = (cfg.get("player_filter") or "").strip()
    sync_ratings = parse_bool(cfg.get("sync_ratings"), False)
    preserve_manual = parse_bool(cfg.get("preserve_manual_ratings"), True)
    tz_offset = float(cfg.get("local_tz_offset_hours", 8))
    explore_interval = max(2, int(cfg.get("explore_interval", 5)))
    artist_cooldown = max(0, int(cfg.get("artist_cooldown", 6)))
    album_cooldown = max(0, int(cfg.get("album_cooldown", 2)))
    candidate_top_k = max(1, int(cfg.get("candidate_top_k", 25)))
    fast_skip_sec = float(cfg.get("fast_skip_seconds", 15.0))
    medium_skip_sec = float(cfg.get("medium_skip_seconds", 60.0))
    max_scrobble_gap = float(cfg.get("max_scrobble_gap_seconds", 900.0))

    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    conn = open_navidrome_db(db_path, readonly=(dry_run or not sync_ratings))
    try:
        cur = conn.cursor()
        schema_info = check_db_schema(cur, require_rating_write=(sync_ratings and not dry_run))
        user_id, username, is_admin = resolve_user(cur, cfg)
        tracks = fetch_accessible_tracks(cur, schema_info, user_id, is_admin, cfg.get("library_ids"))

        if not tracks:
            return {"status": "skipped", "reason": "No accessible tracks found; skipping update."}

        if os.path.exists(profiles_path):
            with open(profiles_path, "r", encoding="utf-8") as f:
                profiles = json.load(f)
        else:
            profiles = {}

        profiles_dirty = False
        for tid, t in tracks.items():
            if tid not in profiles:
                profiles[tid] = infer_fallback_profile(
                    t["artist"], t["title"], t["path"], t["db_genre"], int(t["db_year"] or 0)
                )
                profiles_dirty = True
        if profiles_dirty and not dry_run:
            atomic_write_text(profiles_path, json.dumps(profiles, ensure_ascii=False, indent=2) + "\n", mode=0o600)

        by_exact: Dict[Tuple[str, str], List[str]] = defaultdict(list)
        by_title: Dict[str, List[str]] = defaultdict(list)
        for tid, t in tracks.items():
            by_exact[(t["artist"], t["title"])].append(tid)
            by_title[t["title"]].append(tid)

        ambiguous_skips = 0

        def resolve_track(artist: str, title: str) -> Optional[str]:
            nonlocal ambiguous_skips
            exact_cands = by_exact.get((artist, title), [])
            if len(exact_cands) == 1:
                return exact_cands[0]
            if len(exact_cands) > 1:
                ambiguous_skips += 1
                return None

            cands = by_title.get(title, [])
            if len(cands) == 1:
                return cands[0]
            if cands and artist and artist != "[Unknown Artist]":
                matched = [
                    cid for cid in cands if artist in tracks[cid]["path"] or artist in tracks[cid]["artist"]
                ]
                if len(matched) == 1:
                    return matched[0]
            if len(cands) > 1:
                ambiguous_skips += 1
            return None

        state_exists = os.path.exists(state_path)
        if state_exists:
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
        else:
            state = {"last_processed_ts": None, "last_ts_fingerprints": [], "weights": {}}

        all_events_raw, parse_errors = parse_events(log_path)

        # Filter to target user (skip events explicitly belonging to another user)
        user_events = [
            e for e in all_events_raw
            if not e["user"] or e["user"] == username
        ]

        def player_matches(player: str) -> bool:
            return True if not player_filter else (player_filter in player)

        # Events relevant to target user + configured player filter (or Scrobble without player)
        relevant_events = [
            e for e in user_events
            if (e["msg"] == "Now Playing" and player_matches(e["player"]))
            or (e["msg"] == "Scrobbled" and (not e["player"] or player_matches(e["player"])))
        ]

        last_ts_str = state.get("last_processed_ts")
        last_ts = datetime.fromisoformat(last_ts_str.replace("Z", "+00:00")) if last_ts_str else None
        if last_ts is not None and last_ts.tzinfo is None:
            last_ts = last_ts.replace(tzinfo=timezone.utc)
        last_fps = set(state.get("last_ts_fingerprints", []))

        if state_exists and last_ts is not None:
            new_events = [
                e for e in relevant_events
                if (e["ts"] > last_ts) or (e["ts"] == last_ts and e["fp"] not in last_fps)
            ]
        else:
            new_events = relevant_events

        if state_exists and len(new_events) == 0 and not force and os.path.exists(playlist_path):
            return {"status": "skipped", "reason": "No new playback events; skipping update."}

        if idle_minutes > 0 and len(new_events) > 0 and not force and relevant_events:
            idle_sec = (now_utc - relevant_events[-1]["ts"]).total_seconds()
            if idle_sec < idle_minutes * 60:
                return {
                    "status": "deferred",
                    "reason": f"Playback session still active (idle {idle_sec / 60.0:.1f}m < {idle_minutes}m); deferring update.",
                }

        weights = {tid: float(state.get("weights", {}).get(tid, 100.0)) for tid in tracks}

        # Pre-scan new_events to pair Now Playing -> Scrobble / Skip (supporting cross-batch pending sessions)
        pending_sessions: Dict[str, Dict[str, Any]] = {}
        if isinstance(state.get("pending_sessions"), dict):
            for pk, pv in state["pending_sessions"].items():
                pts = parse_play_date(pv.get("ts_str"))
                if pts is not None:
                    pending_sessions[pk] = {
                        "ts": pts,
                        "ts_str": pv["ts_str"],
                        "artist": pv.get("artist", ""),
                        "title": pv.get("title", ""),
                        "player": pv.get("player", ""),
                        "tid": pv.get("tid"),
                    }

        feedback_actions: List[Tuple[str, str, float]] = []  # (tid, action_type, gap)
        log_completes: Dict[str, int] = defaultdict(int)

        def close_session_by_next_np(sess_key: str, next_ts: datetime) -> None:
            sess = pending_sessions.pop(sess_key, None)
            if not sess or not sess.get("tid"):
                return
            gap = (next_ts - sess["ts"]).total_seconds()
            if 0.0 <= gap <= fast_skip_sec:
                feedback_actions.append((sess["tid"], "skip_fast", gap))
            elif fast_skip_sec < gap <= medium_skip_sec:
                feedback_actions.append((sess["tid"], "skip_med", gap))

        for ev in new_events:
            msg = ev["msg"]
            player_key = ev["player"] or "__default__"
            if msg == "Now Playing":
                if player_key in pending_sessions:
                    close_session_by_next_np(player_key, ev["ts"])
                tid = resolve_track(ev["artist"], ev["title"])
                if tid:
                    pending_sessions[player_key] = {
                        "ts": ev["ts"],
                        "ts_str": ev["ts_str"],
                        "artist": ev["artist"],
                        "title": ev["title"],
                        "player": ev["player"],
                        "tid": tid,
                    }
            elif msg == "Scrobbled":
                matched_key = None
                if ev["player"] and player_key in pending_sessions:
                    s = pending_sessions[player_key]
                    if s["artist"] == ev["artist"] and s["title"] == ev["title"]:
                        matched_key = player_key
                elif not ev["player"]:
                    # Unambiguous match across active sessions if player omitted in Scrobble log
                    cands = [
                        k for k, s in pending_sessions.items()
                        if s["artist"] == ev["artist"] and s["title"] == ev["title"]
                    ]
                    if len(cands) == 1:
                        matched_key = cands[0]

                if matched_key:
                    sess = pending_sessions[matched_key]
                    gap = (ev["ts"] - sess["ts"]).total_seconds()
                    if 0.0 <= gap <= max_scrobble_gap and sess.get("tid"):
                        feedback_actions.append((sess["tid"], "scrobble", gap))
                        log_completes[sess["tid"]] += 1
                        pending_sessions.pop(matched_key, None)

        # Clean stale pending sessions older than max_scrobble_gap
        stale_keys = [
            k for k, s in pending_sessions.items()
            if (now_utc - s["ts"]).total_seconds() > max_scrobble_gap
        ]
        for k in stale_keys:
            pending_sessions.pop(k, None)

        # Bootstrap historical plays BEFORE cold-starting tag_scores (fixes M5)
        if not state_exists:
            for tid, t in tracks.items():
                extra_plays = max(0, int(t["play_count"]) - log_completes.get(tid, 0))
                if extra_plays > 0:
                    weights[tid] += 15.0 * extra_plays

        if "tag_scores" in state and isinstance(state["tag_scores"], dict):
            tag_scores = {k: float(v) for k, v in state["tag_scores"].items()}
        else:
            tag_scores_init: Dict[str, float] = defaultdict(float)
            for tid, w in weights.items():
                if abs(w - 100.0) < 1e-6:
                    continue
                prof = profiles[tid]
                delta = (w - 100.0) / 15.0
                for dim in TAG_DIMS:
                    key = f"{dim}:{prof[dim]}"
                    tag_scores_init[key] += delta * COLD_START_COEFF[dim]
            tag_scores = {k: round(clamp(v, -25.0, 35.0), 3) for k, v in tag_scores_init.items()}

        # Apply taste decay only if there are actual target feedback actions
        if feedback_actions:
            tag_scores = {k: v * 0.95 for k, v in tag_scores.items()}

        skipped_in_batch = set()
        for tid, action_type, _gap in feedback_actions:
            prof = profiles[tid]
            if action_type == "scrobble":
                weights[tid] += 15.0
                for dim in TAG_DIMS:
                    key = f"{dim}:{prof[dim]}"
                    tag_scores[key] = tag_scores.get(key, 0.0) + SCROBBLE_DELTA[dim]
            elif action_type == "skip_fast":
                weights[tid] -= 25.0
                skipped_in_batch.add(tid)
                for dim in TAG_DIMS:
                    key = f"{dim}:{prof[dim]}"
                    tag_scores[key] = tag_scores.get(key, 0.0) + SKIP_FAST_DELTA[dim]
            elif action_type == "skip_med":
                weights[tid] -= 10.0
                skipped_in_batch.add(tid)
                for dim in TAG_DIMS:
                    key = f"{dim}:{prof[dim]}"
                    tag_scores[key] = tag_scores.get(key, 0.0) + SKIP_FAST_DELTA[dim] * 0.5

        local_today = (now_utc + timedelta(hours=tz_offset)).strftime("%Y-%m-%d")
        last_recovery_date = state.get("last_recovery_date")

        if not state_exists:
            last_recovery_date = local_today
        elif feedback_actions and last_recovery_date != local_today:
            for tid in tracks:
                if weights[tid] < 100.0 and tid not in skipped_in_batch:
                    weights[tid] = min(100.0, weights[tid] + 1.0)
            last_recovery_date = local_today

        for tid in tracks:
            weights[tid] = clamp(round(weights[tid], 2), 15.0, 300.0)

        tag_scores = {k: round(clamp(v, -30.0, 40.0), 3) for k, v in tag_scores.items()}

        now_str = now_utc.strftime("%Y-%m-%d %H:%M:%S.%f+00:00")
        star_counts: Dict[int, int] = defaultdict(int)
        rating_updates = 0

        for tid, t in tracks.items():
            stars = weight_to_stars(weights[tid])
            star_counts[stars] += 1
            cur_rating = int(t["rating"])
            if sync_ratings and cur_rating != stars:
                if preserve_manual and cur_rating > 0:
                    continue
                rating_updates += 1
                if not dry_run:
                    cur.execute(
                        """
                        INSERT INTO annotation (user_id, item_id, item_type, rating, rated_at)
                        VALUES (?, ?, 'media_file', ?, ?)
                        ON CONFLICT(user_id, item_id, item_type) DO UPDATE SET
                            rating = excluded.rating,
                            rated_at = excluded.rated_at
                        """,
                        (user_id, tid, stars, now_str),
                    )

        if sync_ratings and not dry_run:
            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    taste_bonus_map: Dict[str, float] = {}
    base_eff_map: Dict[str, float] = {}
    for tid, t in tracks.items():
        prof = profiles[tid]
        tb = sum(tag_scores.get(f"{dim}:{prof[dim]}", 0.0) * TASTE_BONUS_WEIGHTS[dim] for dim in TAG_DIMS)
        tb = clamp(tb, -25.0, 35.0)
        taste_bonus_map[tid] = tb

        recency_mult = 1.0
        pd = parse_play_date(t["play_date"])
        if pd is not None:
            age_h = (now_utc - pd).total_seconds() / 3600.0
            if age_h < 24.0:
                recency_mult = 0.35
            elif age_h < 48.0:
                recency_mult = 0.65

        base_eff_map[tid] = max(10.0, (weights[tid] + tb) * recency_mult)

    remaining = set(tracks.keys())
    explore_pool = {
        tid for tid in remaining
        if int(tracks[tid]["play_count"]) == 0 and weights[tid] >= 85.0
    }
    low_pool = {
        tid for tid in remaining
        if weights[tid] < 85.0 and tid not in explore_pool
    }
    safe_pool = remaining - explore_pool - low_pool

    ordered: List[Tuple[str, str]] = []
    recent_artists: List[str] = []
    recent_albums: List[str] = []
    prev_prof: Optional[Dict[str, Any]] = None
    energy_streak = 0

    total_tracks = len(remaining)
    for pos in range(1, total_tracks + 1):
        is_explore_slot = (pos > 1 and pos % explore_interval == 0 and len(explore_pool) > 0)
        if is_explore_slot:
            pool = explore_pool
            mode = "explore"
        elif safe_pool:
            pool = safe_pool
            mode = "safe"
        elif explore_pool:
            pool = explore_pool
            mode = "explore"
        else:
            pool = low_pool
            mode = "low"

        cands: List[Tuple[float, str]] = []
        for tid in pool:
            t = tracks[tid]
            prof = profiles[tid]
            score = base_eff_map[tid]
            if mode == "explore":
                score *= max(0.5, 1.0 + taste_bonus_map[tid] / 20.0)

            if artist_cooldown > 0 and t["artist"] in recent_artists:
                score *= 0.05
            if album_cooldown > 0 and t["album"] and t["album"] in recent_albums:
                score *= 0.20

            if prev_prof is not None:
                e_diff = abs(int(prof["energy"]) - int(prev_prof["energy"]))
                if energy_streak < 3:
                    if prof["genre"] == prev_prof["genre"]:
                        score *= 1.45
                    if e_diff == 0:
                        score *= 1.35
                    elif e_diff >= 2:
                        score *= 0.35
                    if prof["era"] == prev_prof["era"]:
                        score *= 1.10
                    if prof["lang"] == prev_prof["lang"]:
                        score *= 1.10
                else:
                    if e_diff == 1:
                        score *= 1.35
                    elif e_diff == 0:
                        score *= 0.75
                    elif e_diff >= 2:
                        score *= 0.45
                    if prof["genre"] == prev_prof["genre"]:
                        score *= 1.15

            cands.append((score, tid))

        top_cands = heapq.nlargest(candidate_top_k, cands, key=lambda x: x[0])
        chosen_tid = weighted_pick(top_cands)

        ordered.append((chosen_tid, mode))
        remaining.remove(chosen_tid)
        explore_pool.discard(chosen_tid)
        safe_pool.discard(chosen_tid)
        low_pool.discard(chosen_tid)

        chosen_track = tracks[chosen_tid]
        chosen_prof = profiles[chosen_tid]

        if artist_cooldown > 0:
            recent_artists.append(chosen_track["artist"])
            if len(recent_artists) > artist_cooldown:
                recent_artists.pop(0)
        if album_cooldown > 0 and chosen_track["album"]:
            recent_albums.append(chosen_track["album"])
            if len(recent_albums) > album_cooldown:
                recent_albums.pop(0)

        if prev_prof is not None and int(chosen_prof["energy"]) == int(prev_prof["energy"]):
            energy_streak += 1
        else:
            energy_streak = 1
        prev_prof = chosen_prof

    # Monotonic cursor update
    new_last_ts_dt = last_ts
    new_last_ts_str = last_ts_str
    if relevant_events:
        cand_last = relevant_events[-1]
        if new_last_ts_dt is None or cand_last["ts"] >= new_last_ts_dt:
            new_last_ts_dt = cand_last["ts"]
            new_last_ts_str = cand_last["ts_str"]

    new_fps = (
        sorted({e["fp"] for e in relevant_events if e["ts"] == new_last_ts_dt})
        if new_last_ts_dt is not None
        else []
    )

    if not dry_run:
        m3u_lines = ["#EXTM3U"] + [tracks[tid]["path"] for tid, _ in ordered]
        atomic_write_text(playlist_path, "\n".join(m3u_lines) + "\n", mode=0o644)

        serializable_pending = {
            k: {
                "ts_str": v["ts_str"],
                "artist": v["artist"],
                "title": v["title"],
                "player": v["player"],
                "tid": v["tid"],
            }
            for k, v in pending_sessions.items()
        }
        new_state = {
            "last_processed_ts": new_last_ts_str,
            "last_ts_fingerprints": new_fps,
            "last_recovery_date": last_recovery_date,
            "updated_at": now_str,
            "pending_sessions": serializable_pending,
            "weights": weights,
            "tag_scores": tag_scores,
        }
        atomic_write_text(state_path, json.dumps(new_state, ensure_ascii=False, indent=2) + "\n", mode=0o600)

    return {
        "status": "dry_run" if dry_run else "updated",
        "track_count": len(ordered),
        "new_events": len(new_events),
        "feedback_actions": len(feedback_actions),
        "parse_errors": parse_errors,
        "ambiguous_skips": ambiguous_skips,
        "rating_updates": rating_updates,
        "star_counts": dict(star_counts),
        "tag_scores": tag_scores,
        "ordered_preview": [
            {
                "pos": idx,
                "stars": weight_to_stars(weights[tid]),
                "mode": mode,
                "genre": profiles[tid]["genre"],
                "energy": profiles[tid]["energy"],
                "artist": tracks[tid]["artist"],
                "title": tracks[tid]["title"],
            }
            for idx, (tid, mode) in enumerate(ordered[:20], 1)
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Navidrome Smart Shuffle Recommender")
    parser.add_argument("--config", default=os.environ.get("NSS_CONFIG", "./config.json"), help="Path to config.json")
    parser.add_argument("--force", action="store_true", help="Force update even with no new events")
    parser.add_argument("--idle-minutes", type=int, default=0, help="Defer update if last event was within N minutes")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing DB, state, or playlist")
    parser.add_argument("--quiet", action="store_true", help="Suppress output when skipped/deferred")
    args = parser.parse_args()

    cfg = load_config(args.config)
    res = run_engine(cfg, force=args.force, idle_minutes=args.idle_minutes, dry_run=args.dry_run)

    if res["status"] in ("skipped", "deferred"):
        if not args.quiet:
            print(res["reason"])
        return

    sc = res["star_counts"]
    dist_str = " ".join(f"{s}★:{sc.get(s, 0)}" for s in (5, 4, 3, 2, 1))
    prefix = "[DRY-RUN] " if res["status"] == "dry_run" else ""
    print(
        f"{prefix}Updated playlist ({res['track_count']} tracks), "
        f"new_events={res['new_events']}, actions={res['feedback_actions']}, "
        f"rating_updates={res['rating_updates']}, stars=[{dist_str}]"
    )

    sorted_tags = sorted(res["tag_scores"].items(), key=lambda x: x[1], reverse=True)
    if sorted_tags:
        top_tags = ", ".join(f"{k}({v:+.1f})" for k, v in sorted_tags[:5])
        bot_tags = ", ".join(f"{k}({v:+.1f})" for k, v in sorted_tags[-3:])
        print(f"Taste Top5: {top_tags}")
        print(f"Taste Bot3: {bot_tags}")

    print("Top 20 in playlist:")
    for item in res["ordered_preview"]:
        mode_tag = item["mode"].upper()
        print(
            f"  {item['pos']:2d}. [{item['stars']}★ | {mode_tag:7s} | {item['genre']}/E{item['energy']}] "
            f"{item['artist']} - {item['title']}"
        )


if __name__ == "__main__":
    main()
