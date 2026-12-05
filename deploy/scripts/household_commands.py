import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody, ReplyMessageRequest, ReplyMessageRequestBody

LOCAL = Path("/workspace")
DOOR = LOCAL / "door-monitor/data"
GAS = LOCAL / "gas-balance"
TZ = timezone(timedelta(hours=8))
DEVICES = {
    "次卧吸顶灯": "light.lemesh_cn_2080230097_wy0d02_s_2_light",
    "次卧台灯": "light.philips_cn_71433225_sread1_s_2_light",
    "工作室空调": "climate.lumi_cn_333627811_mcn02",
}
HELP = """智能管家指令
• 副宅今天谁进出了
• 主宅今天谁进出了
• 刚才谁敲门 / 副宅刚才谁敲门
• 燃气还能用几天
• 待办：12月10日 交物业费
• 开／关次卧吸顶灯、次卧台灯、工作室空调
• 重启门禁（确认后执行）
门禁截图用「副宅今日截图」或「主宅最近截图」按需查看。"""
PENDING = {}
LOCK = threading.Lock()
HA_ACTION = """
import json,runpy,sys,urllib.request
m=runpy.run_path('/app/app.py')
action,entity=sys.argv[1:]
base=m['HA_URL'].split('/api/',1)[0].replace('wss://','https://',1).replace('ws://','http://',1)
headers={'Authorization':'Bearer '+m['HA_TOKEN'],'Content-Type':'application/json'}
def get_state():
    req=urllib.request.Request(base+'/api/states/'+entity,headers=headers)
    with urllib.request.urlopen(req,timeout=4) as res: return json.load(res)['state']
before=get_state()
if before in ('unknown','unavailable'):
    raise SystemExit('device unavailable')
if action != 'status':
    service='turn_on' if action=='on' else 'turn_off'
    req=urllib.request.Request(base+'/api/services/'+entity.split('.')[0]+'/'+service,
                               json.dumps({'entity_id':entity}).encode(),headers)
    with urllib.request.urlopen(req,timeout=8) as res: res.read()
print(json.dumps({'before':before,'after':get_state()}))
"""


def event_rows(site, start):
    from contextlib import closing
    with closing(sqlite3.connect(DOOR.joinpath("events.db").as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            """SELECT id,opened_at,status,people_count,direction,identity,thumb_path,door_name
               FROM events WHERE site=? AND opened_at>=? ORDER BY opened_at DESC,id
               LIMIT 1000""", (site, start))]


