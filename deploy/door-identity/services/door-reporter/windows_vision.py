"""Client for the optional on-demand local GPU vision host."""
import base64
import concurrent.futures
import json
import os
import re
import threading
import time
import urllib.request

from cloud_vlm import DATA, NoRedirect

ROOT = DATA / "door-local-ipc"
FLAG = ROOT / "windows-vision-v1"
KEY = ROOT / "windows-vision.key"
URL = os.getenv("WIN_VISION_URL", "").strip()
LOCAL_MODEL = os.getenv("LOCAL_VLM_MODEL", "Qwen4-35B-A3B").strip()
SITES = tuple(s.strip() for s in os.getenv("ENABLED_SITES", "Site-A,Site-B").split(",") if s.strip())

POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="win-door-warm")
LOCK = threading.Lock()
SLOT = threading.Lock()
warm_result = 0.0
warm_attempt = 0.0


def _read_key() -> str:
    env_key = os.getenv("VISION_API_KEY", "").strip()
    if env_key:
        return env_key
    if KEY.is_file():
        return KEY.read_text(encoding="ascii").strip()
    return ""


def enabled():
    if not URL:
        return False
    if os.getenv("WIN_VISION_ENABLED", "").strip().lower() in ("1", "true", "yes"):
        return bool(_read_key())
    return FLAG.is_file() and bool(_read_key())


def request(path, data, timeout):
    key = _read_key()
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("VISION_API_KEY must be 64 lowercase hex characters")
    req = urllib.request.Request(
        URL + path,
        data=data,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=timeout)


def _warm():
    global warm_result
    try:
        if enabled():
            with request("/warm", b"", 2.1) as resp:
                if resp.status == 202:
                    with LOCK:
                        warm_result = time.monotonic()
    except (OSError, ValueError):
        pass
    finally:
        SLOT.release()


def prewarm(site):
    global warm_attempt
    if site not in SITES or not enabled():
        return
    now = time.monotonic()
    with LOCK:
        if warm_attempt and now - warm_attempt < 10:
            return
        if not SLOT.acquire(blocking=False):
            return
        warm_attempt = now
    try:
        POOL.submit(_warm)
    except RuntimeError:
        SLOT.release()


def ready_to_try():
    return enabled() and bool(warm_result) and time.monotonic() - warm_result < 119


def attempt(frames):
    if not ready_to_try():
        return None
    raw = json.dumps([base64.b64encode(jpg).decode("ascii") for jpg in frames]).encode()
    try:
        with request("/caption", raw, 4.4) as resp:
            obj = json.loads(resp.read(4096))
            if obj.get("model") != LOCAL_MODEL:
                return None
            val = obj.get("answer")
        return val if isinstance(val, str) else None
    except (OSError, ValueError, AttributeError):
        return None
