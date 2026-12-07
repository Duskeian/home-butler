"""Minimal Option-C entrypoint: Home Assistant WebSocket -> ffmpeg RTSP clip -> door_split_report -> Webhook."""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
for cand in (Path("/app/reporter"), HERE.parent / "services" / "door-reporter"):
    if cand.is_dir() and str(cand) not in sys.path:
        sys.path.insert(0, str(cand))

import door_split_report as dsr  # noqa: E402

DATA_DIR = Path(os.getenv("DOOR_DATA_DIR", "/app/data"))
HA_WS_URL = os.getenv("HA_WS_URL", "ws://host.docker.internal:8123/api/websocket").strip()
HA_TOKEN = os.getenv("HA_TOKEN", "").strip()
NOTIFY_WEBHOOK_URL = os.getenv("NOTIFY_WEBHOOK_URL", "").strip()
CLIP_DURATION_S = int(os.getenv("CLIP_DURATION_S", "10"))


def load_sensor_map() -> dict:
    raw = os.getenv("SENSOR_MAP_JSON", "{}").strip()
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def record_rtsp_clip(rtsp_url: str, out_path: Path, duration_s: int = CLIP_DURATION_S) -> bool:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
        "-rtsp_transport", "tcp", "-i", rtsp_url,
        "-t", str(duration_s), "-c:v", "copy", "-an", str(out_path),
    ]
    try:
        subprocess.run(
            cmd,
            check=True,
            timeout=duration_s + 15,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return out_path.is_file() and out_path.stat().st_size > 1024
    except subprocess.TimeoutExpired:
        print("[ha-trigger] ffmpeg timed out capturing RTSP stream", flush=True)
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        code = getattr(exc, "returncode", type(exc).__name__)
        print(f"[ha-trigger] ffmpeg failed ({code})", flush=True)
        return False


def post_webhook(text: str, site: str, rel: str) -> bool:
    if not NOTIFY_WEBHOOK_URL:
        print(f"[ha-trigger] (no NOTIFY_WEBHOOK_URL) {site} {rel}:\n{text}", flush=True)
        return True
    payload = json.dumps({"site": site, "clip": rel, "text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        NOTIFY_WEBHOOK_URL, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return 200 <= resp.status < 300
    except OSError as exc:
        print(f"[ha-trigger] webhook failed: {type(exc).__name__}", flush=True)
        return False


def handle_clip(rel: str, site: str, opened_at: int) -> str:
    key = f"{site}:{opened_at}:{rel}"
    description, title_tag, source = dsr.describe(rel, site, key, active=lambda: True, opened_at=opened_at)
    if description:
        label = f"{site} · {title_tag}" if title_tag else site
        body = f"[{label}]\n{description}"
        post_webhook(body, site, rel)
        return body
    print(f"[ha-trigger] {site} {rel} -> skipped/empty ({source})", flush=True)
    return ""


async def listen_ha():
    import websockets  # optional dependency for live HA mode

    sensor_map = load_sensor_map()
    if not HA_TOKEN or not sensor_map:
        raise RuntimeError("Set HA_TOKEN and SENSOR_MAP_JSON before running live HA listener.")

    while True:
        try:
            async with websockets.connect(HA_WS_URL, ping_interval=30) as ws:
                await ws.recv()  # auth_required
                await ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
                auth_res = json.loads(await ws.recv())
                if auth_res.get("type") != "auth_ok":
                    raise RuntimeError(f"HA auth failed: {auth_res}")
                await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
                print(f"[ha-trigger] Subscribed to HA WebSocket ({len(sensor_map)} sensors)", flush=True)

                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") != "event":
                        continue
                    data = msg.get("event", {}).get("data", {})
                    entity_id = data.get("entity_id", "")
                    if entity_id not in sensor_map:
                        continue
                    old_s = (data.get("old_state") or {}).get("state")
                    new_s = (data.get("new_state") or {}).get("state")
                    if old_s == "off" and new_s == "on":
                        cfg = sensor_map[entity_id]
                        site = cfg.get("site", os.getenv("DEFAULT_SITE", "Entry-North"))
                        rtsp_url = cfg.get("rtsp_url", "")
                        opened_at = int(time.time())
                        rel = f"clips/{site}_{opened_at}.mp4"
                        if rtsp_url and record_rtsp_clip(rtsp_url, DATA_DIR / rel):
                            await asyncio.to_thread(handle_clip, rel, site, opened_at)
        except Exception as exc:
            print(f"[ha-trigger] Reconnecting in 5s ({type(exc).__name__})", flush=True)
            await asyncio.sleep(5)


def main():
    parser = argparse.ArgumentParser(description="HA WebSocket + RTSP trigger example")
    parser.add_argument("--dry-run-clip", type=str, default="", help="Relative clip path under DOOR_DATA_DIR (e.g. clips/test.mp4)")
    parser.add_argument("--site", type=str, default=os.getenv("DEFAULT_SITE", "Entry-North"))
    args = parser.parse_args()
    if args.dry_run_clip:
        handle_clip(args.dry_run_clip, args.site, int(time.time()))
        return
    asyncio.run(listen_ha())


if __name__ == "__main__":
    main()