def show_door(site, today):
    now = datetime.now(TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() if today else now.timestamp() - 7200
    groups = {}
    for row in event_rows(site, start):
        groups.setdefault(row["opened_at"], []).append(row)
    lines = [f"{site}｜{'今天门禁记录' if today else '最近一次门禁记录（近两小时）'}"]
    image = None
    for ts, group in list(groups.items())[:15 if today else 1]:
        people = [row for row in group if row["status"] == "done" and (row["people_count"] or 0) > 0]
        dirs = "、".join(dict.fromkeys(row["direction"] for row in people if row["direction"])) or "方向未确认"
        if people:
            if site == "副宅":
                # Individual camera labels are provisional. Batch identity is not stored in the events table.
                names = "、".join(dict.fromkeys(row["identity"] for row in people if (row["identity"] or "").startswith("家人：")))
                label = f"单镜头候选 {names}，跨镜头核对结果未入库" if names else "身份无法确认"
            else:
                label = "、".join(dict.fromkeys(row["identity"] for row in people if row["identity"])) or "身份无法确认"
            count = max(row["people_count"] for row in people)
            result = f"{dirs} · 单路最多 {count} 人 · {label}"
        else:
            result = "没有已识别的人员" if any(row["status"] == "done" for row in group) else "录像或分析未完成"
        lines.append(f"{datetime.fromtimestamp(ts,TZ):%H:%M:%S} · {result}")
        if image is None:
            for row in (people or group):
                if row["thumb_path"]:
                    file = (DOOR / row["thumb_path"]).resolve()
                    if file.is_relative_to(DOOR) and file.is_file():
                        image = file
                        break
    if not groups:
        lines.append("这个时间范围没有门磁记录。门磁记录只能反映开门，无法确认敲门但未开门的情况。")
    elif not today:
        lines.append("以上是门磁记录，敲门但未开门可能没有记录。")
    elif len(groups) > 15:
        lines.append(f"共 {len(groups)} 次门磁记录，显示最近 15 次。")
    return "\n".join(lines), image


def gas_status():
    env = os.environ.copy()
    for var, container, script in (("GAS_WEATHER_JSON", "feishu-notify", "gas_weather.py"),
                                    ("GAS_INDOOR_JSON", "homeassistant", "gas_indoor.py")):
        try:
            data = subprocess.check_output(["docker", "exec", "-i", container, "python3", "-"],
                                           input=(GAS / script).read_bytes(), timeout=14)
            env[var] = data.decode()
        except (OSError, subprocess.SubprocessError):
            env[var] = "{}"
    return subprocess.check_output([sys.executable, str(GAS / "estimate.py"), "status"],
                                   env=env, text=True, timeout=12).strip()


def control(action, name):
    raw = subprocess.check_output(["docker", "exec", "door-monitor", "python3", "-c", HA_ACTION,
                                   action, DEVICES[name]], timeout=20)
    states = json.loads(raw)
    after = states["after"]
    confirmed = (after == "on" if name.endswith("灯") else after not in ("off","unavailable","unknown")) if action == "on" else after == "off"
    if confirmed:
        return f"{name}已{'开启' if action == 'on' else '关闭'}，Home Assistant 已回报状态。"
    return f"{name}指令已提交，当前状态为 {after}，请稍后核对设备。"


def restart():
    with sqlite3.connect(DOOR.joinpath("events.db").as_uri()+"?mode=ro", uri=True,timeout=3) as db:
        active = db.execute("SELECT count(*) FROM events WHERE status IN ('waiting_video','processing') AND opened_at>?",
                            (time.time()-600,)).fetchone()[0]
    if active:
        return f"现在还有 {active} 路门禁任务在处理，请稍后重新发起。"
    subprocess.run(["docker","restart","door-monitor"],check=True,timeout=35,stdout=subprocess.DEVNULL)
    for _ in range(10):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8095/api/events?limit=1",timeout=2) as response:
                if json.load(response).get("ha_connected"):
                    return "门禁已重启，事件接口正常，Home Assistant 已重新连接。"
        except (OSError,ValueError):
            pass
        time.sleep(1)
    return "门禁容器已重启，暂未确认 Home Assistant 重新连接。"


def reply_image(client, message_id, path):
    with path.open("rb") as image:
        req = CreateImageRequest.builder().request_body(
            CreateImageRequestBody.builder().image_type("message").image(image).build()).build()
        res = client.im.v1.image.create(req)
    if not res.success():
        print(f"[household] image upload failed: {res.code}", flush=True)
        return False
    req = ReplyMessageRequest.builder().message_id(message_id).request_body(
        ReplyMessageRequestBody.builder().msg_type("image").content(
            json.dumps({"image_key":res.data.image_key})).build()).build()
    reply = client.im.v1.message.reply(req)
    return reply.success()


def create_reminder(command, message_id):
    text = re.sub(r"^待办[：:]\s*", "", command).strip()
    match = re.fullmatch(r"(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}月\d{1,2}日|今天|明天|后天)(?!\d)\s*(\S.*)", text)
    if not match:
        return "请把日期放在事项前面。例：待办：12月10日 交物业费；跨年请写 2027-01-05。"
    raw, title = match.groups()
    title = title.strip()
    today = datetime.now(TZ).date()
    try:
        if raw in ("今天","明天","后天"):
            date = today + timedelta(days=("今天","明天","后天").index(raw))
        elif "月" in raw:
            month, day = map(int,raw[:-1].split("月"))
            date = today.replace(month=month,day=day)
            if date < today:
                return "这个月日今年已过去，请写上完整年份，确认到期日期。"
        else:
            year, month, day = map(int,raw.split("-"))
            date = today.replace(year=year,month=month,day=day)
    except ValueError:
        return "日期无效。请按 年-月-日 填写。"
    if not 1 <= len(title) <= 150:
        return "事项请填写 1 到 150 个字。"
    req = urllib.request.Request("http://127.0.0.1:8090/api/reminders",
        json.dumps({"title":title,"due":date.isoformat(),"source_id":message_id}).encode(),
        {"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=8) as response:
        item=json.load(response)
    if not item.get("ok"):
        raise RuntimeError("reminder save failed")
    return f"已记入 AI Inbox：{item.get('due',date.isoformat())} · {item.get('title',title)}"


def matches(command):
    return bool(
        command in ("智能管家","/home")
        or command.startswith(("待办：","待办:"))
        or re.search(r"燃气.*(还能|剩余|余量|几天|多久)",command)
        or re.fullmatch(r"(副宅|主宅)?(今天(谁进出了?|门禁)|刚才谁敲门|最近门禁|今日截图|最近截图)",command)
        or re.fullmatch(r"(?:帮我|家里)?(?:打开|关闭|开|关).*(?:灯|空调)",command)
        or command.startswith(("重启门禁","确认重启门禁"))
    )


def dispatch(command, chat_id, message_id=None):
    if command.startswith(("待办：","待办:")):
        return create_reminder(command, message_id),None
    if command in ("智能管家","/home"):
        return HELP,None
    if re.search(r"燃气.*(还能|剩余|余量|几天|多久)",command):
        return gas_status(),None
    match = re.fullmatch(r"(副宅|主宅)?(今天(谁进出了?|门禁)|刚才谁敲门|最近门禁|今日截图|最近截图)",command)
    if match:
        site, query, _ = match.groups()
        summary, photo = show_door(site or "主宅", query.startswith(("今天","今日")))
        return summary,photo if query.endswith("截图") else None
    if command == "重启门禁":
        with LOCK:
            code = str(secrets.randbelow(900000)+100000)
            PENDING[chat_id] = (code,time.monotonic()+120)
        return f"确认重启门禁请在两分钟内回复：确认重启门禁 {code}",None
    if command.startswith("确认重启门禁"):
        with LOCK:
            pending = PENDING.get(chat_id)
            if pending is None or pending[1] < time.monotonic() or command != f"确认重启门禁 {pending[0]}":
                return "确认码无效或已过期，请重新发送「重启门禁」。",None
            del PENDING[chat_id]
        return restart(),None
    if command.startswith("重启门禁"):
        return "请发送「重启门禁」，再根据提示确认。",None
    match = re.fullmatch(r"(?:打开|关闭|开|关)(主宅)?(.+)",command)
    if match and match[2] in DEVICES:
        return control("on" if command.startswith("开") or command.startswith("打开") else "off",match[2]),None
    return "请指定已接入的设备：次卧吸顶灯、次卧台灯或工作室空调。",None
