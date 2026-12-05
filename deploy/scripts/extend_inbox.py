import ast
from pathlib import Path
p=Path('/app/server.py')
s=p.read_text()
s=s.replace('import re\n','import re\nimport sqlite3\nfrom contextlib import closing\n',1)
marker='class InboxHandler(BaseHTTPRequestHandler):'
code='''REMINDERS_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Inbox 到期待办</title>
<style>
body{font:16px system-ui,sans-serif;max-width:44rem;margin:2rem auto;padding:0 1rem;background:#f4f7fa;color:#182536}
main{background:white;padding:1.25rem;border-radius:1rem}label{display:block;margin:1rem 0 .3rem}
input,button{font:inherit;padding:.55rem}input[type=text]{width:90%}li{margin:.8rem 0}
button{margin-left:.4rem}#feedback{color:#455976}
</style>
<main><a href="/">返回 AI Inbox</a><h1>到期和待办</h1>
<p>到期前 3 天开始检查。每日有临期或逾期事项时，飞书只提醒条数，详情留在 Inbox。</p>
<form id="form"><label for="title">待办名称</label><input id="title" required maxlength="150">
<label for="due">到期日期</label><input id="due" type="date" required>
<button>保存</button></form><p id="feedback" role="status"></p>
<h2>待处理</h2><ul id="items"></ul>
<script>
const form=document.getElementById("form"), title=document.getElementById("title"),
  due=document.getElementById("due"), items=document.getElementById("items"),
  feedback=document.getElementById("feedback");
title.value=new URLSearchParams(location.search).get("title") || "";
let edit=null;
async function save(data){
  const r=await fetch("/api/reminders",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
  if(!r.ok)throw Error((await r.json()).error||"保存失败");
}
async function refresh(){
  const r=await fetch("/api/reminders"), data=await r.json();
  if(!r.ok)throw Error("无法读取待办");
  items.textContent="";
  data.reminders.forEach(row=>{
    const li=document.createElement("li");
    li.textContent=row.due+" · "+row.title;
    const change=document.createElement("button");change.textContent="编辑";
    change.onclick=()=>{edit=row.id;title.value=row.title;due.value=row.due;title.focus();};
    const done=document.createElement("button");done.textContent="完成";
    done.onclick=async()=>{try{await save({id:row.id,done:true});await refresh();}catch(e){feedback.textContent=e.message;}};
    li.append(change,done);items.append(li);
  });
}
form.onsubmit=async e=>{
  e.preventDefault();
  try{await save({id:edit,title:title.value,due:due.value});edit=null;form.reset();await refresh();feedback.textContent="已保存";}
  catch(err){feedback.textContent=err.message;}
};
refresh().catch(err=>{feedback.textContent=err.message;});
</script></main></html>"""


def reminder_db():
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(INBOX_DIR / ".reminders.sqlite3", timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY, title TEXT NOT NULL, due TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0
    )""")
    return db


'''
assert s.count(marker)==1
s=s.replace(marker,code+marker)
needle='        if path == "/health":'
s=s.replace(needle,'''        if path == "/reminders":
            data = REMINDERS_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/reminders":
            with closing(reminder_db()) as db:
                rows = [dict(row) for row in db.execute(
                    "SELECT id,title,due FROM reminders WHERE done=0 ORDER BY due,id")]
            return self.send_json(200, {"ok": True, "reminders": rows})

'''+needle)
needle='        if path == "/api/archive":'
s=s.replace(needle,'''        if path == "/api/reminders":
            if length > 4096 or self.headers.get_content_type() != "application/json":
                return self.send_json(400, {"ok": False, "error": "无效待办请求"})
            try:
                req = json.loads(body)
                reminder_id = req.get("id")
                if reminder_id is not None and (type(reminder_id) is not int or reminder_id <= 0):
                    raise ValueError
                with closing(reminder_db()) as db, db:
                    if req.get("done") is True and reminder_id:
                        changed = db.execute("UPDATE reminders SET done=1 WHERE id=? AND done=0", (reminder_id,)).rowcount
                    else:
                        title = req["title"].strip()
                        due = datetime.date.fromisoformat(req["due"]).isoformat()
                        if not title or len(title) > 150:
                            raise ValueError
                        if reminder_id:
                            changed = db.execute("UPDATE reminders SET title=?,due=? WHERE id=? AND done=0",
                                                 (title,due,reminder_id)).rowcount
                        else:
                            reminder_id = db.execute("INSERT INTO reminders(title,due) VALUES (?,?)", (title,due)).lastrowid
                            changed = 1
                return self.send_json(200 if changed else 404, {"ok": bool(changed), "id": reminder_id})
            except (ValueError, TypeError, KeyError, AttributeError):
                return self.send_json(400, {"ok": False, "error": "请填写有效的名称和日期"})

'''+needle)
needle='        <button class="sec" id="switchArchive"'
i=s.index(needle)
s=s[:i]+'        <a href="/reminders">到期和待办</a>\n'+s[i:]
needle='        ${!archived && f.is_image ?'
i=s.index(needle)
s=s[:i]+'        <a class="sec" href="/reminders?title=${encodeURIComponent(f.name)}">设到期</a>\n'+s[i:]
ast.parse(s)
p.with_name('.reminders.pending.py').write_text(s)
