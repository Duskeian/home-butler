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
import math
import os
import random
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

TAG_DIMS = ("genre", "energy", "era", "lang", "vocal")
COLD_START_COEFF = {"genre": 1.5, "energy": 0.9, "era": 0.6, "lang": 0.6, "vocal": 0.5}
SCROBBLE_DELTA = {"genre": 2.5, "energy": 1.5, "era": 1.0, "lang": 1.0, "vocal": 0.8}
SKIP_FAST_DELTA = {"genre": -2.5, "energy": -1.5, "era": -0.8, "lang": -0.8, "vocal": -0.6}
TASTE_BONUS_WEIGHTS = {"genre": 0.45, "energy": 0.25, "era": 0.12, "lang": 0.10, "vocal": 0.08}

STAR_UP = {5: 155.0, 4: 122.0, 3: 88.0, 2: 65.0}
STAR_DOWN = {5: 140.0, 4: 108.0, 3: 76.0, 2: 53.0}
MAX_FLOW_MULT = 1.52
ARTIST_SPLIT_RE = re.compile(r"\s*(?:、|/|&|,|\bfeat\.?\b|\bft\.?\b|×)\s*", re.IGNORECASE)
EMA_PRIOR_M = 2.5
EMA_EVENT_DECAY = 0.980
EMA_DAILY_DECAY = 0.94
EMA_SCALE = 45.0
UPPER_DAILY_DECAY = 0.992
TOMBSTONE_MAX_DAYS = 90
STARRED_WEIGHT_FLOOR = 90.0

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
    "rate_unplayed": False,
    "local_tz_offset_hours": 8,
    "explore_interval": 5,
    "artist_cooldown": 6,
    "album_cooldown": 2,
    "candidate_top_k": 0,
    "min_skip_seconds": 1.5,
    "fast_skip_seconds": 15.0,
    "medium_skip_seconds": 60.0,
    "max_scrobble_gap_seconds": 900.0,
    "accept_offline_scrobbles": True,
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
        "NSS_RATE_UNPLAYED": ("rate_unplayed", lambda v: parse_bool(v, False)),
        "NSS_TZ_OFFSET_HOURS": ("local_tz_offset_hours", float),
        "NSS_EXPLORE_INTERVAL": ("explore_interval", int),
        "NSS_ARTIST_COOLDOWN": ("artist_cooldown", int),
        "NSS_ALBUM_COOLDOWN": ("album_cooldown", int),
        "NSS_CANDIDATE_TOP_K": ("candidate_top_k", int),
        "NSS_MIN_SKIP_SECONDS": ("min_skip_seconds", float),
        "NSS_FAST_SKIP_SECONDS": ("fast_skip_seconds", float),
        "NSS_MEDIUM_SKIP_SECONDS": ("medium_skip_seconds", float),
        "NSS_MAX_SCROBBLE_GAP_SECONDS": ("max_scrobble_gap_seconds", float),
        "NSS_ACCEPT_OFFLINE_SCROBBLES": ("accept_offline_scrobbles", lambda v: parse_bool(v, True)),
    }
    for env_key, (cfg_key, caster) in env_map.items():
        val = os.environ.get(env_key)
        if val is not None and val != "":
            cfg[cfg_key] = caster(val)

    cfg["sync_ratings"] = parse_bool(cfg.get("sync_ratings"), False)
    cfg["preserve_manual_ratings"] = parse_bool(cfg.get("preserve_manual_ratings"), True)
    cfg["rate_unplayed"] = parse_bool(cfg.get("rate_unplayed"), False)
    cfg["accept_offline_scrobbles"] = parse_bool(cfg.get("accept_offline_scrobbles"), True)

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
        "has_duration": "duration" in mf_cols,
        "has_starred": "starred" in ann_cols,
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

    duration_expr = "COALESCE(m.duration, 0.0) AS duration" if schema_info.get("has_duration") else "0.0 AS duration"
    starred_expr = "COALESCE(a.starred, 0) AS starred" if schema_info.get("has_starred") else "0 AS starred"

    sql = f"""
        SELECT m.id, m.path, m.artist, m.title, m.album,
               COALESCE(m.genre, '') AS db_genre,
               COALESCE(m.year, 0) AS db_year,
               {duration_expr},
               COALESCE(a.play_count, 0) AS play_count,
               a.play_date,
               COALESCE(a.rating, 0) AS rating,
               {starred_expr}
        FROM media_file m
        LEFT JOIN annotation a
          ON a.item_id = m.id AND a.item_type = 'media_file' AND a.user_id = ?
        WHERE {' AND '.join(where_clauses)}
        ORDER BY m.path
    """
    rows = cur.execute(sql, tuple(params)).fetchall()
    return {r["id"]: dict(r) for r in rows}


def weight_to_stars(w: float, cur_stars: int = 0) -> int:
    if cur_stars <= 0:
        if w >= STAR_UP[5]:
            return 5
        if w >= STAR_UP[4]:
            return 4
        if w >= STAR_UP[3]:
            return 3
        if w >= STAR_UP[2]:
            return 2
        return 1
    s = max(1, min(5, int(cur_stars)))
    while s < 5 and w >= STAR_UP[s + 1]:
        s += 1
    while s > 1 and w < STAR_DOWN[s]:
        s -= 1
    return s


def normalize_player(player: str) -> str:
    p = (player or "").strip()
    if not p:
        return ""
    p = re.sub(r"\s*\[[^\]]*\]\s*$", "", p).strip()
    return p


def split_artists(artist_str: str) -> Set[str]:
    parts = [p.strip() for p in ARTIST_SPLIT_RE.split(artist_str or "") if p.strip()]
    return set(parts) if parts else {(artist_str or "").strip()}


