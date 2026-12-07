"""Bounded, strictly anonymous cloud VLM fallback. Two downsized frames, zero identity."""
import base64
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import urllib.request
from contextlib import closing
from pathlib import Path

TZ = dt.timezone(dt.timedelta(hours=8))
MODEL = os.getenv("CLOUD_VLM_MODEL", "Qwen/Qwen3-VL-8B-Instruct").strip()
API_URL = os.getenv("CLOUD_VLM_API_URL", "https://api.openai.com/v1/chat/completions").strip()
DATA = Path(os.getenv("DOOR_DATA_DIR", "/app/data"))
FLAG = DATA / "door-local-ipc" / "cloud-vlm-enabled"
LEDGER = DATA / "cloud_vlm_usage.sqlite3"
ENV = Path(os.getenv("DOOR_ENV_PATH", "/app/.env"))
SITES = tuple(s.strip() for s in os.getenv("ENABLED_SITES", "Site-A,Site-B").split(",") if s.strip())
MAX_DAY_PER_SITE = int(os.getenv("CLOUD_MAX_DAY_PER_SITE", "10"))
MAX_MONTH = int(os.getenv("CLOUD_MAX_MONTH", "100"))


def ensure_ledger(db):
    db.execute("create table if not exists calls(id text primary key,day text,outcome text,input integer,output integer,site text)")
    if "site" not in {r[1] for r in db.execute("pragma table_info(calls)")}:
        db.execute("alter table calls add column site text")
    db.execute("create index if not exists calls_day_site on calls(day,site)")


def within_budget(db, site, day):
    used = db.execute("select count(*) from calls where day=? and site=?", (day, site)).fetchone()[0]
    total = db.execute("select count(*) from calls where day>=? and day<?", (day[:7] + "-01", day[:7] + "-32")).fetchone()[0]
    return used < MAX_DAY_PER_SITE and total < MAX_MONTH


def reserve(site, key, now):
    if site not in SITES:
        return None
    day = dt.datetime.fromtimestamp(now, TZ).date().isoformat()
    req = hashlib.sha256((site + "\0" + key).encode()).hexdigest()
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(LEDGER, timeout=0.4)) as db, db:
        db.execute("begin immediate")
        ensure_ledger(db)
        if db.execute("select 1 from calls where id=?", (req,)).fetchone():
            return None
        if not within_budget(db, site, day):
            return None
        db.execute("insert into calls(id,day,outcome,site) values(?,?,'reserved',?)", (req, day, site))
    return req


def complete(req, outcome, usage=None):
    usage = usage if isinstance(usage, dict) else {}
    a, b = (usage.get(k) for k in ("prompt_tokens", "completion_tokens"))
    with closing(sqlite3.connect(LEDGER, timeout=0.4)) as db, db:
        db.execute(
            "update calls set outcome=?,input=?,output=? where id=?",
            (outcome, a if type(a) is int else None, b if type(b) is int else None, req),
        )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _read_api_key() -> str:
    env_key = os.getenv("CLOUD_VLM_API_KEY", "").strip()
    if env_key:
        return env_key
    if ENV.is_file():
        for line in ENV.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("CLOUD_VLM_API_KEY="):
                return line.partition("=")[2].strip().strip('"').strip("'")
    return ""


def render_request(imgs):
    text = (
        "两张图来自同一段门口短视频。仅描述可见线索，不识别身份，不用脸、年龄或性别。"
        "两帧均清楚只有一人且至少两个衣着或随身物特征一致、没有明显不同：回答 consistent。"
        "有清晰的人，但衣着不够确定或多人：回答 present。没有清晰的人：回答 uncertain。只输出一个英文标签。"
    )
    content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(x).decode()}} for x in imgs]
    content.append({"type": "text", "text": text})
    return {"model": MODEL, "messages": [{"role": "user", "content": content}], "max_tokens": 32, "temperature": 0, "stream": False}


def two_frames(path):
    out = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-threads", "1",
            "-i", str(path), "-t", "7", "-an", "-vf",
            "fps=1/3,crop=iw*0.9:ih*0.9,scale=448:448:force_original_aspect_ratio=decrease",
            "-filter_threads", "1", "-threads", "1", "-vcodec", "mjpeg", "-q:v", "5", "-frames:v", "2",
            "-f", "image2pipe", "pipe:1",
        ],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2.5, check=True,
    ).stdout
    imgs = re.findall(b"\xff\xd8.*?\xff\xd9", out, re.S)
    return imgs if len(imgs) == 2 and imgs[0] != imgs[1] and all(200 <= len(x) <= 100000 for x in imgs) else []


def paid_result(site, row, key, now=None, opener=None):
    now = dt.datetime.now(TZ).timestamp() if now is None else now
    if not FLAG.is_file() or site not in SITES or not key or not row:
        return "skipped"
    req = None
    try:
        clip = (DATA / row["clip_path"]).resolve()
        if not clip.is_relative_to((DATA / "clips").resolve()) or clip.suffix.lower() != ".mp4" or not clip.is_file():
            return "skipped"
        secret = _read_api_key()
        if not secret:
            return "skipped"
        imgs = two_frames(clip)
        if not imgs:
            return "skipped"
        req = reserve(site, key, now)
        if not req:
            return "skipped"
        request = urllib.request.Request(
            API_URL,
            data=json.dumps(render_request(imgs)).encode(),
            headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"},
            method="POST",
        )
        opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=4.5) as response:
            result = json.loads(response.read(65536))
        answer = result["choices"][0]["message"]["content"].strip().lower()
        if result.get("model") != MODEL or answer not in ("present", "consistent", "uncertain"):
            answer = "uncertain"
        complete(req, answer, result.get("usage"))
        return answer
    except (OSError, ValueError, KeyError, AttributeError, TypeError, IndexError, sqlite3.Error, subprocess.SubprocessError):
        if req:
            try:
                complete(req, "failed")
            except sqlite3.Error:
                pass
        return "failed"
