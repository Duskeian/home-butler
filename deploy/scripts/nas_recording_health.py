import argparse
import datetime as dt
import json

from household_ops import TZ, alert, container_task, read, setup, write

MIN_GAP = 120
SCAN = """
import json, runpy, sys
from pathlib import Path
m=runpy.run_path('/app/app.py')
folder=Path(m['CAMERA_BASE'])
if not folder.is_dir():
    raise SystemExit('configured recording directory unavailable')
start,end=map(int,sys.argv[1:])
segments=m['list_candidate_segments'](folder,start,end)
print(json.dumps([ts for ts,path in segments]))
"""


def recording_gaps(starts, start, end):
    cursor=start
    gaps=[]
    for ts in sorted(set(starts)):
        if ts>=end or ts+60<=start:
            continue
        if ts-cursor>=MIN_GAP:
            gaps.append((cursor,ts))
        cursor=max(cursor,min(ts+60,end))
    if end-cursor>=MIN_GAP:
        gaps.append((cursor,end))
    return gaps


def examine(day):
    start=int(dt.datetime.combine(day,dt.time.min,TZ).timestamp())
    end=start+86400
    try:
        starts=json.loads(container_task("door-monitor",SCAN,str(start),str(end),timeout=25))
    except (ValueError, OSError, RuntimeError):
        return {"state":"unavailable","segments":0,"gaps":[]}
    except Exception as exc:
        print(f"recording scan: {type(exc).__name__}")
        return {"state":"unavailable","segments":0,"gaps":[]}
    return {"state":"checked" if starts else "empty","segments":len(starts),
            "gaps":recording_gaps(starts,start,end)}


def report(day, result):
    label=f"主宅 NAS 录像巡检 · {day.isoformat()}"
    if result["state"]=="unavailable":
        return label+"\n读取录像目录失败，无法判断是否有缺段。"
    if result["state"]=="empty":
        return label+"\n没有读到当天的录像分段，请检查录像目录或同步状态。"
    gaps=result["gaps"]
    if not gaps:
        return None
    total=sum(end-start for start,end in gaps)
    lines=[label,f"发现 {len(gaps)} 处至少 2 分钟的缺段，合计约 {round(total/60)} 分钟。"]
    for start,end in gaps[:6]:
        begin=dt.datetime.fromtimestamp(start,TZ).strftime("%H:%M:%S")
        finish=dt.datetime.fromtimestamp(end,TZ).strftime("%m-%d %H:%M:%S")
        lines.append(f"{begin} 至 {finish}（{(end-start)//60} 分 {(end-start)%60:02d} 秒）")
    if len(gaps)>6:
        lines.append(f"另外还有 {len(gaps)-6} 处。")
    return "\n".join(lines)


def main():
    args=argparse.ArgumentParser()
    args.add_argument("--dry-run",action="store_true")
    args=args.parse_args()
    day=dt.datetime.now(TZ).date()-dt.timedelta(days=1)
    with setup() as db:
        key=day.isoformat()
        if not args.dry_run and read(db,"nas_gap_checked")==key:
            return
        result=examine(day)
        message=report(day,result)
        print(json.dumps({"date":key,"segments":result["segments"],"gaps":len(result["gaps"]),
                          "state":result["state"],"would_notify":bool(message)},ensure_ascii=False))
        if args.dry_run:
            return
        if message and not alert(message):
            raise RuntimeError("Feishu rejected recording health report")
        write(db,"nas_gap_checked",key)


if __name__=="__main__":
    main()
