"""Run inside door-monitor. Restart is a separate operation after promotion."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path


ACTIVE = Path("/app/app.py")
RELEASE = Path("/app/data/.mijia-clip-release-20261202")
SHA_BEFORE = "5015fddb5eb9e30a8a09f7016ef3f9a7c1fceac71a4888c35e7c0bcae0b27798"
SHA_AFTER = "96ddba37a6e6cbbf20d060b4e22dee8c3300b8a028af47576001ec27ff1ecca2"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def retained_samples(root, now):
    shadow = root / "hik401-shadow"
    multi = root / "hik401-multi"
    pending = []
    if (shadow / "sample.mp4").is_file():
        state = json.loads((shadow / "status.json").read_text())
        start = datetime.fromisoformat(state["at"])
        hours = state["retention_hours"]
        if start.utcoffset() is None or not isinstance(hours, (int, float)) or not 0 < hours <= 24:
            raise ValueError("invalid shadow retention")
        pending.append(("shadow", start.timestamp() + hours * 3600))
    slots = list(multi.glob("slot-*/sample.mp4"))
    if slots:
        state = json.loads((multi / "status.json").read_text())
        expirations = {f"slot-{item['slot']}": item["expires_at"] for item in state["captures"]}
        for clip in slots:
            expires = expirations[clip.parent.name]
            if type(expires) is not int or expires <= 0:
                raise ValueError("invalid slot retention")
            pending.append((clip.parent.name, expires))
    return [(name, expires) for name, expires in pending if expires > now]


def read_release(name, expected):
    path = RELEASE / name
    if RELEASE.is_symlink() or path.is_symlink() or stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ValueError("unexpected release permissions")
    data = path.read_bytes()
    if digest(data) != expected:
        raise ValueError(f"staged {name} hash mismatch")
    compile(data, name, "exec")
    return data


def replace_active(data):
    mode = stat.S_IMODE(ACTIVE.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=ACTIVE.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(temp, ACTIVE)
        finally:
            temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("check", "promote", "rollback"))
    action = parser.parse_args().action
    before = read_release("before.py", SHA_BEFORE)
    after = read_release("candidate.py", SHA_AFTER)
    if ACTIVE.is_symlink():
        raise SystemExit("active source is a symlink")
    current = digest(ACTIVE.read_bytes())
    if current not in (SHA_BEFORE, SHA_AFTER):
        raise SystemExit("active source has changed; restage before publishing")
    print("Active source:", "candidate" if current == SHA_AFTER else "original")
    if action == "rollback":
        if current == SHA_AFTER:
            replace_active(before)
        if digest(ACTIVE.read_bytes()) != SHA_BEFORE:
            raise SystemExit("rollback hash verification failed")
        print("Original source verified on disk")
        return
    pending = retained_samples(Path("/dev/shm"), datetime.now(timezone.utc).timestamp())
    if pending:
        for name, expires in sorted(pending):
            print(name, "valid until", datetime.fromtimestamp(expires, timezone.utc).isoformat())
        if action == "promote":
            raise SystemExit("promotion blocked by active recordings")
        return
    print("No unexpired private recordings")
    if action == "promote":
        if current == SHA_BEFORE:
            replace_active(after)
        if digest(ACTIVE.read_bytes()) != SHA_AFTER:
            raise SystemExit("promotion hash verification failed")
        print("Candidate verified on disk. Restart needed to activate.")


if __name__ == "__main__":
    main()
