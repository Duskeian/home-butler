#!/usr/bin/env python3
"""
Navidrome Track Profiler (tagger.py)
------------------------------------
Zero-dependency 5-dimension track profiler for navidrome-smart-shuffle.
Generates track_profiles.json using Navidrome DB metadata + built-in rules,
with optional OpenAI-compatible LLM batch tagging (--llm) for higher accuracy.
"""

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List

from navidrome_smart_shuffle import (
    atomic_write_text,
    check_db_schema,
    fetch_accessible_tracks,
    infer_fallback_profile,
    load_config,
    open_navidrome_db,
    resolve_user,
)

VALID_GENRES = {
    "guofeng",
    "pop_00s",
    "classic_90s",
    "dj_dance",
    "rock",
    "folk_ballad",
    "anime_jp",
    "western_pop",
    "epic_inst",
}
VALID_ERAS = {"classic", "2000s", "modern", "timeless"}
VALID_LANGS = {"mandarin", "cantonese", "english", "japanese", "instrumental"}
VALID_VOCALS = {"male", "female", "duet_group", "instrumental"}

LLM_SYSTEM_PROMPT = (
    "You are a music metadata classifier. Given a JSON list of tracks with id, artist, title, "
    "db_genre, and year, return ONLY a JSON object mapping each id to:\n"
    '{"genre": one of ["guofeng","pop_00s","classic_90s","dj_dance","rock","folk_ballad","anime_jp","western_pop","epic_inst"], '
    '"energy": integer 1 (calm/ballad), 2 (mid-tempo/groovy), or 3 (upbeat/high-energy), '
    '"era": one of ["classic","2000s","modern","timeless"], '
    '"lang": one of ["mandarin","cantonese","english","japanese","instrumental"], '
    '"vocal": one of ["male","female","duet_group","instrumental"]}.\n'
    "Output valid JSON only, without markdown fences."
)


def call_llm_batch(
    batch: List[Dict[str, Any]],
    api_base: str,
    api_key: str,
    model: str,
    timeout: int = 60,
) -> Dict[str, Dict[str, Any]]:
    endpoint = api_base.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(batch, ensure_ascii=False)},
        ],
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    if not isinstance(data, dict):
        raise ValueError("LLM response root is not a JSON object.")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("LLM response missing non-empty choices.")
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("LLM choice[0] is not a JSON object.")
    message = first.get("message")
    if not isinstance(message, dict):
        raise ValueError("LLM choice[0] missing message.")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("LLM response content is empty or non-string.")

    content = content.strip()
    if content.startswith("```"):
        lines = [ln for ln in content.splitlines() if not ln.strip().startswith("```")]
        content = "\n".join(lines).strip()

    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise ValueError("LLM parsed output is not a JSON mapping.")
    return parsed


def sanitize_profile(raw: Dict[str, Any], fallback: Dict[str, Any], source: str) -> Dict[str, Any]:
    raw_genre = raw.get("genre")
    genre = raw_genre if isinstance(raw_genre, str) and raw_genre in VALID_GENRES else fallback["genre"]

    raw_energy = raw.get("energy", fallback["energy"])
    if isinstance(raw_energy, (int, float)) and not isinstance(raw_energy, bool):
        energy = max(1, min(3, int(raw_energy)))
    elif isinstance(raw_energy, str) and raw_energy.strip().isdigit():
        energy = max(1, min(3, int(raw_energy.strip())))
    else:
        energy = fallback["energy"]

    raw_era = raw.get("era")
    era = raw_era if isinstance(raw_era, str) and raw_era in VALID_ERAS else fallback["era"]

    raw_lang = raw.get("lang")
    lang = raw_lang if isinstance(raw_lang, str) and raw_lang in VALID_LANGS else fallback["lang"]

    raw_vocal = raw.get("vocal")
    vocal = raw_vocal if isinstance(raw_vocal, str) and raw_vocal in VALID_VOCALS else fallback["vocal"]

    return {
        "artist": fallback["artist"],
        "title": fallback["title"],
        "genre": genre,
        "energy": energy,
        "era": era,
        "lang": lang,
        "vocal": vocal,
        "source": source,
    }


