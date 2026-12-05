"""Collect ASUS syslog on the private LAN and summarize router security events."""
import argparse
import collections
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import socket
import sqlite3
import time


TZ = timezone(timedelta(hours=8))
SOURCES = {"192.168.1.1": "主宅", "10.10.0.1": "副宅"}
SOURCE_ALIASES = {"100.64.0.12": "10.10.0.1"}
RULES = {
    "登录失败": re.compile(r"(?:login|auth(?:entication)?|password).{0,60}(?:fail|invalid|incorrect|denied)|(?:failed|invalid).{0,50}(?:login|password)", re.I),
    "管理登录": re.compile(r"(?:admin|httpd|sshd|dropbear).{0,60}(?:logged in|login success|auth succeeded|accepted (?:password|publickey))|successful (?:admin )?login", re.I),
    "端口映射变更": re.compile(r"(?:add|remove|delete|create).{0,45}(?:port.?mapping|port.?forward|upnp redirect)|(?:port.?mapping|port.?forward).{0,40}(?:added|removed|deleted|changed)", re.I),
    "路由器启动": re.compile(r"Linux version |system boot completed|router reboot(?:ing|ed)", re.I),
    "WAN 断开": re.compile(r"\bwan\b.{0,50}(?:link down|disconnected|connection lost)", re.I),
}


def open_database(path):
    db = sqlite3.connect(path, timeout=5)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS event (
            received INTEGER NOT NULL, source TEXT NOT NULL, message TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS event_received ON event(received);
        CREATE TABLE IF NOT EXISTS sender (
            source TEXT PRIMARY KEY, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS delivery (
            day TEXT PRIMARY KEY, sent INTEGER NOT NULL
        );
    """)
    return db


def classify(message):
    return [label for label, pattern in RULES.items() if pattern.search(message)]


def collect(db, bind, port):
    counts = collections.Counter()
    minute = -1
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind((bind, port))
        print(f"receiving UDP at {bind}:{port}", flush=True)
        while True:
            data, (source, _) = server.recvfrom(2049)
            source = SOURCE_ALIASES.get(source, source)
            if source not in SOURCES or not data or len(data) > 2048:
                continue
            now = int(time.time())
            if now // 60 != minute:
                counts.clear()
                minute = now // 60
            counts[source] += 1
            if counts[source] > 120:
                continue
            message = data.decode("utf-8", errors="replace").translate(
                {code: " " for code in range(32)}
            ).strip()
            if not message or "random key value:" in message.lower():
                continue
            with db:
                db.execute("INSERT INTO event VALUES (?,?,?)", (now, source, message))
                db.execute(
                    "INSERT INTO sender VALUES (?,?,?) ON CONFLICT(source) "
                    "DO UPDATE SET last_seen=excluded.last_seen", (source, now, now)
                )


def summarize(db, now):
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = int((today - timedelta(days=1)).timestamp())
    end = int(today.timestamp())
    report = {"day": (today - timedelta(days=1)).date().isoformat(), "sites": {}}
    notices = []
    for source, name in SOURCES.items():
        sender = db.execute("SELECT first_seen,last_seen FROM sender WHERE source=?", (source,)).fetchone()
        counts = collections.Counter()
        total = 0
        query = db.execute("SELECT message FROM event WHERE source=? AND received>=? AND received<?",
                           (source, start, end))
        for (message,) in query:
            counts.update(classify(message))
            total += 1
        status = "未接入" if not sender else "已接入"
        if sender and (now.timestamp() - sender[1]) > 36 * 3600:
            status = "超过36小时无新日志"
        report["sites"][name] = {"status": status, "records": total, "events": dict(counts)}
        signals = []
        for label, minimum in (("登录失败", 5), ("管理登录", 1), ("端口映射变更", 1),
                               ("路由器启动", 1), ("WAN 断开", 3)):
            if counts[label] >= minimum:
                signals.append(f"{label} {counts[label]} 条")
        if status == "超过36小时无新日志":
            signals.append(status)
        if signals:
            notices.append(name + "：" + "、".join(signals))
    return report, notices


def daily(db, send):
    now = datetime.now(TZ)
    report, notices = summarize(db, now)
    from router_device_inventory import review
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    inventory, device_notices = review(db, int((today - timedelta(days=1)).timestamp()), int(today.timestamp()))
    report["device_inventory"] = inventory
    notices.extend(device_notices)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    if not send:
        return
    with db:
        db.execute("DELETE FROM event WHERE received < ?", (int(now.timestamp()) - 14 * 86400,))
        db.execute("DELETE FROM delivery WHERE day < ?", ((now.date() - timedelta(days=30)).isoformat(),))
    key = report["day"]
    if not notices or db.execute("SELECT 1 FROM delivery WHERE day=?", (key,)).fetchone():
        return
    from household_ops import alert
    if not alert("华硕路由器安全摘要 " + key + "\n" + "\n".join(notices)):
        raise RuntimeError("router log report delivery was not accepted")
    with db:
        db.execute("INSERT INTO delivery VALUES (?,?)", (key, int(now.timestamp())))


def status(db):
    for ip, name in SOURCES.items():
        row = db.execute("SELECT last_seen FROM sender WHERE source=?", (ip,)).fetchone()
        print(name, datetime.fromtimestamp(row[0], TZ).isoformat() if row else "尚未收到")


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("mode", choices=("receive", "daily", "status"))
    cli.add_argument("--db", type=Path, required=True)
    cli.add_argument("--bind", default="192.168.1.2")
    cli.add_argument("--port", type=int, default=5514)
    cli.add_argument("--send", action="store_true")
    args = cli.parse_args()
    with closing(open_database(args.db)) as db:
        if args.mode == "receive":
            collect(db, args.bind, args.port)
        elif args.mode == "daily":
            daily(db, args.send)
        else:
            status(db)


if __name__ == "__main__":
    main()
