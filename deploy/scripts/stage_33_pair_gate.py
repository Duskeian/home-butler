"""Build and exercise a door-monitor candidate in memory, without publishing it."""
import ast
import asyncio
import json
import sqlite3
from pathlib import Path

APP = Path("/app/app.py")
BEFORE = '''    if not rows or any(row['people_count'] != 1 for row in rows):
        return None
    directions = {row['direction'] for row in rows if row['direction'] in ("进门", "出门", "进出都有")}
    if len(directions) != 1 or "进出都有" in directions:
        return None
    primary_cameras = primary_identity_cameras()
    usable = [(row["door_name"], row["clip_path"], row["details"]) for row in rows if row["direction"] in directions]
    if not any(row[0] in primary_cameras for row in usable) and len(usable) < 2:
        return None
    usable.sort(key=lambda row: row[0] not in primary_cameras)
'''
AFTER = '''    primary_cameras = primary_identity_cameras()
    pair = identity_camera_pair(rows, primary_cameras)
    use_pair = bool(pair) and all(row["people_count"] == 1 for row in pair)
    if use_pair:
        usable = [(row["door_name"], row["clip_path"], row["details"]) for row in pair]
    else:
''' + "".join("    " + line for line in BEFORE.splitlines(keepends=True))
HELPER = '''def identity_camera_pair(rows, camera_names):
    pair = [row for row in rows if row["door_name"] in camera_names
            and row["people_count"] and row["clip_path"]]
    if len(pair) != 2 or {row["door_name"] for row in pair} != camera_names:
        return []
    if pair[0]["direction"] not in ("进门", "出门") or pair[0]["direction"] != pair[1]["direction"]:
        return []
    return pair


'''
find = "async def verify_batch_identity(event_ids):"
prior = APP.read_text()
assert prior.count(BEFORE) == 1 and prior.count(find) == 1
candidate = prior.replace(BEFORE, AFTER).replace(find, HELPER + find)
candidate = candidate.replace(
    '''                 f"优先比较 {', '.join(sorted(primary_cameras))} 这两路，选其中脸部细节最清楚的一格；两路都不清楚时才考虑其他机位。"''',
    '''                 + ("仅比较海康04和外墙米家两路，先核对连续动作和相同现场特征，选明确属于跨门者的一格。"
                    if use_pair else "按原有机位证据比对，优先海康04和外墙米家。")
                 +''',
)
assert "sorted(primary_cameras)" not in candidate
compile(candidate, str(APP), "exec")
ns = {}
exec(compile(HELPER, "<pair>", "exec"), ns)
select = ns["identity_camera_pair"]
cams = {"副宅外墙(院外)", "副宅海康(4号机位)"}
a, b = sorted(cams)
row = lambda camera, direction, count=1: {"door_name":camera, "people_count":count, "direction":direction, "clip_path":"event.mp4"}
assert select([row(a,"进门"),row(b,"进门"),row("其他","出门",3)],cams)
assert not select([row(a,"进门"),row(b,"出门")],cams)
assert not select([row(a,"进门",0),row(b,"进门")],cams)
assert not select([row(b,"进门")],cams)
assert select([row(a,"进门",3),row(b,"进门",3)],cams)
# The video-only-04 selector was outside all patches.
def selector(s):
    return next(ast.dump(n) for n in ast.parse(s).body if isinstance(n,ast.FunctionDef) and n.name=="door_video_row")
assert selector(prior)==selector(candidate)
db=sqlite3.connect("file:/app/data/events.db?mode=ro",uri=True)
db.row_factory=sqlite3.Row
for event in (57,73,128,133,139,144):
    item=db.execute("select opened_at from events where id=?",(event,)).fetchone()
    batch=db.execute("select door_name,people_count,direction,clip_path from events where site=? and opened_at=? and status='done'",("副宅",item["opened_at"])).fetchall()
    pair=select(batch,cams)
    print(json.dumps({"event":event,"paired_review":bool(pair),
                      "single_person_eligible":bool(pair) and all(r["people_count"]==1 for r in pair),
                      "primary": [(r["direction"],r["people_count"]) for r in batch if r["door_name"] in cams]},ensure_ascii=False))
print("offline tests passed; live code untouched")

# Exercise the candidate's actual selection branch without constructing or sending images.
verify_ast = next(n for n in ast.parse(candidate).body
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "verify_batch_identity")
ns["asyncio"] = asyncio
ns["primary_identity_cameras"] = lambda: cams
observed = []
def storyboard(usable):
    observed.extend(item[0] for item in usable)
    return None, None

ns["identity_storyboard"] = storyboard
exec(compile(ast.Module(body=[verify_ast], type_ignores=[]), "<verify>", "exec"), ns)

def check(rows, expected):
    observed.clear()
    ns["db_exec"] = lambda *args, **kwargs: [dict(item, details="") for item in rows if item["clip_path"] and item["people_count"] > 0]
    assert asyncio.run(ns["verify_batch_identity"](list(range(len(rows))))) is None
    assert observed == expected, observed

other = "其他"
check([row(a,"进门"),row(b,"进门"),row(other,"出门",3)], [a,b])
check([row(other,"进门"),row(a,"进门")], [a,other])
check([row(a,"进门"),dict(row(b,"进门"),clip_path=None)], [a])
check([row(a,"进门"),row(b,"出门")], [])
check([row(a,"进门",3),row(b,"进门",3)], [])
print("candidate storyboard routing passed; no images constructed")

