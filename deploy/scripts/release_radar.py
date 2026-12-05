import argparse
import json
import re
import urllib.request

from household_ops import alert, attempt, read, setup, write

SONGLOFT = "https://api.github.com/repos/songloft-org/songloft/releases/latest"
FIRMWARE = "https://fw.koolcenter.com/iStoreOS/"


def read_url(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent":"smart-household-release-radar"})
    with urllib.request.urlopen(req,timeout=10) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("release metadata is too large")
    return body


def songloft():
    release = json.loads(read_url(SONGLOFT,512_000))
    number = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)",release["tag_name"])
    if not number or release.get("draft") or release.get("prerelease"):
        raise ValueError("unexpected stable release")
    version = tuple(map(int,number.groups()))
    url = "https://github.com/songloft-org/songloft/releases/tag/" + release["tag_name"]
    return version,release["tag_name"],url


def istore(channel):
    directory = FIRMWARE + channel + "/"
    page = read_url(directory,512_000).decode()
    suffix = "-efi" if channel=="x86_64_efi" else ""
    pattern = rf"\bistoreos-(\d+)\.(\d+)\.(\d+)-(\d{{10}})-x86-64-squashfs-combined{suffix}\.img\.gz"
    versions = [tuple(map(int,match.groups())) for match in re.finditer(pattern,page)]
    if not versions:
        raise ValueError("no firmware for this boot mode")
    version = max(versions)
    return version,f"{version[0]}.{version[1]}.{version[2]} · {version[3]}",directory


def check(db, channel, dry=False):
    updates = {}
    available = {}
    for label, fn in (("iStoreOS",lambda:istore(channel)),("Songloft",songloft)):
        found = attempt(fn,None)
        if found is None:
            continue
        version,display,url = found
        key = f"radar:{channel}:{label}" if label=="iStoreOS" else "radar:Songloft"
        known = read(db,key)
        available[label] = display
        if known is None:
            if not dry:
                write(db,key,version)
        elif tuple(known) < version:
            updates[key] = (version,f"{label} {display}\n{url}")
    if updates and not dry:
        if not alert("更新雷达\n"+"\n\n".join(message for _,message in updates.values())):
            raise RuntimeError("Feishu rejected release digest")
        for key,(version,_) in updates.items():
            write(db,key,version)
    return available,len(updates)


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("channel",choices=("x86_64","x86_64_efi"))
    parser.add_argument("--dry-run",action="store_true")
    args = parser.parse_args()
    with setup() as db:
        versions, alerts = check(db,args.channel,args.dry_run)
    print(json.dumps({"sources":versions,"updates":alerts},ensure_ascii=False))
    if len(versions)<2:
        raise SystemExit(2)
