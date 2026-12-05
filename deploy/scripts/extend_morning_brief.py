import ast
from pathlib import Path
path=Path('/workspace/gas-balance/notify-door.sh')
s=path.read_text()
a='phase=send_failed\n'
b='''phase=send_failed
snapshot_path=/mnt/nvme_data/www/ipad4-dashboard/household.json
snapshot='{}'
if [ -r "$snapshot_path" ]; then
    snapshot=$(cat "$snapshot_path") || snapshot='{}'
fi
'''
assert s.count(a)==1
s=s.replace(a,b)
a='import sys\nsys.path.insert'
assert s.count(a)==1
s=s.replace(a,'import json\nimport sys\nimport time\nsys.path.insert')
a=r'message = "\u3010\u71c3\u6c14\u65e5\u62a5\u3011\n" + sys.argv[2]'
b='''report = sys.argv[2].splitlines()
focus = ("最近实测 ", "最近实测余额", "估算还可用", "按降温情景", "降温情景建议",
         "示例城市未来", "主宅室温", "实测间隔较长")
lines = [line for line in report if line.startswith(focus)]
if not any(line.startswith("估算还可用") for line in report):
    lines = report
try:
    snapshot = json.loads(sys.argv[3])
    if 0 <= time.time() - snapshot.get("at", 0) <= 720:
        values = []
        for key, label in (("indoor", "室内"), ("outdoor", "示例城市室外")):
            data = snapshot.get(key) or {}
            if data.get("temp") is not None and data.get("humi") is not None:
                values.append(f"{label} {data['temp']}℃ / {data['humi']}%")
        if values:
            lines.append("温湿度：" + " · ".join(values))
except (ValueError, TypeError, AttributeError):
    pass
message = "【智能管家｜家庭早报】\\n" + "\\n".join(lines)'''
# The shell already uses single quotes around the inline Python; avoid adding another.
b=b.replace("{data['temp']}℃ / {data['humi']}%",'{temp}℃ / {humi}%').replace('                values.append(f', '                temp, humi = data["temp"], data["humi"]\n                values.append(f')
assert s.count(a)==1
s=s.replace(a,b)
a="' \"$mode\" \"$status\""
assert s.count(a)==1
s=s.replace(a,a+' "$snapshot"')
ast.parse(s.split("python3 -c '\n",1)[1].split("\n' \"$mode\"",1)[0])
path.with_name('notify-door.sh.brief.next').write_text(s)
