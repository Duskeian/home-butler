import concurrent.futures
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

TZ = dt.timezone(dt.timedelta(hours=8))
ROOT = Path("/workspace")
STATE = ROOT / "household-monitor/household-ops.sqlite3"
BASE = "http://192.168.1.2"
GAS = ROOT / "gas-balance"
SITES = ("主宅", "副宅")
HA_QUERY = """
import concurrent.futures,datetime,json,runpy,subprocess,sys,urllib.request
from urllib.parse import quote,urlencode
m=runpy.run_path('/app/app.py')
base=m['HA_URL'].split('/api/',1)[0].replace('ws://','http://',1).replace('wss://','https://',1)
headers={'Authorization':'Bearer '+m['HA_TOKEN']}
wanted={cfg['site']:eid for eid,cfg in m['WATCHED_DOORS'].items()}
def get(path):
    with urllib.request.urlopen(urllib.request.Request(base+path,headers=headers),timeout=5) as r:
        return json.load(r)
if sys.argv[1]=='daily':
    items=[]
    classes={'battery','door','window','motion','opening','humidity','temperature','moisture','smoke','gas'}
    for row in get('/api/states'):
        eid=row['entity_id']
        domain=eid.split('.')[0]
        attrs=row['attributes']
        if domain not in ('lock','sensor','binary_sensor') or (
                domain!='lock' and attrs.get('device_class') not in classes and eid not in wanted.values()):
            continue
        if domain!='lock' and eid not in wanted.values() and not any(x in eid for x in ('_cn_', '_blt_')):
            continue
        quiet_mijia = domain!='lock' and eid not in wanted.values() and any(x in eid for x in ('_cn_', '_blt_'))
        items.append({'id':eid,'name':str(attrs.get('friendly_name',eid)), 'state':row['state'],
                      'class':attrs.get('device_class'),'unit':attrs.get('unit_of_measurement'),
                      'quiet_mijia':quiet_mijia})
    target=[item['id'] for item in items if item['quiet_mijia']]
    start=datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(hours=24)
    lookup={}
    if target:
        query=urlencode({'filter_entity_id':','.join(target)})
        try:
            groups=get('/api/history/period/'+quote(start.isoformat(),safe='')+'?'+query+'&minimal_response&no_attributes')
            for group in groups:
                if group and isinstance(group[0],dict) and group[0].get('entity_id') in target:
                    lookup[group[0]['entity_id']]=[{'state':x.get('state'),'at':x.get('last_changed') or x.get('last_updated')} for x in group]
        except Exception:
            print('Mijia recorder history unavailable',file=sys.stderr)
    for item in items:
        if item['quiet_mijia']:
            item['history']=lookup.get(item['id'],[])
            item['history_start']=start.isoformat()
    print(json.dumps(items,ensure_ascii=False))
else:
    def door(item):
        site,eid=item
        try:
            return site,get('/api/states/'+eid)['state'] in ('off','on')
        except Exception:
            return site,False
    def camera():
        from urllib.parse import quote
        if not all(m[k] for k in ('HIK_NVR_HOST','HIK_NVR_USER','HIK_NVR_PASS')):
            return False
        user=quote(m['HIK_NVR_USER'],safe='')
        secret=quote(m['HIK_NVR_PASS'],safe='')
        url=f"rtsp://{user}:{secret}@{m['HIK_NVR_HOST']}:{m['HIK_NVR_PORT']}/Streaming/Channels/401"
        try:
            p=subprocess.run(['ffmpeg','-nostdin','-v','error','-rtsp_transport','tcp','-i',url,
                              '-map','0:v:0','-frames:v','1','-f','image2pipe','-vcodec','mjpeg','pipe:1'],
                             stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=12)
            return p.returncode==0 and p.stdout.startswith(bytes.fromhex('ffd8'))
        except (OSError,subprocess.TimeoutExpired):
            return False
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as workers:
        cam=workers.submit(camera)
        contact=dict(workers.map(door,wanted.items()))
        print(json.dumps({'contact':contact,'hik401':cam.result()},ensure_ascii=False))
"""


def fetch(url, timeout=6):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def container_task(name, code, *args, timeout=20):
    result = subprocess.run(["docker","exec","-i",name,"python3","-",*args],
                            input=code.encode(),capture_output=True,check=True,timeout=timeout)
    return result.stdout.decode()


def alert(message):
    code = """
import sys
sys.path.insert(0,'/app')
import server
try:
    result=server.send_feishu_text(sys.argv[1])
    print(result.get('code'))
except Exception as exc:
    print(type(exc).__name__)
"""
    return container_task("feishu-notify",code,"【智能管家】"+message,timeout=24).strip()=="0"


def attempt(fn, default):
    try:
        return fn()
    except Exception as exc:
        print(f"{fn.__name__}: {type(exc).__name__}", file=sys.stderr)
        return default


