import ast
from pathlib import Path
p=Path('/app/server.py')
s=p.read_text()
a='    return db\n\n\nclass InboxHandler'
assert s.count(a)==1
s=s.replace(a,'''    db.execute("""CREATE TABLE IF NOT EXISTS reminder_sources (
        source_id TEXT PRIMARY KEY, reminder_id INTEGER NOT NULL
    )""")
    return db


class InboxHandler''')
a='                reminder_id = req.get("id")'
s=s.replace(a,'''                source_id = req.get("source_id")
                if source_id is not None and (not isinstance(source_id,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,120}",source_id)):
                    raise ValueError
'''+a)
a='                with closing(reminder_db()) as db, db:'
s=s.replace(a,a+'''
                    if source_id and reminder_id is None:
                        db.execute("BEGIN IMMEDIATE")
                        existing = db.execute("""SELECT r.id,r.title,r.due FROM reminder_sources AS s
                            JOIN reminders AS r ON r.id=s.reminder_id WHERE s.source_id=?""",(source_id,)).fetchone()
                        if existing:
                            return self.send_json(200, {"ok":True, **dict(existing)})''')
a='                            changed = 1'
assert s.count(a)==1
s=s.replace(a,'''                            if source_id:
                                db.execute("INSERT INTO reminder_sources VALUES (?,?)",(source_id,reminder_id))
                            changed = 1''')
ast.parse(s)
p.with_name('.snapshot-reminder.pending.py').write_text(s)
