"""Observe trusted ASUS syslog without logging in to either router."""
import argparse
import collections
from contextlib import closing
import ipaddress
import json
import re
import sqlite3
import time
import uuid

MAC = r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"
WIFI = re.compile(r"hostapd.*?\bSTA\s+(" + MAC + r").*\bWPA:.*handshake completed", re.I)
DHCP = re.compile(r"dnsmasq-dhcp.*?\bDHCPACK\([^)]*\)\s+(\S+)\s+(" + MAC + r")(?:\s+(\S+))?", re.I)
SITES = {"192.168.1.1": "主宅", "10.10.0.1": "副宅"}

def setup(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS router_device (
            source TEXT NOT NULL, mac TEXT NOT NULL, label TEXT NOT NULL,
            address TEXT NOT NULL, link TEXT NOT NULL, state TEXT NOT NULL,
            first_seen INTEGER NOT NULL, last_seen INTEGER, PRIMARY KEY(source,mac))""")
        db.execute("""CREATE TABLE IF NOT EXISTS router_device_claim (
            source TEXT NOT NULL, mac TEXT NOT NULL, label TEXT NOT NULL, evidence TEXT NOT NULL,
            claimed_at INTEGER NOT NULL, PRIMARY KEY(source,mac))""")
        db.execute("""CREATE TABLE IF NOT EXISTS router_device_alert_cursor (
            id INTEGER PRIMARY KEY CHECK(id=1), received INTEGER NOT NULL, seq INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS router_device_notice (
            source TEXT NOT NULL, mac TEXT NOT NULL, kind TEXT NOT NULL, observed INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', first_attempt INTEGER, tries INTEGER NOT NULL DEFAULT 0,
            send_id TEXT UNIQUE NOT NULL, PRIMARY KEY(source,mac))""")
        db.execute("CREATE INDEX IF NOT EXISTS router_device_notice_state ON router_device_notice(state,observed)")

def init(db):
    setup(db)
    with db:
        now = int(time.time())
        seq = db.execute("SELECT coalesce(max(rowid),0) FROM event WHERE received=?", (now,)).fetchone()[0]
        db.execute("INSERT OR IGNORE INTO router_device_alert_cursor VALUES(1,?,?)", (now,seq))

def clean(value):
    return "".join(c for c in str(value or "") if c.isprintable()).strip()[:80]

def observation(message):
    match = WIFI.search(message)
    if match:
        return match[1].lower(), "", "", "wifi"
    match = DHCP.search(message)
    if match:
        try:
            address = str(ipaddress.IPv4Address(match[1]))
        except ValueError:
            return None
        return match[2].lower(), clean(match[3]), address, "dhcp"
    return None

def scan(db, limit=4000):
    with db:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute("SELECT received,seq FROM router_device_alert_cursor WHERE id=1").fetchone()
        if cursor is None:
            raise RuntimeError("Initialize the alert cursor explicitly before scanning")
        rows = db.execute("""SELECT received,rowid,source,message FROM event
                            WHERE received>=? AND (received>? OR rowid>?)
                            ORDER BY received,rowid LIMIT ?""", (cursor[0],*cursor,limit)).fetchall()
        for received,seq,source,message in rows:
            if source not in SITES:
                continue
            item = observation(message)
            if not item:
                continue
            mac,label,address,link = item
            seen = db.execute("SELECT 1 FROM router_device WHERE source=? AND mac=?", (source,mac)).fetchone()
            db.execute("""INSERT INTO router_device VALUES (?,?,?,?,?,'new',?,?)
                ON CONFLICT(source,mac) DO UPDATE SET
                last_seen=max(coalesce(last_seen,0),excluded.last_seen),
                label=coalesce(nullif(label,''),excluded.label),
                address=coalesce(nullif(excluded.address,''),address),
                link=CASE WHEN excluded.link='wifi' THEN 'wifi' ELSE link END""",
                (source,mac,label,address,link,received,received))
            if db.execute("SELECT 1 FROM router_device_claim WHERE source=? AND mac=?", (source,mac)).fetchone():
                continue
            key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"household-device-claim-v1:{source}:{mac}"))
            db.execute("""INSERT OR IGNORE INTO router_device_notice(source,mac,kind,observed,send_id,state)
                          VALUES (?,?,?,?,?,'digest')""", (source,mac,"known" if seen else "new",received,key))
        if rows:
            db.execute("UPDATE router_device_alert_cursor SET received=?,seq=? WHERE id=1", rows[-1][:2])
    return len(rows)

def review(db, start, end):
    """Return one compact line for both sites, for the existing daily digest only."""
    setup(db)
    summaries, parts = {}, []
    for source,name in SITES.items():
        counts = collections.Counter()
        for kind,n in db.execute("""SELECT n.kind,count(*) FROM router_device_notice n
            WHERE n.source=? AND n.observed>=? AND n.observed<?
            AND NOT EXISTS (SELECT 1 FROM router_device_claim c WHERE c.source=n.source AND c.mac=n.mac)
            GROUP BY n.kind""", (source,start,end)):
            counts[kind] += n
        summaries[name] = {"new_device_count":counts["new"], "known_unclaimed_count":counts["known"]}
        if counts["new"] or counts["known"]:
            parts.append(f"{name}（首次发现 {counts['new']} 台，历史未认领再次出现 {counts['known']} 台）")
    return summaries, ["未认领设备：" + "；".join(parts)] if parts else []


def claim(db, source, mac, label, evidence):
    if source not in SITES or not re.fullmatch(MAC, mac) or not clean(label) or not clean(evidence):
        raise ValueError("Claim needs a valid site, MAC, label and independent evidence")
    mac = mac.lower()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM router_device WHERE source=? AND mac=?", (source,mac)).fetchone():
            raise ValueError("Only a matching inventory record may be claimed")
        db.execute("INSERT OR IGNORE INTO router_device_claim VALUES (?,?,?,?,?)",
                   (source,mac,clean(label),clean(evidence),int(time.time())))
        db.execute("UPDATE router_device_notice SET state='claimed' WHERE source=? AND mac=? AND state='pending'",
                   (source,mac))

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("mode",choices=("init","tick","claim"))
    parser.add_argument("--db",required=True)
    # Legacy flag is accepted during rollout, but tick never sends.
    parser.add_argument("--send",action="store_true",help=argparse.SUPPRESS)
    for arg in ("source","mac","label","evidence"):
        parser.add_argument("--"+arg,default="")
    args=parser.parse_args()
    with closing(sqlite3.connect(args.db,timeout=8)) as db:
        setup(db)
        if args.mode=="init":
            init(db)
        elif args.mode=="claim":
            claim(db,args.source,args.mac,args.label,args.evidence)
        else:
            scan(db)

if __name__=="__main__":
    main()