def setup():
    db=sqlite3.connect(STATE,timeout=6)
    db.execute("CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return db


def read(db,key,default=None):
    row=db.execute("SELECT value FROM state WHERE name=?",(key,)).fetchone()
    return json.loads(row[0]) if row else default


def write(db,key,data):
    with db:
        db.execute("INSERT OR REPLACE INTO state VALUES (?,?)",(key,json.dumps(data,ensure_ascii=False)))


def device_transition(item):
    missing={"unavailable","unknown"}
    try:
        start=dt.datetime.fromisoformat(item["history_start"])
    except (ValueError,TypeError,KeyError):
        return None
    previous=None
    offline_since=None
    last_transition=None
    for row in item.get("history",()):
        state=row.get("state")
        try:
            at=dt.datetime.fromisoformat(row.get("at") or "")
        except (ValueError,TypeError):
            continue
        if at.utcoffset() is None or not isinstance(state,str):
            continue
        is_missing=state in missing
        if is_missing and previous is not True:
            offline_since=max(at,start)
        if at>start and previous is not None and previous!=is_missing:
            if is_missing:
                last_transition=True
            else:
                last_transition=False if offline_since and (at-offline_since).total_seconds()>=1800 else None
        previous=is_missing
    return last_transition


def classify_devices(items):
    issues=[]
    unavailable = {"unavailable", "unknown"}
    for item in items:
        name=item["name"]
        state=item["state"]
        transition=device_transition(item) if item.get("quiet_mijia") else None
        if state in unavailable:
            if not item.get("quiet_mijia") or transition is True:
                issues.append(f"{name}状态不可用")
        else:
            if transition is False:
                issues.append(f"{name}已恢复上线")
        if state not in unavailable and item["class"]=="battery":
            if item["id"].startswith("binary_sensor.") and state=="on":
                issues.append(f"{name}低电量")
            elif item["id"].startswith("sensor."):
                try:
                    level=float(state)
                except ValueError:
                    continue
                if 0 <= level <= 20:
                    issues.append(f"{name} {level:g}%")
    return list(dict.fromkeys(issues))


def inbox_due(now):
    data=fetch(BASE+":8090/api/reminders")
    today=now.date()
    cutoff=(today+dt.timedelta(days=3)).isoformat()
    open_items=[item for item in data["reminders"] if item["due"]<=cutoff]
    return len(open_items),sum(item["due"]<today.isoformat() for item in open_items)


def daily(db,now,dry):
    day=now.date().isoformat()
    if not dry and read(db,"daily_sent")==day:
        return
    ha=attempt(lambda:json.loads(container_task("door-monitor",HA_QUERY,"daily")),None)
    due=attempt(lambda:inbox_due(now),None)
    text=[]
    if ha is None:
        text.append("门锁／传感器巡检未能读取 Home Assistant 状态。")
    else:
        problems=classify_devices(ha)
        if problems:
            text.append(f"门锁／传感器有 {len(problems)} 项异常或状态变化："+"、".join(problems[:12]))
    if due is None:
        text.append("AI Inbox 到期检查暂不可用。")
    elif due[0]:
        text.append(f"AI Inbox 有 {due[0]} 项三天内到期或已逾期的待办，其中 {due[1]} 项逾期。")
    if dry:
        return {"device_count":len(ha) if ha is not None else None,"issue_count": len(problems) if ha is not None else None,
                "reminder_counts":due,"would_notify":bool(text)}
    if text and not alert("18:00 家庭晚报\n"+"\n".join(text)):
        raise RuntimeError("Feishu daily report failed")
    write(db,"daily_sent",day)


def weather():
    lat=os.environ.get("WEATHER_LAT","39.90")
    lon=os.environ.get("WEATHER_LON","116.40")
    url=(f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
         "&current=temperature_2m,relative_humidity_2m&timezone=Asia%2FShanghai")
    data=fetch(url,7)["current"]
    return {"temp":data["temperature_2m"],"humi":data["relative_humidity_2m"]}


def gas():
    env=os.environ.copy()
    for var,container,name in (("GAS_WEATHER_JSON","feishu-notify","gas_weather.py"),
                                ("GAS_INDOOR_JSON","homeassistant","gas_indoor.py")):
        env[var]=attempt(lambda:container_task(container,(GAS/name).read_text(),timeout=12),"{}")
    text=subprocess.check_output([sys.executable,str(GAS/"estimate.py"),"status"],
                                 env=env,text=True,timeout=12)
    conservative=re.search(r"按降温情景保守估算：余 ([0-9.]+) 天",text)
    baseline=re.search(r"估算还可用 ([0-9.]+) 天",text)
    result=conservative or baseline
    sample=re.search(r"最近实测 ([^，]+)",text)
    balance=re.search(r"最近实测余额 ([0-9.]+) m³",text)
    return {"balance":float(balance[1]) if balance else None, "days":float(result[1]) if result else None,
            "basis":"降温情景" if conservative else "近段日耗","reading":sample[1] if sample else None}


def door_anomalies():
    data={site:None for site in SITES}
    cutoff=int(time.time())-86400
    path=ROOT/"door-monitor/data/events.db"
    with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=3) as db:
        for site in SITES:
            row=db.execute(
                """SELECT opened_at,status,identity FROM events WHERE site=? AND opened_at>=? AND
                   (status IN ('error','no_video') OR identity LIKE '%陌生%')
                   ORDER BY opened_at DESC,id DESC LIMIT 1""",(site,cutoff)).fetchone()
            if row:
                reason="陌生人" if "陌生" in (row[2] or "") else ("缺录像" if row[1]=="no_video" else "分析异常")
                if reason!="陌生人" and db.execute(
                    "SELECT 1 FROM events WHERE site=? AND opened_at>? AND status='done' LIMIT 1",
                    (site,row[0])).fetchone():
                    continue
                data[site]={"at":row[0],"reason":reason}
    return data