def sanitize_profile_for_engine(prof: Any) -> Dict[str, Any]:
    if not isinstance(prof, dict):
        prof = {}
    out: Dict[str, Any] = {}
    for dim in ("genre", "era", "lang", "vocal"):
        val = prof.get(dim)
        out[dim] = val.strip() if isinstance(val, str) and val.strip() else None
    raw_e = prof.get("energy", 2)
    if isinstance(raw_e, bool):
        out["energy"] = 2
    elif isinstance(raw_e, (int, float)):
        out["energy"] = max(1, min(3, int(raw_e)))
    elif isinstance(raw_e, str) and raw_e.strip().lstrip("+-").isdigit():
        out["energy"] = max(1, min(3, int(raw_e.strip())))
    else:
        out["energy"] = 2
    return out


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


def _normalize_frac_seconds(s: str) -> str:
    return re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s)


def event_fingerprint(
    ts_str: str,
    msg: str,
    artist: str,
    title: str,
    player: str,
    user: str,
    scrobble_ts_str: str = "",
) -> str:
    raw = f"{ts_str}|{msg}|{artist}|{title}|{player}|{user}"
    if scrobble_ts_str:
        raw = f"{raw}|{scrobble_ts_str}"
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def parse_play_date(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        s_clean = _normalize_frac_seconds(s.strip()).replace("Z", "+00:00").replace(" ", "T", 1)
        dt = datetime.fromisoformat(s_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_scrobble_timestamp(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    s_clean = re.sub(r"\s+m=[+-]?\d+(?:\.\d+)?$", "", s.strip())
    m = re.match(
        r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s*([+-]\d{2})(\d{2})(?:\s+\S+)?$",
        s_clean,
    )
    if m:
        date_p, time_p, tz_h, tz_m = m.groups()
        iso = _normalize_frac_seconds(f"{date_p}T{time_p}{tz_h}:{tz_m}")
        try:
            return datetime.fromisoformat(iso).astimezone(timezone.utc)
        except Exception:
            pass
    return parse_play_date(s_clean)


def parse_events(log_path: str) -> Tuple[List[Dict[str, Any]], int]:
    events: List[Dict[str, Any]] = []
    parse_errors = 0
    if not os.path.exists(log_path):
        return events, parse_errors

    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line_idx, line in enumerate(f):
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
                ts = datetime.fromisoformat(_normalize_frac_seconds(ts_str).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                else:
                    ts = ts.astimezone(timezone.utc)
            except Exception:
                parse_errors += 1
                continue

            artist = fields.get("artist", "")
            player = fields.get("player", "")
            user = fields.get("user", "")
            scrobble_ts_str = fields.get("timestamp", "")
            scrobble_ts = parse_scrobble_timestamp(scrobble_ts_str) if scrobble_ts_str else None
            fp_legacy = event_fingerprint(ts_str, msg, artist, title, player, user)
            fp = event_fingerprint(ts_str, msg, artist, title, player, user, scrobble_ts_str)
            events.append(
                {
                    "ts": ts,
                    "ts_str": ts_str,
                    "msg": msg,
                    "artist": artist,
                    "title": title,
                    "player": player,
                    "user": user,
                    "scrobble_ts": scrobble_ts,
                    "scrobble_ts_str": scrobble_ts_str,
                    "line_idx": line_idx,
                    "fp": fp,
                    "fp_legacy": fp_legacy,
                }
            )
    events.sort(key=lambda x: (x["ts"], x["line_idx"]))
    return events, parse_errors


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

    if re.search(r"\b(dj|remix|edm|dance|electro|disco|club|hip-?hop|rap|trap|house|trance|techno|phonk)\b", text) or any(
        k in text for k in ("电音", "舞曲", "说唱")
    ):
        genre, energy = "dj_dance", 3
    elif has_jp or re.search(r"\b(anime|ost|op|ed|acg|vocaloid)\b", text) or any(
        k in text for k in ("初音", "动画", "番剧")
    ):
        genre, energy = "anime_jp", 3
    elif re.search(r"\b(rock|metal|punk|grunge|post-rock)\b", text) or any(
        k in text for k in ("摇滚", "乐队", "金属", "朋克", "乐团")
    ):
        genre, energy = "rock", 3
    elif re.search(r"\b(instrumental|piano|violin|soundtrack|score|bgm|celtic|orchestra|symphony|cello)\b", text) or any(
        k in text for k in ("纯音乐", "钢琴", "古筝", "轻音乐", "器乐", "伴奏")
    ):
        genre, energy = "epic_inst", 2
    elif re.search(r"\b(folk|acoustic|ballad|unplugged|indie|country|lo-?fi)\b", text) or "民谣" in text:
        genre, energy = "folk_ballad", 1
    elif any(k in text for k in ("国风", "古风", "江湖", "侠", "长安", "戏腔", "仙侠", "青花", "江南", "红尘")):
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
    elif any(k in text for k in ("粤", "cantonese", "粤语", "港乐", "cantopop")):
        lang = "cantonese"
    else:
        lang = "mandarin"

    if lang == "instrumental":
        vocal = "instrumental"
    elif len(split_artists(artist)) >= 2 or re.search(
        r"\b(feat\.?|ft\.?|band|duo|trio|orchestra)\b", f"{artist} {title}".lower()
    ) or any(k in f"{artist} {title}" for k in ("合唱", "乐队", "组合", "乐团")):
        vocal = "duet_group"
    else:
        vocal = "male"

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
    rate_unplayed = parse_bool(cfg.get("rate_unplayed"), False)
    tz_offset = float(cfg.get("local_tz_offset_hours", 8))
    explore_interval = max(2, int(cfg.get("explore_interval", 5)))
    artist_cooldown = max(0, int(cfg.get("artist_cooldown", 6)))
    album_cooldown = max(0, int(cfg.get("album_cooldown", 2)))
    candidate_top_k = max(0, int(cfg.get("candidate_top_k", 0)))
    min_skip_sec = max(0.0, float(cfg.get("min_skip_seconds", 1.5)))
    fast_skip_sec = float(cfg.get("fast_skip_seconds", 15.0))
    medium_skip_sec = float(cfg.get("medium_skip_seconds", 60.0))
    max_scrobble_gap = float(cfg.get("max_scrobble_gap_seconds", 900.0))
    accept_offline_scrobbles = parse_bool(cfg.get("accept_offline_scrobbles"), True)

    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)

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
            if not isinstance(profiles, dict):
                profiles = {}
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

        sanitized_profs = {tid: sanitize_profile_for_engine(profiles.get(tid)) for tid in tracks}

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

            if (not artist or artist == "[Unknown Artist]") and " - " in title:
                p_artist, p_title = title.split(" - ", 1)
                p_artist = p_artist.strip()
                p_title = p_title.strip()
                if p_artist and p_title:
                    p_exact = by_exact.get((p_artist, p_title), [])
                    if len(p_exact) == 1:
                        return p_exact[0]
                    p_cands = by_title.get(p_title, [])
                    if len(p_cands) == 1:
                        return p_cands[0]
                    if p_cands:
                        p_matched = [
                            cid
                            for cid in p_cands
                            if p_artist in tracks[cid]["artist"] or p_artist in tracks[cid]["path"]
                        ]
                        if len(p_matched) == 1:
                            return p_matched[0]
                    rev_exact = by_exact.get((p_title, p_artist), [])
                    if len(rev_exact) == 1:
                        return rev_exact[0]
            return None

        state_exists = os.path.exists(state_path)
        if state_exists:
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                state = {}
        else:
            state = {"last_processed_ts": None, "last_ts_fingerprints": [], "weights": {}}

        all_events_raw, parse_errors = parse_events(log_path)

        # Filter to target user (skip events explicitly belonging to another user)
        user_events = [
            e for e in all_events_raw
            if not e["user"] or e["user"] == username
        ]

        def player_matches(player: str) -> bool:
            return True if not player_filter else (player_filter.lower() in player.lower())

        # Events relevant to target user + configured player filter (or Scrobble without player)
        relevant_events = [
            e for e in user_events
            if (e["msg"] == "Now Playing" and player_matches(e["player"]))
            or (e["msg"] == "Scrobbled" and (not e["player"] or player_matches(e["player"])))
        ]

        other_player_nps: Dict[str, List[datetime]] = defaultdict(list)
        if player_filter:
            for e in user_events:
                if e["msg"] == "Now Playing" and not player_matches(e["player"]):
                    otid = resolve_track(e["artist"], e["title"])
                    if otid:
                        other_player_nps[otid].append(e["ts"])

        last_ts_str = state.get("last_processed_ts")
        last_ts = parse_play_date(last_ts_str) if last_ts_str else None
        last_fps = set(state.get("last_ts_fingerprints", []))

        if state_exists and last_ts is not None:
            new_events = [
                e for e in relevant_events
                if (e["ts"] > last_ts)
                or (e["ts"] == last_ts and e["fp"] not in last_fps and e["fp_legacy"] not in last_fps)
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

        # Weight loading with 90-day tombstones for temporarily missing tracks
        raw_tombstones = state.get("weight_tombstones", {})
        weight_tombstones: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_tombstones, dict):
            for k, v in raw_tombstones.items():
                if not isinstance(v, dict):
                    continue
                ms = parse_play_date(v.get("missing_since"))
                if ms is not None and (now_utc - ms).total_seconds() <= TOMBSTONE_MAX_DAYS * 86400.0:
                    weight_tombstones[k] = dict(v)

        prev_weights = state.get("weights", {}) if isinstance(state.get("weights"), dict) else {}
        synced_ratings_raw = state.get("synced_ratings", {}) if isinstance(state.get("synced_ratings"), dict) else {}
        synced_ratings: Dict[str, int] = {
            k: int(v) for k, v in synced_ratings_raw.items() if isinstance(v, (int, float))
        }
        last_int_raw = state.get("last_interaction_ts", {}) if isinstance(state.get("last_interaction_ts"), dict) else {}
        last_interaction_ts: Dict[str, datetime] = {}
        for k, v in last_int_raw.items():
            dt = parse_play_date(v) if isinstance(v, str) else None
            if dt is not None:
                last_interaction_ts[k] = dt

        weights: Dict[str, float] = {}
        for tid in tracks:
            if tid in prev_weights:
                weights[tid] = float(prev_weights[tid])
            elif tid in weight_tombstones:
                tb_entry = weight_tombstones.pop(tid)
                weights[tid] = float(tb_entry.get("weight", 100.0))
                if "synced_rating" in tb_entry and tb_entry["synced_rating"] is not None:
                    synced_ratings[tid] = int(tb_entry["synced_rating"])
                if "last_interaction_ts" in tb_entry and isinstance(tb_entry["last_interaction_ts"], str):
                    dt = parse_play_date(tb_entry["last_interaction_ts"])
                    if dt is not None:
                        last_interaction_ts[tid] = dt
            else:
                weights[tid] = 100.0

        now_str = now_utc.strftime("%Y-%m-%d %H:%M:%S.%f+00:00")
        for tid, pw in prev_weights.items():
            if tid not in tracks:
                w_val = float(pw)
                if abs(w_val - 100.0) > 1e-6 or tid in synced_ratings:
                    weight_tombstones[tid] = {
                        "weight": w_val,
                        "synced_rating": synced_ratings.get(tid),
                        "last_interaction_ts": (
                            last_interaction_ts[tid].isoformat() if tid in last_interaction_ts else None
                        ),
                        "missing_since": now_str,
                    }

        synced_ratings = {tid: sr for tid, sr in synced_ratings.items() if tid in tracks}
        last_interaction_ts = {tid: dt for tid, dt in last_interaction_ts.items() if tid in tracks}

        # Pre-scan new_events to pair Now Playing -> Scrobble / Skip (supporting offline & cross-batch)
        pending_sessions: Dict[str, Dict[str, Any]] = {}
        if isinstance(state.get("pending_sessions"), dict):
            for _pk, pv in state["pending_sessions"].items():
                if not isinstance(pv, dict):
                    continue
                pts = parse_play_date(pv.get("ts_str"))
                if pts is not None:
                    norm_pk = normalize_player(pv.get("player", "")) or "__default__"
                    pending_sessions[norm_pk] = {
                        "ts": pts,
                        "ts_str": pv["ts_str"],
                        "artist": pv.get("artist", ""),
                        "title": pv.get("title", ""),
                        "player": pv.get("player", ""),
                        "tid": pv.get("tid"),
                    }

        recent_scrobbles: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
        if isinstance(state.get("recent_scrobbles"), dict):
            for tid, pairs in state["recent_scrobbles"].items():
                if not isinstance(pairs, list):
                    continue
                for item in pairs:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        sc_dt = parse_play_date(item[0])
                        seen_dt = parse_play_date(item[1])
                        if sc_dt is not None and seen_dt is not None and (now_utc - seen_dt).total_seconds() <= 86400.0:
                            recent_scrobbles[tid].append((sc_dt, seen_dt))

        feedback_actions: List[Tuple[str, str, datetime]] = []  # (tid, action_type, action_ts)
        log_completes: Dict[str, int] = defaultdict(int)

        for ev in new_events:
            msg = ev["msg"]
            player_key = normalize_player(ev["player"]) or "__default__"
            ev_ts = ev["ts"]
            if msg == "Now Playing":
                tid = resolve_track(ev["artist"], ev["title"])
                if player_key in pending_sessions:
                    sess = pending_sessions[player_key]
                    if tid is not None and sess.get("tid") == tid:
                        sess["ts"] = ev_ts
                        sess["ts_str"] = ev["ts_str"]
                        continue
                    pending_sessions.pop(player_key, None)
                    if sess.get("tid"):
                        gap = (ev_ts - sess["ts"]).total_seconds()
                        if gap < min_skip_sec:
                            pass  # Preload / queue init flash -> ignore
                        elif min_skip_sec <= gap <= fast_skip_sec:
                            feedback_actions.append((sess["tid"], "skip_fast", ev_ts))
                        elif fast_skip_sec < gap <= medium_skip_sec:
                            feedback_actions.append((sess["tid"], "skip_med", ev_ts))
                if tid:
                    pending_sessions[player_key] = {
                        "ts": ev_ts,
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
                    cands = [
                        k for k, s in pending_sessions.items()
                        if s["artist"] == ev["artist"] and s["title"] == ev["title"]
                    ]
                    if len(cands) == 1:
                        matched_key = cands[0]

                tid = (
                    pending_sessions[matched_key].get("tid")
                    if matched_key
                    else resolve_track(ev["artist"], ev["title"])
                )
                if not tid:
                    continue

                if not ev["player"] and player_filter and not matched_key:
                    ots_list = other_player_nps.get(tid, [])
                    if any(0.0 <= (ev_ts - ots).total_seconds() <= max_scrobble_gap for ots in ots_list):
                        continue

                if not accept_offline_scrobbles:
                    if not matched_key:
                        continue
                    gap = (ev_ts - pending_sessions[matched_key]["ts"]).total_seconds()
                    if not (0.0 <= gap <= max_scrobble_gap):
                        continue

                scrobble_ts = ev["scrobble_ts"] or ev_ts
                dur = float(tracks[tid].get("duration") or 0.0)
                dedup_win = min(30.0, 0.4 * (dur if dur > 0.0 else 200.0))
                if any(abs((scrobble_ts - prev_sc).total_seconds()) <= dedup_win for prev_sc, _seen in recent_scrobbles.get(tid, [])):
                    continue

                for i in range(len(feedback_actions) - 1, -1, -1):
                    f_tid, f_act, f_ts = feedback_actions[i]
                    if (
                        f_tid == tid
                        and f_act in ("skip_fast", "skip_med")
                        and 0.0 <= (ev_ts - f_ts).total_seconds() <= 5.0
                    ):
                        feedback_actions.pop(i)
                        break

                if matched_key:
                    pending_sessions.pop(matched_key, None)
                else:
                    for pk, ps in list(pending_sessions.items()):
                        if ps.get("tid") == tid:
                            pending_sessions.pop(pk, None)
                            break

                recent_scrobbles[tid].append((scrobble_ts, ev_ts))
                if len(recent_scrobbles[tid]) > 5:
                    recent_scrobbles[tid] = recent_scrobbles[tid][-5:]
                feedback_actions.append((tid, "scrobble", scrobble_ts))
                log_completes[tid] += 1

        # Clean very old pending sessions (> 24h) and expired recent_scrobbles
        stale_pending_sec = max(86400.0, max_scrobble_gap)
        for k in [k for k, s in pending_sessions.items() if (now_utc - s["ts"]).total_seconds() > stale_pending_sec]:
            pending_sessions.pop(k, None)
        for k in list(recent_scrobbles.keys()):
            kept = [(sc_dt, seen_dt) for sc_dt, seen_dt in recent_scrobbles[k] if (now_utc - seen_dt).total_seconds() <= 86400.0]
            if kept:
                recent_scrobbles[k] = kept
            else:
                recent_scrobbles.pop(k, None)

        # Bootstrap historical plays BEFORE cold-starting EMA taste state
        bootstrapped_plays: Dict[str, int] = {}
        if not state_exists:
            for tid, t in tracks.items():
                extra_plays = max(0, int(t["play_count"]) - log_completes.get(tid, 0))
                if extra_plays > 0:
                    bootstrapped_plays[tid] = extra_plays
                    w_cur = weights[tid]
                    for _ in range(extra_plays):
                        up_mult = max(0.15, (300.0 - w_cur) / 200.0) if w_cur >= 100.0 else 1.0
                        w_cur += 15.0 * up_mult
                    weights[tid] = w_cur

        # Load or migrate Bayesian exposure-normalized EMA state
        tag_ema_sum: Dict[str, float] = defaultdict(float)
        tag_ema_cnt: Dict[str, float] = defaultdict(float)
        global_ema_sum = 0.0
        global_ema_cnt = 0.0

        if isinstance(state.get("tag_ema_sum"), dict) and isinstance(state.get("tag_ema_cnt"), dict):
            for k, v in state["tag_ema_sum"].items():
                tag_ema_sum[str(k)] = float(v)
            for k, v in state["tag_ema_cnt"].items():
                tag_ema_cnt[str(k)] = float(v)
            global_ema_sum = float(state.get("global_ema_sum", 0.0))
            global_ema_cnt = float(state.get("global_ema_cnt", 0.0))
        elif isinstance(state.get("tag_scores"), dict):
            for k, v in state["tag_scores"].items():
                c_seed = 2.0
                tag_ema_cnt[str(k)] = c_seed
                tag_ema_sum[str(k)] = (float(v) / EMA_SCALE) * (c_seed + EMA_PRIOR_M)
        else:
            for tid, ep in bootstrapped_plays.items():
                prof = sanitized_profs[tid]
                ep_eff = min(3.0, float(ep))
                global_ema_sum += ep_eff
                global_ema_cnt += ep_eff
                for dim in TAG_DIMS:
                    val = prof.get(dim)
                    if val is not None:
                        key = f"{dim}:{val}"
                        tag_ema_sum[key] += ep_eff
                        tag_ema_cnt[key] += ep_eff

        # Elapsed-day bidirectional mean reversion & daily taste decay
        last_decay_ts = parse_play_date(state.get("last_decay_ts")) if isinstance(state.get("last_decay_ts"), str) else None
        if last_decay_ts is None and isinstance(state.get("last_recovery_date"), str):
            try:
                local_dt = datetime.strptime(state["last_recovery_date"], "%Y-%m-%d")
                last_decay_ts = (local_dt - timedelta(hours=tz_offset)).replace(tzinfo=timezone.utc)
            except Exception:
                last_decay_ts = None
        if last_decay_ts is None and isinstance(state.get("updated_at"), str):
            last_decay_ts = parse_play_date(state["updated_at"])
        if last_decay_ts is None:
            last_decay_ts = now_utc

        elapsed_days = max(0.0, (now_utc - last_decay_ts).total_seconds() / 86400.0)
        days_int = min(365, int(elapsed_days))
        skipped_in_batch = {tid for tid, act, _ in feedback_actions if act in ("skip_fast", "skip_med")}

        if state_exists and days_int >= 1:
            for tid in tracks:
                w = weights[tid]
                if w < 100.0 and tid not in skipped_in_batch:
                    weights[tid] = min(100.0, w + 1.0 * days_int)
                elif w > 100.0:
                    weights[tid] = 100.0 + (w - 100.0) * (UPPER_DAILY_DECAY ** days_int)

            td = EMA_DAILY_DECAY ** days_int
            for k in list(tag_ema_sum.keys()):
                tag_ema_sum[k] *= td
                tag_ema_cnt[k] *= td
            global_ema_sum *= td
            global_ema_cnt *= td
            last_decay_ts = last_decay_ts + timedelta(days=days_int)

        # Apply feedback actions with repeat diminishing returns & exposure-normalized EMA
        batch_scrobble_counts: Dict[str, int] = defaultdict(int)
        for tid, action_type, act_ts in feedback_actions:
            prev_int = last_interaction_ts.get(tid)
            last_interaction_ts[tid] = act_ts if prev_int is None else max(prev_int, act_ts)
            prof = sanitized_profs[tid]
            w = weights[tid]

            if action_type == "scrobble":
                cnt = batch_scrobble_counts[tid]
                batch_scrobble_counts[tid] += 1
                rep_mult = 1.0 if cnt == 0 else (0.5 if cnt == 1 else 0.2)
                up_mult = max(0.15, (300.0 - w) / 200.0) if w >= 100.0 else 1.0
                weights[tid] = w + 15.0 * rep_mult * up_mult
                reward = 1.0 * rep_mult
            elif action_type == "skip_fast":
                weights[tid] = w - 25.0
                reward = -1.0
            else:
                weights[tid] = w - 10.0
                reward = -0.4

            for k in list(tag_ema_sum.keys()):
                tag_ema_sum[k] *= EMA_EVENT_DECAY
                tag_ema_cnt[k] *= EMA_EVENT_DECAY
            global_ema_sum = global_ema_sum * EMA_EVENT_DECAY + reward
            global_ema_cnt = global_ema_cnt * EMA_EVENT_DECAY + 1.0

            for dim in TAG_DIMS:
                val = prof.get(dim)
                if val is not None:
                    key = f"{dim}:{val}"
                    tag_ema_sum[key] += reward
                    tag_ema_cnt[key] += 1.0

        local_today = (now_utc + timedelta(hours=tz_offset)).strftime("%Y-%m-%d")

        for tid, t in tracks.items():
            if int(t.get("starred", 0)) > 0 and weights[tid] < STARRED_WEIGHT_FLOOR:
                weights[tid] = STARRED_WEIGHT_FLOOR
            weights[tid] = clamp(round(weights[tid], 2), 15.0, 300.0)

        baseline = clamp(global_ema_sum / (global_ema_cnt + 2.0), -0.75, 0.75) if global_ema_cnt > 0.0 else 0.0
        tag_scores: Dict[str, float] = {}
        for k, s_val in tag_ema_sum.items():
            c_val = tag_ema_cnt.get(k, 0.0)
            excess = (s_val - baseline * c_val) / (c_val + EMA_PRIOR_M)
            tag_scores[k] = round(clamp(excess * EMA_SCALE, -30.0, 35.0), 3)

        star_counts: Dict[int, int] = defaultdict(int)
        display_stars: Dict[str, int] = {}
        rating_updates = 0

        for tid, t in tracks.items():
            cur_rating = int(t["rating"])
            is_unplayed_untouched = (
                int(t["play_count"]) == 0
                and abs(weights[tid] - 100.0) < 1e-6
                and tid not in last_interaction_ts
            )
            if sync_ratings:
                if not rate_unplayed and is_unplayed_untouched:
                    stars = cur_rating if cur_rating > 0 else weight_to_stars(weights[tid], 0)
                    display_stars[tid] = stars
                    star_counts[stars] += 1
                    continue

                prev_synced = synced_ratings.get(tid)
                if preserve_manual and cur_rating > 0:
                    if prev_synced is None:
                        display_stars[tid] = cur_rating
                        star_counts[cur_rating] += 1
                        continue
                    if cur_rating != prev_synced:
                        synced_ratings.pop(tid, None)
                        display_stars[tid] = cur_rating
                        star_counts[cur_rating] += 1
                        continue

                stars = weight_to_stars(weights[tid], cur_rating)
                display_stars[tid] = stars
                star_counts[stars] += 1
                if cur_rating != stars:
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
                synced_ratings[tid] = stars
            else:
                stars = weight_to_stars(weights[tid], cur_rating if cur_rating > 0 else synced_ratings.get(tid, 0))
                display_stars[tid] = stars
                star_counts[stars] += 1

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

    base_eff_map: Dict[str, float] = {}
    track_last_ts_map: Dict[str, Optional[datetime]] = {}
    track_artists_set: Dict[str, Set[str]] = {}

    for tid, t in tracks.items():
        prof = sanitized_profs[tid]
        track_artists_set[tid] = split_artists(t["artist"])

        present_w = 0.0
        tb_raw = 0.0
        for dim in TAG_DIMS:
            val = prof.get(dim)
            if val is not None:
                w_dim = TASTE_BONUS_WEIGHTS[dim]
                present_w += w_dim
                tb_raw += tag_scores.get(f"{dim}:{val}", 0.0) * w_dim
        tb = clamp((tb_raw / present_w) if present_w > 0.0 else 0.0, -25.0, 35.0)

        db_pd = parse_play_date(t["play_date"])
        int_ts = last_interaction_ts.get(tid)
        if db_pd is not None and int_ts is not None:
            last_ts_item: Optional[datetime] = max(db_pd, int_ts)
        else:
            last_ts_item = int_ts or db_pd
        track_last_ts_map[tid] = last_ts_item

        if last_ts_item is not None:
            age_h = max(0.0, (now_utc - last_ts_item).total_seconds() / 3600.0)
            recency_mult = 1.0 - 0.88 * math.exp(-age_h / 60.0)
            if age_h > 336.0:
                recency_mult *= min(1.25, 1.0 + 0.02 * ((age_h - 336.0) / 24.0))
        else:
            recency_mult = 1.0

        eff = max(10.0, (weights[tid] + tb) * recency_mult)
        pc = int(t["play_count"])
        w_cur = weights[tid]
        if pc == 1 and w_cur >= 110.0:
            eff *= 1.28
        elif pc == 2 and w_cur >= 115.0:
            eff *= 1.16
        if int(t.get("starred", 0)) > 0:
            eff *= 1.10
        base_eff_map[tid] = eff

    tier1_explore: Set[str] = set()
    tier2_rediscover: Set[str] = set()
    low_pool: Set[str] = set()
    safe_pool: Set[str] = set()
    old_candidates: List[Tuple[float, str]] = []

    for tid, t in tracks.items():
        w = weights[tid]
        pc = int(t["play_count"])
        if w < 85.0:
            low_pool.add(tid)
        elif pc == 0:
            tier1_explore.add(tid)
        else:
            safe_pool.add(tid)
            lts = track_last_ts_map[tid]
            age_d = ((now_utc - lts).total_seconds() / 86400.0) if lts is not None else 999.0
            if age_d >= 21.0:
                old_candidates.append((age_d, tid))

    min_safe_keep = min(30, len(safe_pool) // 2)
    if old_candidates and len(safe_pool) > min_safe_keep:
        old_candidates.sort(key=lambda x: x[0], reverse=True)
        can_move = len(safe_pool) - min_safe_keep
        for _, tid in old_candidates[:can_move]:
            safe_pool.remove(tid)
            tier2_rediscover.add(tid)

    if not tier1_explore and not tier2_rediscover and safe_pool:
        safe_by_age = sorted(
            safe_pool,
            key=lambda tid: (track_last_ts_map[tid] or now_utc),
        )
        n_promote = max(1, len(safe_by_age) // 4)
        for tid in safe_by_age[:n_promote]:
            safe_pool.remove(tid)
            tier2_rediscover.add(tid)

    def make_sorted_pool(s: Set[str]) -> List[Tuple[float, str]]:
        lst = [(base_eff_map[tid] + random.uniform(0.0, 1e-4), tid) for tid in s]
        lst.sort(key=lambda x: x[0], reverse=True)
        return lst

    tier1_list = make_sorted_pool(tier1_explore)
    tier2_list = make_sorted_pool(tier2_rediscover)
    safe_list = make_sorted_pool(safe_pool)
    low_list = make_sorted_pool(low_pool)
    removed: Set[str] = set()

    unique_artists = len({a for aset in track_artists_set.values() for a in aset})
    eff_artist_cd = min(artist_cooldown, max(0, unique_artists - 2)) if artist_cooldown > 0 else 0

    rem_artist_cnt: Counter = Counter()
    for tid in tracks:
        for a in track_artists_set[tid]:
            rem_artist_cnt[a] += 1
    rem_total = len(tracks)

    ordered: List[Tuple[str, str]] = []
    recent_artist_sets: List[Set[str]] = []
    recent_albums: List[str] = []
    prev_prof: Optional[Dict[str, Any]] = None
    energy_streak = 0
    genre_streak = 0

    def flow_mult(prof: Dict[str, Any]) -> float:
        if prev_prof is None:
            return 1.0
        m = 1.0
        e_diff = abs(int(prof["energy"]) - int(prev_prof["energy"]))
        same_g = prof["genre"] is not None and prof["genre"] == prev_prof["genre"]
        if energy_streak < 3:
            if same_g:
                m *= 1.22 if genre_streak < 3 else 0.72
            if e_diff == 0:
                m *= 1.15
            elif e_diff >= 2:
                m *= 0.55
            if prof["era"] is not None and prof["era"] == prev_prof["era"]:
                m *= 1.04
            if prof["lang"] is not None and prof["lang"] == prev_prof["lang"]:
                m *= 1.04
        else:
            if e_diff == 1:
                m *= 1.20
            elif e_diff == 0:
                m *= 0.80
            elif e_diff >= 2:
                m *= 0.60
            if same_g:
                m *= 1.08 if genre_streak < 3 else 0.72
        return m

    def pick_from_pool(pool_list: List[Tuple[float, str]], pool_alive_cnt: int, pos: int) -> Optional[str]:
        if pool_alive_cnt <= 0:
            return None
        if candidate_top_k > 0:
            top_k = min(pool_alive_cnt, candidate_top_k)
        elif pool_alive_cnt <= 20:
            top_k = max(4, min(10, pool_alive_cnt // 2 + 2))
        else:
            top_k = max(5, min(150, int(round(max(12, pool_alive_cnt * 0.15)))))

        recent_flat_window: Dict[str, int] = {}
        if eff_artist_cd > 0:
            for dist, aset in enumerate(reversed(recent_artist_sets), 1):
                for a in aset:
                    if a not in recent_flat_window:
                        recent_flat_window[a] = dist

        max_rem_artist_share = (
            max((c / max(1, rem_total) for c in rem_artist_cnt.values()), default=0.0)
            if pos > 20
            else 0.0
        )
        stop_mult = (
            MAX_FLOW_MULT * (1.0 + max(0.0, max_rem_artist_share - 0.30) * 3.0)
            if pos > 20 and max_rem_artist_share > 0.30
            else MAX_FLOW_MULT
        )

        tier0_heap: List[Tuple[float, str]] = []
        tier1_heap: List[Tuple[float, str]] = []
        kth_t0 = 0.0
        max_scan = max(top_k * 3, 180)
        clean_checked = 0

        for base_s, tid in pool_list:
            if tid in removed:
                continue
            if clean_checked >= max_scan:
                break
            if len(tier0_heap) >= top_k and base_s * stop_mult <= kth_t0:
                break

            t = tracks[tid]
            aset = track_artists_set[tid]
            artist_hit = False
            max_share = 0.0
            for a in aset:
                sh = rem_artist_cnt[a] / max(1, rem_total)
                if sh > max_share:
                    max_share = sh
            if eff_artist_cd > 0:
                for a in aset:
                    dist = recent_flat_window.get(a)
                    if dist is not None:
                        share = rem_artist_cnt[a] / max(1, rem_total)
                        local_cd = eff_artist_cd
                        if pos <= 20:
                            if share >= 0.65:
                                local_cd = max(1, int((1.0 - share) / share))
                        else:
                            if share > 1.0 / (eff_artist_cd + 1):
                                local_cd = max(1, int((1.0 - share) / share))
                        if dist <= local_cd:
                            artist_hit = True
                            break
            album_hit = album_cooldown > 0 and bool(t["album"]) and t["album"] in recent_albums

            score = base_s * flow_mult(sanitized_profs[tid])
            if pos > 20 and not artist_hit and max_share > 0.30:
                score *= 1.0 + max(0.0, max_share - 0.30) * 3.0

            if not artist_hit and not album_hit:
                clean_checked += 1
                if len(tier0_heap) < top_k:
                    heapq.heappush(tier0_heap, (score, tid))
                    if len(tier0_heap) == top_k:
                        kth_t0 = tier0_heap[0][0]
                elif score > kth_t0:
                    heapq.heapreplace(tier0_heap, (score, tid))
                    kth_t0 = tier0_heap[0][0]
            elif not tier0_heap:
                pen = score * (0.05 if artist_hit else 1.0) * (0.20 if album_hit else 1.0)
                if len(tier1_heap) < top_k:
                    heapq.heappush(tier1_heap, (pen, tid))
                elif pen > tier1_heap[0][0]:
                    heapq.heapreplace(tier1_heap, (pen, tid))

        chosen_cands = tier0_heap if tier0_heap else tier1_heap
        if not chosen_cands:
            return None
        return weighted_pick(chosen_cands)

    t1_cnt, t2_cnt, safe_cnt, low_cnt = len(tier1_list), len(tier2_list), len(safe_list), len(low_list)
    t1_pops = t2_pops = safe_pops = low_pops = 0
    total_tracks = len(tracks)

    for pos in range(1, total_tracks + 1):
        is_explore_slot = pos > 1 and pos % explore_interval == 0 and (t1_cnt + t2_cnt) > 0
        chosen_tid = None
        mode = "safe"

        if is_explore_slot:
            if t1_cnt > 0:
                chosen_tid = pick_from_pool(tier1_list, t1_cnt, pos)
                t1_cnt -= 1
                t1_pops += 1
                if t1_pops >= len(tier1_list) // 2 and len(tier1_list) > 256:
                    tier1_list = [x for x in tier1_list if x[1] not in removed]
                    t1_pops = 0
                mode = "explore"
            else:
                chosen_tid = pick_from_pool(tier2_list, t2_cnt, pos)
                t2_cnt -= 1
                t2_pops += 1
                if t2_pops >= len(tier2_list) // 2 and len(tier2_list) > 256:
                    tier2_list = [x for x in tier2_list if x[1] not in removed]
                    t2_pops = 0
                mode = "revisit"
        elif safe_cnt > 0:
            chosen_tid = pick_from_pool(safe_list, safe_cnt, pos)
            safe_cnt -= 1
            safe_pops += 1
            if safe_pops >= len(safe_list) // 2 and len(safe_list) > 256:
                safe_list = [x for x in safe_list if x[1] not in removed]
                safe_pops = 0
            mode = "safe"
        elif t1_cnt > 0:
            chosen_tid = pick_from_pool(tier1_list, t1_cnt, pos)
            t1_cnt -= 1
            t1_pops += 1
            if t1_pops >= len(tier1_list) // 2 and len(tier1_list) > 256:
                tier1_list = [x for x in tier1_list if x[1] not in removed]
                t1_pops = 0
            mode = "explore"
        elif t2_cnt > 0:
            chosen_tid = pick_from_pool(tier2_list, t2_cnt, pos)
            t2_cnt -= 1
            t2_pops += 1
            if t2_pops >= len(tier2_list) // 2 and len(tier2_list) > 256:
                tier2_list = [x for x in tier2_list if x[1] not in removed]
                t2_pops = 0
            mode = "revisit"
        else:
            chosen_tid = pick_from_pool(low_list, low_cnt, pos)
            low_cnt -= 1
            low_pops += 1
            if low_pops >= len(low_list) // 2 and len(low_list) > 256:
                low_list = [x for x in low_list if x[1] not in removed]
                low_pops = 0
            mode = "low"

        if chosen_tid is None:
            break

        ordered.append((chosen_tid, mode))
        removed.add(chosen_tid)
        rem_total -= 1
        for a in track_artists_set[chosen_tid]:
            rem_artist_cnt[a] -= 1

        chosen_track = tracks[chosen_tid]
        chosen_prof = sanitized_profs[chosen_tid]

        if eff_artist_cd > 0:
            recent_artist_sets.append(track_artists_set[chosen_tid])
            if len(recent_artist_sets) > eff_artist_cd:
                recent_artist_sets.pop(0)
        if album_cooldown > 0 and chosen_track["album"]:
            recent_albums.append(chosen_track["album"])
            if len(recent_albums) > album_cooldown:
                recent_albums.pop(0)

        if prev_prof is not None and int(chosen_prof["energy"]) == int(prev_prof["energy"]):
            energy_streak += 1
        else:
            energy_streak = 1
        if prev_prof is not None and chosen_prof["genre"] is not None and chosen_prof["genre"] == prev_prof["genre"]:
            genre_streak += 1
        else:
            genre_streak = 1
        prev_prof = chosen_prof

    # Monotonic cursor update (preserve last_ts_fingerprints if log rotated/emptied)
    new_last_ts_dt = last_ts
    new_last_ts_str = last_ts_str
    if relevant_events:
        cand_last = relevant_events[-1]
        if new_last_ts_dt is None or cand_last["ts"] >= new_last_ts_dt:
            new_last_ts_dt = cand_last["ts"]
            new_last_ts_str = cand_last["ts_str"]

    if new_last_ts_dt is not None:
        curr_fps = {e["fp"] for e in relevant_events if e["ts"] == new_last_ts_dt}
        new_fps = sorted(last_fps | curr_fps) if new_last_ts_dt == last_ts else sorted(curr_fps)
    else:
        new_fps = []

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
        serializable_recent_scrobbles = {
            tid: [[sc_dt.isoformat(), seen_dt.isoformat()] for sc_dt, seen_dt in pairs]
            for tid, pairs in recent_scrobbles.items()
        }
        serializable_last_interaction = {
            tid: dt.isoformat() for tid, dt in last_interaction_ts.items()
        }
        new_state = {
            "state_version": 2,
            "last_processed_ts": new_last_ts_str,
            "last_ts_fingerprints": new_fps,
            "last_recovery_date": local_today,
            "last_decay_ts": last_decay_ts.isoformat(),
            "updated_at": now_str,
            "pending_sessions": serializable_pending,
            "recent_scrobbles": serializable_recent_scrobbles,
            "synced_ratings": synced_ratings,
            "last_interaction_ts": serializable_last_interaction,
            "weight_tombstones": weight_tombstones,
            "weights": weights,
            "tag_scores": tag_scores,
            "tag_ema_sum": dict(tag_ema_sum),
            "tag_ema_cnt": dict(tag_ema_cnt),
            "global_ema_sum": round(global_ema_sum, 6),
            "global_ema_cnt": round(global_ema_cnt, 6),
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
                "stars": display_stars[tid],
                "mode": mode,
                "genre": sanitized_profs[tid]["genre"] or "unknown",
                "energy": sanitized_profs[tid]["energy"],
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
