import hmac
import json
import os
import threading
import time
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import lark_oapi as lark
from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

TZ = timezone(timedelta(hours=8))
COMMANDS = {
    "家里怎么样": "all",
    "家里状态": "all",
    "家里哪里坏了": "fault",
    "故障查询": "fault",
    "智能管家状态": "all",
    "燃气还能用几天": "gas",
    "副宅在线吗": "door",
}


def stamp(value):
    return datetime.fromtimestamp(value,TZ).strftime("%m-%d %H:%M") if value else "暂无"


def format_fault(data, now):
    snap = data.get("snapshot") or {}
    last = data.get("site_a_last")
    node = data.get("site_b_probe") or {}
    yjy_ok = bool(last and 0 <= now-last < 300 and not data.get("site_a_offline"))
    node_fresh = bool(node.get("at") and 0 <= now-node["at"] < 180)
    node_state = ("通过" if node.get("ok") else "失败") if node_fresh else "无近期结果"
    at = snap.get("at")
    fresh = bool(at and 0 <= now-at < 900 and yjy_ok)
    lines = [
        "智能管家｜故障查询",
        f"主宅 → 云端节点心跳：{'在线' if yjy_ok else '失联或无近期数据'} · {stamp(last)}",
        f"云端节点 → 副宅路由：{node_state} · {stamp(node.get('at'))}",
    ]
    if at:
        lines.append(f"家庭探活快照：{stamp(at)}" + ("" if fresh else "（历史状态，已过期）"))
    else:
        lines.append("家庭探活快照：暂无")
    labels = (("door_ha", "门禁服务／HA监听"), ("contact_site_b", "副宅门磁"), ("hik401", "海康401取帧"))
    checks = snap.get("probe_checks") or {}
    for key, label in labels:
        check = checks.get(key)
        if not check:
            lines.append(f"{label}：暂无分项数据")
            continue
        state = "通过" if check["ok"] else "未通过"
        lines.append(f"{label}：{state} · 上次通过 {stamp(check.get('last_ok'))}")
    if not checks and snap.get("probe") is not None:
        lines.append("门禁旧版总探活：" + ("通过" if snap["probe"] else "未通过"))
    return "\n".join(lines)


def format_status(data, topic, now):
    if topic == "fault":
        return format_fault(data, now)
    snap = data.get("snapshot") or {}
    last = data.get("site_a_last")
    offline = not last or now-last >= 300 or data.get("site_a_offline")
    lines = ["智能管家｜云端节点端",
             f"主宅连接：{'失联或尚未收到心跳' if offline else '在线'} · 最后心跳 {stamp(last)}"]
    if not snap:
        lines.append("还没有家庭快照。")
    else:
        age = max(0, int((now-snap["at"])/60))
        lines.append(f"家庭快照：{stamp(snap['at'])}（{age} 分钟前{'，已过期' if offline or age>=15 else ''}）")
    if topic in ("gas","all"):
        gas=snap.get("gas",{})
        balance=gas.get("balance")
        days=gas.get("days")
        text=f"估计可用 {days:g} 天" if days is not None else "暂无估算"
        if balance is not None:
            text+=f"；最后实测余额 {balance:g} m³"
        if gas.get("reading"):
            text+=f"；最近实测 {gas['reading']}"
        lines.append("燃气："+text)
    if topic in ("door","all"):
        node=data.get("site_b_probe") or {}
        node_status=("通过" if node["ok"] else "失败") if node.get("at") and now-node["at"]<180 else "暂无近期结果"
        lines.append(f"副宅路由云端探测：{node_status} · {stamp(node.get('at'))}")
        if snap.get("probe") is not None:
            lines.append("副宅门禁上次业务探活："+("通过" if snap["probe"] else "异常"))
        for site in ("主宅","副宅"):
            issue=snap.get("anomalies",{}).get(site)
            if issue:
                lines.append(f"{site}最近门禁异常：{issue['reason']} · {stamp(issue['at'])}")
    return "\n".join(lines)


def read_snapshot(cfg):
    req=urllib.request.Request("http://"+cfg["bind"]+":"+str(cfg.get("port",18740))+"/snapshot",
                               headers={"Authorization":"Bearer "+cfg["ingest"]})
    with urllib.request.urlopen(req,timeout=5) as res:
        return json.load(res)


def main():
    config=json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"])/"config.json").read_text())
    bot=config["feishu"]
    allowed=bot["target"]
    if not allowed.startswith("ou_"):
        raise ValueError("private Feishu sender not configured")
    client=lark.Client.builder().app_id(bot["app_id"]).app_secret(bot["app_secret"]).build()
    seen=OrderedDict()
    lock=threading.Lock()
    worker=ThreadPoolExecutor(max_workers=2)

    def reply(mid,topic):
        try:
            text=format_status(read_snapshot(config),topic,time.time())
        except (OSError,ValueError,KeyError):
            text="云端节点端暂时读不到家庭快照。"
        try:
            body=ReplyMessageRequestBody.builder().msg_type("text").content(json.dumps({"text":text},ensure_ascii=False)).build()
            req=ReplyMessageRequest.builder().request_body(body).message_id(mid).build()
            res=client.im.v1.message.reply(req)
            print(f"[cloud-feishu] reply {'accepted' if res.success() else 'rejected'} code={res.code}",flush=True)
        except Exception as exc:
            print(f"[cloud-feishu] reply failed: {type(exc).__name__}",flush=True)

    def receive(data):
        evt=data.event
        msg=evt.message
        sender=evt.sender.sender_id if evt.sender else None
        if not sender or not hmac.compare_digest(sender.open_id or "",allowed):
            return
        if not msg or msg.chat_type!="p2p" or msg.message_type!="text":
            return
        try:
            text=json.loads(msg.content or "{}").get("text","").strip().rstrip("？?！!。")
        except (ValueError,AttributeError):
            return
        topic=COMMANDS.get(text)
        if not topic or not msg.message_id:
            return
        with lock:
            if msg.message_id in seen:
                return
            seen[msg.message_id]=None
            if len(seen)>256:
                seen.popitem(last=False)
        worker.submit(reply,msg.message_id,topic)

    handler=lark.EventDispatcherHandler.builder("","").register_p2_im_message_receive_v1(receive).build()
    print("[cloud-feishu] starting read-only listener",flush=True)
    lark.ws.Client(bot["app_id"],bot["app_secret"],event_handler=handler,log_level=lark.LogLevel.WARNING).start()


if __name__=="__main__":
    main()