def update_probe(db,now,ha,door_http,dry):
    checks={"门禁服务／HA监听": door_http is True,
            "副宅门磁状态": bool(ha.get("contact",{}).get("副宅")),
            "海康401取帧": ha.get("hik401") is True}
    bad=[name for name,ok in checks.items() if not ok]
    if dry:
        return {"ok":not bad,"checks":checks,"checked":int(now.timestamp())}
    previous=read(db,"probe",{})
    checked = int(now.timestamp())
    last_ok = dict(previous.get("last_ok", {}))
    for label, ok in checks.items():
        if ok:
            last_ok[label] = checked
        elif label not in last_ok and previous.get("checks", {}).get(label) is True:
            last_ok[label] = previous.get("checked")
    streak=int(previous.get("streak",0))+1 if bad else 0
    notified=bool(previous.get("notified",False))
    good=int(previous.get("good",0))+1 if not bad else 0
    if streak>=3 and not notified:
        notified=attempt(lambda:alert("副宅门禁业务探活连续三次异常："+ "、".join(bad)+"。"),False)
    elif good>=2 and notified:
        if attempt(lambda:alert("副宅门禁业务探活已恢复。"),False):
            notified=False
    result={"ok":not bad,"checks":checks,"checked":checked,"last_ok":last_ok,
            "streak":streak,"good":good,"notified":notified}
    write(db,"probe",result)
    return result


def collect(db,now,indoor,dry):
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as workers:
        tasks={
            "ha":workers.submit(attempt,lambda:json.loads(container_task("door-monitor",HA_QUERY,"probe")),{}),
            "door":workers.submit(attempt,lambda:fetch(BASE+":8095/api/events?limit=1")["ha_connected"],None),
            "inbox":workers.submit(attempt,lambda:len(fetch(BASE+":8090/api/list")["files"]),None),
            "outdoor":workers.submit(attempt,weather,None),
            "anomalies":workers.submit(attempt,door_anomalies,{})
        }
        snapshot={key:task.result() for key,task in tasks.items()}
    cached=read(db,"gas",{})
    if dry or now.timestamp()-cached.get("checked",0)>=900:
        info=attempt(gas,None)
        if info:
            cached={**info,"checked":int(now.timestamp())}
            if not dry:
                write(db,"gas",cached)
    snapshot["gas"]=cached
    snapshot["at"]=int(now.timestamp())
    snapshot["indoor"]={key:indoor.get(key) for key in ("temp","humi")}
    snapshot["probe"]=update_probe(db,now,snapshot.pop("ha"),snapshot.pop("door"),dry)
    return snapshot


def main():
    dry="--dry-run" in sys.argv
    now=dt.datetime.now(TZ)
    with sqlite3.connect(":memory:") if dry else setup() as db:
        if dry:
            db.execute("CREATE TABLE state (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if sys.argv[1]=="snapshot":
            data=json.load(sys.stdin)
            probe = data["probe"]
            labels = {"door_ha": "门禁服务／HA监听", "contact_site_b": "副宅门磁状态",
                      "hik401": "海康401取帧"}
            details = {}
            for key, label in labels.items():
                ok = probe.get("checks", {}).get(label)
                if type(ok) is bool:
                    details[key] = {"ok": ok, "last_ok": probe.get("last_ok", {}).get(label)}
            print(json.dumps({"at":data["at"],"gas":{k:data["gas"].get(k) for k in ("days","reading","balance")},
                              "anomalies":data["anomalies"],"probe":probe.get("ok"),
                              "probe_checks":details},ensure_ascii=False))
            return
        if sys.argv[1]=="daily":
            result=daily(db,now,dry)
        else:
            result=collect(db,now,json.load(sys.stdin),dry)
        if result is not None:
            print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()

