import argparse
import datetime as dt
import io
import json
import os
import sqlite3
import subprocess
import tarfile
from pathlib import Path

HOME = Path.home()
KEY_DIR = Path(os.environ.get("RECOVERY_KEY_DIR", str(HOME / ".home-butler-recovery-keys")))
OPENSSL = Path("C:/Program Files/Git/usr/bin/openssl.exe")
EXPECTED = {"format.txt","readings.db","inbox-reminders.sqlite3","household-ops.sqlite3",
            "estimate.py","gas_indoor.py","gas_weather.py","notify-door.sh","edge.sh",
            "household_ops.py","run_household_ops.sh","release_radar.py","release_radar.sh","household-cron.txt"}
OPTIONAL = {"gas-notification-state.json", "first-reading.json"}


def latest_ciphertext():
    ssh = ["ssh","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes","-o","ConnectTimeout=6",
           "-i",str(HOME/".ssh/id_ed25519"),"admin@203.0.113.10"]
    command = "sudo -n sh -c 'cd /var/lib/household-monitor/backups && cat $(ls -1 ????-??-??.der | tail -1)'"
    return subprocess.check_output([*ssh,command],timeout=30)


def decrypt(ciphertext):
    return subprocess.check_output(
        [str(OPENSSL),"cms","-decrypt","-binary","-inform","DER",
         "-recip","recovery.crt","-inkey","recovery-key.pem"],
        input=ciphertext,cwd=KEY_DIR,timeout=20,
    )


def memory_db(archive,name):
    db=sqlite3.connect(":memory:")
    db.deserialize(archive.extractfile(name).read())
    if db.execute("PRAGMA integrity_check").fetchone()!=("ok",):
        raise ValueError(f"Database integrity check failed: {name}")
    return db


def verify(contents):
    with tarfile.open(fileobj=io.BytesIO(contents),mode="r:gz") as archive:
        names=set(archive.getnames())
        if not EXPECTED <= names <= EXPECTED|OPTIONAL or len(names)!=len(archive.getmembers()):
            raise ValueError("Unexpected backup contents")
        if archive.extractfile("format.txt").read().strip()!=b"smart-household-backup-v2":
            raise ValueError("Unsupported backup format")
        if "first-reading.json" in names:
            entry = archive.getmember("first-reading.json")
            if not entry.isfile():
                raise ValueError("Invalid gas baseline file")
            baseline = json.load(archive.extractfile(entry))
            dt.datetime.fromisoformat(baseline["recorded_at"])
            if any(type(baseline[k]) not in (int, float) or not 0 <= baseline[k] < 1_000_000_000
                   for k in ("cumulative_m3", "remaining_m3")):
                raise ValueError("Invalid gas baseline reading")
        with memory_db(archive,"readings.db") as db:
            if not db.execute("PRAGMA table_info(readings)").fetchall():
                raise ValueError("Missing gas readings table")
            readings=db.execute("SELECT count(*) FROM readings").fetchone()[0]
        with memory_db(archive,"inbox-reminders.sqlite3") as db:
            rows=db.execute("SELECT due,done FROM reminders").fetchall()
            if any(dt.date.fromisoformat(due).isoformat()!=due or done not in (0,1) for due,done in rows):
                raise ValueError("Invalid restored reminder date or status")
            orphans=db.execute("""SELECT count(*) FROM reminder_sources s
                LEFT JOIN reminders r ON s.reminder_id=r.id WHERE r.id IS NULL""").fetchone()[0]
            if orphans:
                raise ValueError("Restored reminder source is missing its row")
            day=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
            cutoff=(day+dt.timedelta(days=3)).isoformat()
            query="SELECT count(*) FROM reminders WHERE done=0 AND due<=?"
            initial=db.execute(query,(cutoff,)).fetchone()[0]
            db.execute("INSERT INTO reminders(title,due,done) VALUES (?,?,1)",("restore-test",day.isoformat()))
            if db.execute(query,(cutoff,)).fetchone()[0]!=initial:
                raise ValueError("Completed reminders reappeared in due count")
        with memory_db(archive,"household-ops.sqlite3") as db:
            state={name:json.loads(value) for name,value in db.execute("SELECT name,value FROM state")}
            if not isinstance(state.get("probe"),dict):
                raise ValueError("Missing restored probe state")
        cron=archive.extractfile("household-cron.txt").read().decode()
        for task in ("notify-door.sh","edge.sh backup","edge.sh heartbeat",
                     "run_household_ops.sh daily","run_household_ops.sh collect","release_radar.sh"):
            if task not in cron:
                raise ValueError(f"Missing scheduled task: {task}")
        return {"database_checks":3,"gas_readings":readings,"reminders":len(rows),
                "completed_reminders":sum(done for _,done in rows),"due_reminders":initial,
                "daily_send_state":bool(state.get("daily_sent")),"archive_entries":len(names),
                "gas_baseline_included":"first-reading.json" in names}


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--ciphertext",type=Path,help="Verify a local .der file instead of fetching the latest cloud file")
    args=parser.parse_args()
    ciphertext=args.ciphertext.read_bytes() if args.ciphertext else latest_ciphertext()
    print(json.dumps(verify(decrypt(ciphertext))))
