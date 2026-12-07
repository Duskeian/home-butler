"""Fusion reporter: local door-identity + 3-frame temporal VLM (local GPU first, strictly anonymous cloud fallback)."""
import asyncio
import base64
import hashlib
import json
import re
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

import os
import windows_vision as win
from cloud_vlm import API_URL as CLOUD_API_URL, ENV, LEDGER, MODEL as CLOUD_MODEL, NoRedirect, TZ, _read_api_key, complete, ensure_ledger


def _load_site_profiles():
    candidates = []
    if os.getenv("SITE_PROFILES_JSON"):
        candidates.append(Path(os.getenv("SITE_PROFILES_JSON")))
    here = Path(__file__).resolve().parent
    candidates.extend([
        Path("/app/config/site_profiles.json"),
        Path("/app/config/site_profiles.example.json"),
        here.parent.parent / "config" / "site_profiles.json",
        here.parent.parent / "config" / "site_profiles.example.json",
    ])
    for cand in candidates:
        if cand.is_file():
            try:
                return json.loads(cand.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {"default_site": "Entry-North", "sites": {}, "member_hints": {}}


_PROFILES_CFG = _load_site_profiles()
SITE = os.getenv("DEFAULT_SITE", str(_PROFILES_CFG.get("default_site") or "Entry-North")).strip()
SITES = tuple(s.strip() for s in os.getenv("ENABLED_SITES", "").split(",") if s.strip()) or tuple(_PROFILES_CFG.get("sites", {}).keys()) or (SITE,)
FLAG = win.ROOT / "split-report-enabled"
CLOUD_FLAG = win.ROOT / "cloud-vlm-enabled"
MAX_AGE = 900
CLOUD_MAX_DAY_PER_SITE = int(os.getenv("CLOUD_MAX_DAY_PER_SITE", "20"))
CLOUD_MAX_MONTH = int(os.getenv("CLOUD_MAX_MONTH", "300"))

IDENTITY_URL = os.getenv("IDENTITY_API_URL", "http://127.0.0.1:18491").rstrip("/") + "/api/identify"
REVIEW_UI_URL = os.getenv("REVIEW_UI_URL", "http://127.0.0.1:18491/").strip()

V2_PROMPT = (
    "这是一段门口监控按时间顺序（前、中、后）截取的画面。请用简洁、客观的中文写一段门禁摘要（2到3句，不超过120字）："
    "1.说明画面中实际可见几人，尽量区分成年人或儿童，描述明显衣着颜色和款式以及随身物品（如快递、外卖、背包、袋子、雨伞等）；"
    "2.结合多帧位置变化说明动作与进出方向（进门、出门、门口停留等），看不清则不猜测；"
    "3.禁止猜测具体姓名，忽略画面时间戳和水印文字。如果所有画面都完全没有真实人员（仅空门、光影或宠物），只输出 NONE。"
)

LOCAL_SITE_PROFILES = dict(_PROFILES_CFG.get("sites") or {})
MEMBER_HINTS = dict(_PROFILES_CFG.get("member_hints") or {})


def build_local_fallback_prompt(site: str) -> str:
    profile = LOCAL_SITE_PROFILES.get(site)
    if not profile:
        return V2_PROMPT
    return (
        f"这是一段{site}门口监控按时间顺序（前、中、后）截取的画面。{profile}"
        "如果所有画面都完全没有真实人员（仅空门、光影或宠物），只输出 NONE。"
        "否则请仅根据画面里真实可见的人物性别、年龄段（成年男/成年女/中老年男/中老年女/儿童）、身形发型与衣着，严格按两行输出（总字数不超过120字，忽略时间戳和水印）：\n"
        "推测身份：<若与常住成员性别/年龄段明显吻合，写“疑似xxx”（多人用顿号隔开）；若明显是快递/外卖/陌生人写“陌生人”；若完全看不清性别与年龄写“未确认”>\n"
        "摘要：<1到2句客观描述人物衣着、随身物品及进出门动作；看不清不猜测>"
    )


def _format_local_fallback(text: str) -> str:
    m = re.match(r"^(推测身份[：:].+?)\s+摘要[：:]\s*(.+)$", text)
    if m:
        return f"{m.group(1).strip()}\n{m.group(2).strip()}"
    return text


def build_identity_prompt(confirmed_names: list, suspected_names: list, unknown_count: int) -> str:
    all_names = list(confirmed_names) + list(suspected_names)
    total_people = len(all_names) + max(0, int(unknown_count))
    hints = []
    if total_people > 1:
        for member, hint in MEMBER_HINTS.items():
            if any(member in n for n in all_names):
                hints.append(hint)
    glasses_hint = f"提示：{'；'.join(hints)}，可据此区分动作归属。" if hints else ""
    parts = []
    if confirmed_names:
        parts.append(f"已确认家人：{'、'.join(confirmed_names)}")
    if suspected_names:
        clean_susp = [n.removeprefix("疑似") for n in suspected_names]
        parts.append(f"疑似人员（仅供参考，请勿当作完全确认）：{'、'.join(clean_susp)}")
    if unknown_count > 0:
        parts.append(f"另有约{unknown_count}名未确认身份人员")
    who_desc = "；".join(parts)
    if unknown_count <= 0 and not suspected_names:
        return (
            f"这是一段门口监控按时间顺序（前、中、后）截取的画面。{who_desc}。"
            f"{glasses_hint}"
            "请直接用这些称呼，用1到2句简洁客观的中文说明他们的进出门方向和动作（不超过90字），"
            "不要把同一人重复描述成“未确认人员”，不要赘述基础外貌细节，若无法分辨谁做了哪个动作可合并描述，忽略画面时间戳和水印。"
        )
    return (
        f"这是一段门口监控按时间顺序（前、中、后）截取的画面。{who_desc}。"
        f"{glasses_hint}"
        "请用简洁客观的中文说明画面中人员的进出门方向、动作与明显衣着（不超过110字），"
        "疑似人员如与画面明显不符请按实际性别/年龄段客观描述，忽略时间戳和水印。"
    )


def _format_id_header(confirmed: list, suspected: list) -> str:
    lines = []
    if confirmed:
        lines.append(f"确认身份：{'、'.join(confirmed)}")
    if suspected:
        clean_susp = [n.removeprefix("疑似") for n in suspected]
        lines.append(f"疑似身份：{'、'.join(clean_susp)}")
    return "\n".join(lines)


def enabled(site, opened_at=None):
    if site not in SITES:
        return False
    if os.getenv("SPLIT_REPORT_ENABLED", "").strip().lower() in ("1", "true", "yes"):
        return True
    site_flag = win.ROOT / f"split-{site}"
    flag = site_flag if site_flag.is_file() else FLAG
    try:
        cut = int(flag.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return False
    return opened_at is None or opened_at >= cut


def schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS door_split_report (
        push_key TEXT PRIMARY KEY, opened_at INTEGER NOT NULL, clip_path TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued', video_id TEXT NOT NULL, report_id TEXT, updated INTEGER NOT NULL,
        site TEXT NOT NULL DEFAULT 'Site-A'
    )""")
    if "site" not in {r[1] for r in conn.execute("PRAGMA table_info(door_split_report)")}:
        conn.execute("ALTER TABLE door_split_report ADD COLUMN site TEXT NOT NULL DEFAULT 'Site-A'")


def record_video(db_path, push_key, opened_at, rel, result, site=SITE):
    """Persist positive video ACK and queue optional second message in one transaction."""
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE door_push SET state='sent',message_id=?,error=NULL,payload=NULL WHERE push_key=?",
            (result["message_id"], push_key),
        )
        if result.get("has_video") and result.get("message_id") and rel:
            conn.execute(
                """INSERT OR IGNORE INTO door_split_report
                (push_key,opened_at,clip_path,video_id,updated,site) VALUES (?,?,?,?,?,?)""",
                (push_key, opened_at, rel, result["message_id"], int(time.time()), site),
            )


def claim(db_path):
    now = int(time.time())
    sites = [site for site in SITES if enabled(site)]
    if not sites:
        return None
    sites += [""] * (2 - len(sites))
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DELETE FROM door_split_report WHERE updated<?", (now - 14 * 86400,))
        conn.execute(
            "UPDATE door_split_report SET state='expired',updated=? WHERE state='queued' AND opened_at<?",
            (now, now - MAX_AGE),
        )
        return conn.execute(
            """UPDATE door_split_report SET state='running',updated=? WHERE push_key=(
            SELECT push_key FROM door_split_report WHERE state='queued' AND site IN (?,?) ORDER BY opened_at LIMIT 1)
            AND state='queued' RETURNING push_key,opened_at,clip_path,site""",
            (now, *sites),
        ).fetchone()


def mark(db_path, key, state, msg=None):
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE door_split_report SET state=?,report_id=?,updated=? WHERE push_key=?",
            (state, msg, int(time.time()), key),
        )


def _probe_duration(clip_path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(clip_path),
            ],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            text=True,
        ).strip()
        dur = float(out)
        if 0.3 <= dur <= 120.0:
            return dur
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 7.0


def extract_keyframes(clip_path: Path):
    """Extract up to 3 chronological 768px watermark-cropped JPEG frames."""
    dur = _probe_duration(clip_path)
    if dur < 2.5:
        ts_list = [min(0.2, dur * 0.2), dur * 0.5, max(0.2, dur - 0.2)]
    else:
        ts_list = [dur * 0.20, dur * 0.50, dur * 0.80]

    pics = []
    seen = set()
    for ts in ts_list:
        try:
            jpg = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{ts:.2f}",
                    "-i",
                    str(clip_path),
                    "-map",
                    "0:v:0",
                    "-an",
                    "-map_metadata",
                    "-1",
                    "-vf",
                    "crop=iw:ih*0.94:0:ih*0.06,scale=768:-2",
                    "-frames:v",
                    "1",
                    "-threads",
                    "1",
                    "-c:v",
                    "mjpeg",
                    "-q:v",
                    "4",
                    "-f",
                    "image2pipe",
                    "pipe:1",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=3.0,
            ).stdout
            if 250 < len(jpg) < 220000 and jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9"):
                digest = hashlib.md5(jpg).digest()
                if digest not in seen:
                    seen.add(digest)
                    pics.append(jpg)
        except (OSError, subprocess.SubprocessError):
            continue
    return pics


def clean_observation(raw: str):
    """Lightly sanitize natural-language observation without rigid word-list rejection."""
    if not isinstance(raw, str):
        return "invalid", None
    text = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    text = re.sub(r"\A```[a-zA-Z0-9_-]*\s*|\s*```\Z", "", text).strip()
    text = text.strip("`\"' \r\n\t")
    text = re.sub(r"\s*\n+\s*", " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip()

    if not text or text.upper() == "NONE" or text.upper().startswith("NONE"):
        return "none", None
    if len(text) < 6:
        return "invalid", None
    if len(text) > 280:
        text = text[:277].rstrip("，、；。 ") + "…"
    return "ok", text


def query_identity(rel: str, site: str, opened_at=None, timeout: float = 48.0):
    """Query local door-identity-v3 container on 127.0.0.1:18491."""
    try:
        body = {"clip_path": rel, "site": site}
        if opened_at is not None:
            body["opened_at"] = opened_at
        headers = {"Content-Type": "application/json"}
        tok = os.getenv("REVIEW_UI_TOKEN", "").strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(
            IDENTITY_URL,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(req, timeout=timeout) as resp:
            obj = json.loads(resp.read(65536))
            return obj if isinstance(obj, dict) and obj.get("ok") else None
    except Exception as exc:
        print(f"[door-split-identity] {type(exc).__name__}", flush=True)
        return None


def reserve_cloud(site, key, now):
    """Reserve one bounded cloud fallback call without a hard expiration date."""
    if site not in SITES:
        return None
    day = datetime.fromtimestamp(now, TZ).date().isoformat()
    req = hashlib.sha256((site + "\0" + key).encode()).hexdigest()
    with closing(sqlite3.connect(LEDGER, timeout=0.4)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        ensure_ledger(db)
        if db.execute("SELECT 1 FROM calls WHERE id=?", (req,)).fetchone():
            return None
        used = db.execute("SELECT COUNT(*) FROM calls WHERE day=? AND site=?", (day, site)).fetchone()[0]
        total = db.execute(
            "SELECT COUNT(*) FROM calls WHERE day>=? AND day<?", (day[:7] + "-01", day[:7] + "-32")
        ).fetchone()[0]
        if used >= CLOUD_MAX_DAY_PER_SITE or total >= CLOUD_MAX_MONTH:
            return None
        db.execute("INSERT INTO calls(id,day,outcome,site) VALUES(?,?,'reserved',?)", (req, day, site))
    return req


def _describe_local(pics, active, prompt_text=V2_PROMPT):
    if not active() or not win.enabled():
        return "unavailable", None
    try:
        with win.request("/warm", b"", 2.6) as response:
            if response.status != 202:
                return "unavailable", None
        payload = {
            "images": [base64.b64encode(p).decode("ascii") for p in pics],
            "prompt": prompt_text,
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        deadline = time.monotonic() + 65
        while active() and time.monotonic() < deadline:
            try:
                with win.request("/caption", data, 42) as response:
                    obj = json.loads(response.read(65536))
                val = obj.get("answer")
                if obj.get("model") != win.LOCAL_MODEL or not isinstance(val, str):
                    return "unavailable", None
                status, text = clean_observation(val)
                if status in ("ok", "none"):
                    return status, text
                return "unavailable", None
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                if code != 503:
                    return "unavailable", None
                time.sleep(2)
        return "unavailable", None
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return "unavailable", None


def _cloud_enabled() -> bool:
    env_val = os.getenv("CLOUD_VLM_ENABLED", "").strip().lower()
    if env_val in ("0", "false", "no", "off"):
        return False
    if env_val in ("1", "true", "yes", "on"):
        return True
    return CLOUD_FLAG.is_file()


def _describe_cloud(pics, site, key, active):
    if not active() or not _cloud_enabled():
        return "unavailable", None
    rid = None
    usage = {}
    try:
        api_key = _read_api_key()
        if not api_key:
            return "unavailable", None
        rid = reserve_cloud(site, "split-cloud-v2:" + str(key), time.time())
        if not rid:
            return "unavailable", None
        if not active():
            complete(rid, "split_cloud_v2_cancelled")
            return "unavailable", None
        content = [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(p).decode("ascii")}}
            for p in pics
        ]
        content.append({"type": "text", "text": V2_PROMPT})
        payload = {
            "model": CLOUD_MODEL,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": 260,
            "temperature": 0.1,
            "stream": False,
        }
        request = urllib.request.Request(
            CLOUD_API_URL,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=18.0) as response:
            data = json.loads(response.read(65536))
        usage = data.get("usage") or {}
        answer = data["choices"][0]["message"]["content"]
        if data.get("model") != CLOUD_MODEL or not isinstance(answer, str):
            complete(rid, "split_cloud_v2_badmodel", usage)
            return "invalid", None
        status, text = clean_observation(answer)
        complete(rid, f"split_cloud_v2_{status}", usage)
        if status in ("ok", "none") and active():
            return status, text
        return "invalid", None
    except Exception as exc:
        if rid:
            try:
                complete(rid, "split_cloud_v2_failed", usage)
            except Exception:
                pass
        print(f"[door-split-cloud] site={site} {type(exc).__name__}", flush=True)
        return "failed", None


def _bg_warm():
    try:
        with win.request("/warm", b"", 2.6):
            pass
    except Exception:
        pass


def describe(rel, site, key, active, id_info=None, opened_at=None):
    """Identify first; if confirmed give identity-based summary, otherwise give scene description."""
    if not active():
        return None, None, None
    clips = (win.DATA / "clips").resolve()
    clip = (win.DATA / rel).resolve()
    if not clip.is_relative_to(clips) or clip.suffix.lower() != ".mp4" or not clip.is_file():
        return None, None, None

    if id_info is None:
        if win.enabled():
            threading.Thread(target=_bg_warm, daemon=True).start()
        id_info = query_identity(rel, site, opened_at=opened_at)

    confirmed = []
    suspected = []
    unknown_count = 0
    if isinstance(id_info, dict):
        for n in (id_info.get("confirmed_names") or []):
            if n and n not in confirmed:
                confirmed.append(n)
        for n in (id_info.get("l2_names") or []):
            if not n:
                continue
            base = re.sub(r"\([^)]*\)$", "", n.removeprefix("疑似")).strip()
            if base in confirmed or n in suspected:
                continue
            suspected.append(n)
        unknown_count = int(id_info.get("unknown_count") or 0)

    pics = extract_keyframes(clip)
    if not pics or not active():
        if confirmed or suspected:
            return _format_id_header(confirmed, suspected), ("身份确认" if confirmed else "疑似身份"), "identity"
        return None, None, None

    # Branch A: Router returned confirmed and/or suspected identities (never upgrade suspected -> confirmed; never send names to cloud)
    if confirmed or suspected:
        header = _format_id_header(confirmed, suspected)
        tail = f"\n纠错台：{REVIEW_UI_URL}" if (suspected or unknown_count > 0) else ""
        loc_title = "身份分析（本地）" if confirmed else "疑似分析（本地）"
        cld_title = "身份分析（云端）" if confirmed else "疑似分析（云端）"
        id_title = "身份确认" if confirmed else "疑似身份"
        loc_status, loc_text = _describe_local(pics, active, prompt_text=build_identity_prompt(confirmed, suspected, unknown_count))
        if loc_status == "ok" and loc_text:
            return f"{header}\n{loc_text}{tail}", loc_title, "local"
        if unknown_count <= 0:
            return f"{header}{tail}", id_title, "identity"
        cld_status, cld_text = _describe_cloud(pics, site, key, active)
        if cld_status == "ok" and cld_text:
            return f"{header}\n画面补充：{cld_text}{tail}", cld_title, "cloud"
        return f"{header}{tail}", id_title, "identity"

    # Branch B: Identity uncertain -> scene description (local first with site profile, anonymous cloud fallback)
    loc_status, loc_text = _describe_local(pics, active, prompt_text=build_local_fallback_prompt(site))
    if loc_status == "ok" and loc_text:
        return f"{_format_local_fallback(loc_text)}\n纠错台：{REVIEW_UI_URL}", "本地分析", "local"
    if loc_status == "none":
        return None, None, None

    cld_status, cld_text = _describe_cloud(pics, site, key, active)
    if cld_status == "ok" and cld_text:
        return f"{cld_text}\n纠错台：{REVIEW_UI_URL}", "云端分析", "cloud"
    return None, None, None


def run_job(db_path, job, send):
    key, opened_at, rel, site = job
    active = lambda: enabled(site, opened_at) and time.time() < opened_at + MAX_AGE
    try:
        description, title_tag, source = describe(rel, site, key, active, opened_at=opened_at)
        if not description or not title_tag or not active():
            mark(db_path, key, "no_evidence")
            return
        stamp = datetime.fromtimestamp(opened_at).strftime("%Y-%m-%d %H:%M:%S")
        report_key = str(uuid.uuid5(uuid.NAMESPACE_URL, "door-local-followup:" + key))
        card = {
            "zh_cn": {
                "title": f"🚪 {site} · {title_tag}",
                "content": [[{"tag": "text", "text": f"对应录像触发：{stamp}\n{description}"}]],
            }
        }
        result = send(card, report_key)
        msg = result.get("message_id")
        if not (result.get("ok") and msg):
            mark(db_path, key, "unconfirmed")
            return
        mark(db_path, key, "sent", msg)
        print(f"[door-split-report-ack] site={site} opened_at={opened_at} source={source}", flush=True)
    except Exception as exc:
        mark(db_path, key, "unconfirmed")
        print(f"[door-split-report] opened_at={opened_at} {type(exc).__name__}", flush=True)


async def loop(db_path, send):
    while True:
        if any(enabled(site) for site in SITES):
            try:
                job = await asyncio.to_thread(claim, db_path)
                if job:
                    await asyncio.to_thread(run_job, db_path, job, send)
                    continue
            except Exception as exc:
                print(f"[door-split-queue] {type(exc).__name__}", flush=True)
        await asyncio.sleep(2)
