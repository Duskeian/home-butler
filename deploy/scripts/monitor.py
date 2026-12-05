import hashlib
import hmac
import html
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

root = Path(os.environ.get("HOUSEHOLD_STATE", "/var/lib/household-monitor"))
cfg = json.loads(Path(os.environ.get("HOUSEHOLD_CONFIG", "/etc/household-monitor/config.json")).read_text())
db = sqlite3.connect(root / "state.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (id TEXT PRIMARY KEY, message TEXT, tries INTEGER DEFAULT 0, due INTEGER, result TEXT DEFAULT 'pending');
""")
zone = ZoneInfo("Asia/Shanghai")
started = time.time()
probe_due = 0


def get(name, default=None):
    row = db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def put(name, value):
    db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (name, json.dumps(value)))


def alert(key, text):
    db.execute("INSERT OR IGNORE INTO alerts(id,message,due) VALUES (?,?,?)",
               (key, "【智能管家】" + text, int(time.time())))
    print(key, flush=True)


def post(url, payload, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request("https://open.feishu.cn/open-apis/" + url,
                                 json.dumps(payload).encode(), headers)
    with urllib.request.urlopen(req, timeout=5) as result:
        return json.load(result)


def notify():
    if not (root / "live").exists():
        return
    row = db.execute("SELECT id,message,tries FROM alerts WHERE result='pending' AND due<=? ORDER BY due LIMIT 1",
                     (int(time.time()),)).fetchone()
    if not row:
        return
    key, message, tries = row
    creds = cfg["feishu"]
    try:
        token = post("auth/v3/tenant_access_token/internal", {k: creds[k] for k in ("app_id", "app_secret")})["tenant_access_token"]
        result = post("im/v1/messages?receive_id_type=open_id",
                      {"receive_id": creds["target"], "msg_type": "text",
                       "content": json.dumps({"text": message})}, token)
        if result.get("code") != 0:
            raise ValueError("rejected")
    except Exception as exc:
        print("notify", key, type(exc).__name__, flush=True)
        db.execute("UPDATE alerts SET tries=?,due=?,result=? WHERE id=?",
                   (tries + 1, int(time.time()) + 60 * (tries + 1), "failed" if tries >= 2 else "pending", key))
    else:
        db.execute("UPDATE alerts SET result='accepted' WHERE id=?", (key,))
    db.commit()


def backup_status(wall):
    expected = wall.date()
    if (wall.hour, wall.minute) < (4, 30):
        expected -= timedelta(days=1)
    latest = get("backup_at")
    received = datetime.fromtimestamp(latest, zone).date() if latest else None
    return expected, received


def check_backup(wall, maintenance):
    if maintenance:
        return
    expected, received = backup_status(wall)
    incident = get("backup_missed")
    if received is None or received < expected:
        if not incident:
            incident = expected.isoformat()
            put("backup_missed", incident)
            alert("backup-missing-" + incident,
                  f"云端节点未收到 {incident} 的加密备份（北京时间 04:30 截止）。")
    elif incident:
        last = datetime.fromtimestamp(get("backup_at"), zone).strftime("%m-%d %H:%M")
        alert("backup-recovered-" + incident, f"加密备份已恢复，云端节点最近接收时间 {last}。")
        put("backup_missed", None)


def tick():
    global probe_due
    now = int(time.time())
    wall = datetime.fromtimestamp(now, zone)
    today = wall.date().isoformat()
    if now >= probe_due:
        probe_due = now + 60
        try:
            ok = subprocess.run(["tailscale", "ping", "--tsmp", "--c=1", "--timeout=3s", cfg["site_b"]],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        put("site_b_probe", {"at": now, "ok": ok})
        if ok:
            put("site_b_last", now)
    last = get("site_a_last", started)
    episode = get("site_a_episode")
    maintenance = (root / "maintenance").exists()
    check_backup(wall, maintenance)
    if not maintenance and not episode and now - max(last, started) >= cfg.get("offline_seconds", 300):
        put("site_a_episode", now)
        put("recovery", 0)
        alert(f"offline-{now}", "主宅旁路由到云端连接中断。")
    if not maintenance and 550 <= wall.hour * 60 + wall.minute < 570 and now - started > 120 and not get("site_a_episode") and now - last < 120:
        gas = get("gas", {})
        state = gas.get("state") if gas.get("date") == today else "missing"
        if state != "sent" and not get("gas_checked_" + today):
            delay = wall.hour * 60 + wall.minute >= 555 or state in ("send_failed", "compute_failed")
            if delay:
                put("gas_checked_" + today, True)
                reasons = {"missing": "没有收到任务运行记录", "started": "计算尚未完成",
                           "computed": "没有收到飞书发送结果", "send_failed": "飞书发送失败", "compute_failed": "计算失败"}
                alert("gas-" + today, "09:00 燃气提醒异常：" + reasons[state] + "。")
    db.commit()
    notify()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *_args):
        pass

    def respond(self, status, body=b"", media="text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self, expected):
        return hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected.encode())

    def do_GET(self):
        if self.path == "/snapshot":
            if not self.authorized("Bearer " + cfg["ingest"]):
                return self.respond(403)
            data = {"snapshot":get("household_snapshot"),"site_a_last":get("site_a_last"),
                    "site_a_offline":bool(get("site_a_episode")),"site_b_probe":get("site_b_probe")}
            return self.respond(200,json.dumps(data,ensure_ascii=False).encode(),"application/json; charset=utf-8")
        if self.path != "/":
            return self.respond(404)

        def fmt(value):
            return datetime.fromtimestamp(value, zone).strftime("%Y-%m-%d %H:%M:%S") if value else "暂无"

        expected, received = backup_status(datetime.now(zone))
        backup_label = "已收到" if received and received >= expected else "逾期未收到"
        latest = get("site_a_last")
        gas = get("gas", {})
        probe = get("site_b_probe", {})
        lines = [
            f"主宅｜{'连接中断' if get('site_a_episode') else ('已收到心跳' if latest else '等待心跳')} · {fmt(latest)}",
            f"副宅｜{'探测通过' if probe.get('ok') else '探测未通过'} · {fmt(probe.get('at'))}，最近在线 {fmt(get('site_b_last'))}",
            f"燃气提醒｜{gas.get('date', '暂无')} · " + {
                "started": "开始计算", "computed": "已计算", "sent": "飞书已接受",
                "send_failed": "飞书发送失败", "compute_failed": "计算失败"}.get(gas.get("state"), "暂无状态"),
            f"加密备份｜{backup_label} · 最近收到 {fmt(get('backup_at'))}",
            "更新时间｜" + fmt(time.time()) + "（北京时间）",
        ]
        snapshot = get("household_snapshot", {})
        if snapshot:
            age = max(0, int((time.time() - snapshot["at"]) / 60))
            label = "已过期" if age >= 15 or get("site_a_episode") else "最近上报"
            lines.append(f"家庭快照｜{label} · {fmt(snapshot['at'])}（{age} 分钟前）")
            gas = snapshot["gas"]
            days = gas.get("days")
            balance = gas.get("balance")
            gas_line = f"燃气｜预计 {days:g} 天" if days is not None else "燃气｜当前读数不足以估算天数"
            if balance is not None:
                gas_line += f" · 最后实测余额 {balance:g} m³"
            if gas.get("reading"):
                gas_line += f" · 最近实测 {gas['reading']}"
            lines.append(gas_line)
            for site in ("主宅", "副宅"):
                issue = snapshot["anomalies"].get(site)
                if issue:
                    lines.append(f"{site}最近门禁异常｜{issue['reason']} · {fmt(issue['at'])}")
            if snapshot.get("probe") is not None:
                lines.append("副宅门禁上次探活｜" + ("通过" if snapshot["probe"] else "异常"))
        lines.extend(f"{key} · {result}" for key, result in db.execute(
            "SELECT id,result FROM alerts ORDER BY rowid DESC LIMIT 8"))
        page = '<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width"><title>智能管家</title><main><h1>智能管家</h1><ul>' + "".join(
            "<li>" + html.escape(line) + "</li>" for line in lines) + "</ul></main>"
        self.respond(200, page.encode(), "text/html; charset=utf-8")

    def do_POST(self):
        if self.path not in ("/heartbeat", "/backup", "/snapshot"):
            return self.respond(404)
        if not self.authorized("Bearer " + cfg["ingest"]):
            return self.respond(403)
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            return self.respond(400)
        if not 0 <= length <= (8 * 1024**2 if self.path == "/backup" else 4096):
            return self.respond(413)
        data = self.rfile.read(length)
        if len(data) != length:
            return self.respond(400)
        now = int(time.time())
        if self.path == "/snapshot":
            try:
                value = json.loads(data)
                at = value["at"]
                if type(at) is not int or not now - 900 <= at <= now + 120:
                    raise ValueError
                old = get("household_snapshot", {})
                if old.get("at", 0) >= at:
                    return self.respond(204)
                gas = {}
                for name in ("days", "balance"):
                    n = value["gas"].get(name)
                    if type(n) in (int, float) and 0 <= n <= 100000:
                        gas[name] = n
                reading = value["gas"].get("reading")
                if isinstance(reading, str) and re.fullmatch(r"[0-9: -]{3,20}", reading):
                    gas["reading"] = reading
                anomalies = {}
                for site in ("主宅", "副宅"):
                    issue = value["anomalies"].get(site)
                    if (isinstance(issue, dict) and issue.get("reason") in ("陌生人", "缺录像", "分析异常")
                        and type(issue.get("at")) is int and 0 < issue["at"] <= now + 120):
                        anomalies[site] = {"at":issue["at"],"reason":issue["reason"]}
                probe = value.get("probe")
                supplied = value.get("probe_checks")
                checks = {}
                if isinstance(supplied, dict):
                    for name in ("door_ha", "contact_site_b", "hik401"):
                        check = supplied.get(name)
                        if not isinstance(check, dict) or type(check.get("ok")) is not bool:
                            continue
                        last_ok = check.get("last_ok")
                        checks[name] = {"ok": check["ok"], "last_ok": last_ok
                                        if type(last_ok) is int and 0 < last_ok <= at else None}
                put("household_snapshot", {"at":at,"gas":gas,"anomalies":anomalies,
                                            "probe":probe if type(probe) is bool else None,
                                            "probe_checks": checks})
            except (ValueError, TypeError, KeyError, AttributeError):
                return self.respond(400)
        elif self.path == "/backup":
            if not data or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), self.headers.get("X-Content-SHA256", "")):
                return self.respond(400)
            directory = root / "backups"
            directory.mkdir(mode=0o700, exist_ok=True)
            temporary = directory / "upload.tmp"
            temporary.write_bytes(data)
            temporary.replace(directory / (datetime.fromtimestamp(now, zone).date().isoformat() + ".der"))
            for old in sorted(directory.glob("*.der"))[:-14]:
                old.unlink()
            put("backup_at", now)
        else:
            try:
                gas = json.loads(data)
                if not isinstance(gas, dict):
                    raise ValueError
                if gas and (gas["state"] not in ("started", "computed", "sent", "send_failed", "compute_failed")
                            or gas["date"] != datetime.fromtimestamp(now, zone).date().isoformat()):
                    gas = {}
            except (ValueError, KeyError):
                return self.respond(400)
            if gas:
                prior = get("gas", {})
                if prior.get("date") != gas["date"] or prior.get("state") != "sent":
                    put("gas", gas)
            previous = get("site_a_last", 0)
            put("site_a_last", now)
            episode = get("site_a_episode")
            if episode and not (root / "maintenance").exists():
                recovery = get("recovery", 0) + 1 if 30 <= now - previous <= 120 else 1
                if now - previous >= 30:
                    put("recovery", recovery)
                    if recovery >= 2:
                        alert(f"recovered-{episode}", "主宅旁路由到云端连接已恢复。")
                        put("site_a_episode", None)
        db.commit()
        self.respond(204)


if __name__ == "__main__":
    server = HTTPServer((cfg["bind"], cfg.get("port", 18740)), Handler)
    server.timeout = 2
    while True:
        server.handle_request()
        tick()
