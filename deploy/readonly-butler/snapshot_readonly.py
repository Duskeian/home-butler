"""One-shot metadata exporter. Runs in the existing source container; emits only one JSON object."""
import datetime as dt
import json
import re
import sqlite3
import sys
import time
import urllib.request
from contextlib import closing
from pathlib import Path

TZ = dt.timezone(dt.timedelta(hours=8))
SITES = {"site_a": "主宅", "site_b": "副宅"}
PROBES = {"door_ha": "门禁服务／HA监听", "contact_site_b": "副宅门磁状态", "hik401": "海康401取帧"}


def connect(path):
    return closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=3))


def services():
    with connect("/workspace/household-monitor/household-ops.sqlite3") as db:
        row = db.execute("SELECT value FROM state WHERE name=?", ("probe",)).fetchone()
    data = json.loads(row[0])
    return {"observed_at": data["checked"], "checks": {
        key: {"ok": data["checks"].get(label), "last_ok": data.get("last_ok", {}).get(label)}
        for key, label in PROBES.items()
    }}


def backup():
    # This is the status page already available on the private overlay, not the authenticated ingest endpoint.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://100.64.0.10:18740/", timeout=5) as response:
        body = response.read(65536).decode("utf-8")
    match = re.search(r"加密备份｜(已收到|逾期未收到) · 最近收到 (暂无|\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)</li>", body)
    checked = re.search(r"更新时间｜(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)（北京时间）", body)
    if not (match and checked):
        return {}
    def epoch(value):
        return int(dt.datetime.fromisoformat(value).replace(tzinfo=TZ).timestamp())
    return {"observed_at": epoch(checked[1]), "receipt_verified": True,
            "latest_received_at": None if match[2] == "暂无" else epoch(match[2])}


def door():
    now = int(time.time())
    data = Path("/app/data")
    clips = (data / "clips").resolve()
    sites = {}
    with connect(str(data / "events.db")) as db:
        for key, site in SITES.items():
            row = db.execute(
                "SELECT id,opened_at,status,clip_path FROM events WHERE site=? AND opened_at>=? ORDER BY opened_at DESC,id DESC LIMIT 1",
                (site, now-86400)).fetchone()
            if not row:
                continue
            number, event_at, status, clip = row
            if type(event_at) is not int or event_at > now:
                continue
            def observed(result):
                return {"status": result, "at": now, "basis": "observed"}
            stages = {"event": {"status": "ok", "at": event_at}}
            dest = (data / clip).resolve() if isinstance(clip, str) and clip else None
            if dest and dest.is_relative_to(clips) and dest.is_file() and dest.stat().st_size > 0:
                stages["recording"] = observed("ok")
            elif status == "no_video":
                stages["recording"] = observed("failed")
            for ids, state, has_receipt in db.execute(
                "SELECT event_ids,state,length(coalesce(message_id,''))>0 FROM door_push WHERE site=? AND opened_at>=? ORDER BY opened_at DESC LIMIT 500",
                (site, now-90000)):
                try:
                    same = number in json.loads(ids)
                except (ValueError, TypeError):
                    continue
                if same and state == "sent" and has_receipt:
                    stages["notification"] = observed("ok")
                    break
                if same and state == "failed" and "notification" not in stages:
                    stages["notification"] = observed("failed")
            sites[key] = {"event_number": number, "event_at": event_at, "stages": stages}
    return {"observed_at": now, "sites": sites}


def inbox():
    now = dt.datetime.now(TZ)
    today = now.date()
    cutoff = today + dt.timedelta(days=3)
    with connect("/data/.reminders.sqlite3") as db:
        overdue, due = db.execute("SELECT "
            "count(CASE WHEN date(due) < ? THEN 1 END), "
            "count(CASE WHEN date(due) BETWEEN ? AND ? THEN 1 END) "
            "FROM reminders WHERE done=0", (today.isoformat(), today.isoformat(), cutoff.isoformat())).fetchone()
    return {"observed_at": int(now.timestamp()), "overdue": overdue, "due_soon": due}


if __name__ == "__main__":
    functions = dict(services=services, backup=backup, door=door, inbox=inbox)
    source = sys.argv[1]
    try:
        print(json.dumps(functions[source](), ensure_ascii=True))
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, AttributeError):
        print("{}")