def build_profiles(
    cfg: Dict[str, Any],
    use_llm: bool = False,
    api_base: str = "",
    api_key: str = "",
    model: str = "gpt-4o-mini",
    batch_size: int = 30,
    overwrite: bool = False,
) -> Dict[str, Any]:
    db_path = cfg["db_path"]
    profiles_path = cfg["profiles_path"]

    if os.path.exists(profiles_path) and not overwrite:
        with open(profiles_path, "r", encoding="utf-8") as f:
            profiles = json.load(f)
    else:
        profiles = {}

    conn = open_navidrome_db(db_path, readonly=True)
    try:
        cur = conn.cursor()
        schema_info = check_db_schema(cur, require_rating_write=False)
        user_id, _username, is_admin = resolve_user(cur, cfg)
        tracks = fetch_accessible_tracks(cur, schema_info, user_id, is_admin, cfg.get("library_ids"))
    finally:
        conn.close()

    pending = [
        {"id": tid, **t}
        for tid, t in tracks.items()
        if overwrite or tid not in profiles
    ]
    if not pending:
        return {"total": len(tracks), "added": 0, "llm_batches": 0, "llm_failures": 0}

    llm_batches = 0
    llm_failures = 0
    working = {} if overwrite else dict(profiles)

    if use_llm:
        for i in range(0, len(pending), max(1, batch_size)):
            chunk = pending[i : i + max(1, batch_size)]
            payload_items = [
                {
                    "id": item["id"],
                    "artist": item["artist"],
                    "title": item["title"],
                    "db_genre": item["db_genre"],
                    "year": int(item["db_year"] or 0),
                }
                for item in chunk
            ]
            llm_result: Dict[str, Any] = {}
            ok = False
            for attempt in range(2):
                try:
                    llm_result = call_llm_batch(payload_items, api_base=api_base, api_key=api_key, model=model)
                    ok = True
                    llm_batches += 1
                    break
                except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError, TypeError):
                    if attempt == 0:
                        time.sleep(1.0)
            if not ok:
                llm_failures += 1

            for item in chunk:
                fb = infer_fallback_profile(
                    item["artist"], item["title"], item["path"], item["db_genre"], int(item["db_year"] or 0)
                )
                raw = llm_result.get(item["id"])
                if ok and isinstance(raw, dict):
                    working[item["id"]] = sanitize_profile(raw, fb, source="llm")
                else:
                    fb["source"] = "fallback"
                    working[item["id"]] = fb

            if not overwrite:
                atomic_write_text(profiles_path, json.dumps(working, ensure_ascii=False, indent=2) + "\n", mode=0o600)

        if overwrite:
            atomic_write_text(profiles_path, json.dumps(working, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    else:
        for item in pending:
            fb = infer_fallback_profile(
                item["artist"], item["title"], item["path"], item["db_genre"], int(item["db_year"] or 0)
            )
            fb["source"] = "rule"
            working[item["id"]] = fb
        atomic_write_text(profiles_path, json.dumps(working, ensure_ascii=False, indent=2) + "\n", mode=0o600)

    return {
        "total": len(tracks),
        "added": len(pending),
        "llm_batches": llm_batches,
        "llm_failures": llm_failures,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate track_profiles.json for Navidrome Smart Shuffle")
    parser.add_argument("--config", default=os.environ.get("NSS_CONFIG", "./config.json"), help="Path to config.json")
    parser.add_argument("--llm", action="store_true", help="Use OpenAI-compatible LLM endpoint for higher accuracy")
    parser.add_argument("--api-base", default=os.environ.get("OPENAI_API_BASE", "https://api.openai.com/v1"))
    parser.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", ""))
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"))
    parser.add_argument("--batch-size", type=int, default=30)
    parser.add_argument("--overwrite", action="store_true", help="Regenerate profiles for all tracks")
    args = parser.parse_args()

    cfg = load_config(args.config)
    res = build_profiles(
        cfg,
        use_llm=args.llm,
        api_base=args.api_base,
        api_key=args.api_key,
        model=args.model,
        batch_size=args.batch_size,
        overwrite=args.overwrite,
    )
    print(
        f"Profiled tracks: total={res['total']}, newly_added={res['added']}, "
        f"llm_batches={res['llm_batches']}, llm_failures={res['llm_failures']}"
    )


if __name__ == "__main__":
    main()
