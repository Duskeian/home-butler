"""Verify one known OpenCode CMS backup without writing decrypted data."""
import argparse
from contextlib import closing
import hashlib
import hmac
import json
import re
import sqlite3
import subprocess
from pathlib import Path

LIMIT = 64 * 1024 * 1024
NAME = re.compile(r"opencode-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}\.der")
DIGEST = re.compile(r"[0-9a-fA-F]{64}")
HOME = Path.home()
CLOUD = "admin@203.0.113.10"
ROOT = "/var/lib/opencode-offsite"


def command(argv, stage, **kwargs):
    try:
        return subprocess.run(
            argv, capture_output=True, check=True, **kwargs
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(stage) from exc


def fetch(name, ssh_key):
    if not NAME.fullmatch(name):
        raise ValueError("invalid cloud backup filename")
    # Use a bounded, read-only transfer. name is restricted to the pattern above.
    return command(
        ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
         "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=6",
         "-i", str(ssh_key), CLOUD,
         f"sudo -n head -c {LIMIT + 1} -- {ROOT}/{name}"],
        "cloud read failed (check SSH, host fingerprint and permissions)",
        timeout=90, stdin=subprocess.DEVNULL,
    )


def verify(cipher, digest, openssl, key_dir, expected_sessions):
    if not 0 < len(cipher) <= LIMIT:
        raise ValueError("backup is empty or exceeds the 64 MiB limit")
    actual = hashlib.sha256(cipher).hexdigest()
    if not hmac.compare_digest(actual, digest.lower()):
        raise ValueError("ciphertext SHA-256 does not match; did not decrypt")
    plain = command(
        [openssl, "cms", "-decrypt", "-binary", "-inform", "DER",
         "-recip", "recovery.crt", "-inkey", "recovery-key.pem"],
        "CMS decryption failed (check certificate and recovery key)",
        input=cipher, cwd=key_dir, timeout=30,
    )
    if not plain.startswith(b"SQLite format 3\x00"):
        raise ValueError("decrypted file is not a SQLite database")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(plain)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        table = db.execute(
            "SELECT type FROM sqlite_schema WHERE name='session'"
        ).fetchone()
        if table != ("table",):
            raise ValueError("OpenCode session table missing")
        sessions = db.execute('SELECT count(*) FROM "session"').fetchone()[0]
    if expected_sessions is not None and sessions != expected_sessions:
        raise ValueError("session count does not match the backup record")
    return {"restore": "ok", "sessions": sessions, "ciphertext_bytes": len(cipher)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--cloud-file")
    src.add_argument("--ciphertext", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--expected-sessions", type=int)
    parser.add_argument("--openssl", default="C:/Program Files/Git/usr/bin/openssl.exe")
    parser.add_argument("--key-dir", type=Path,
                        default=HOME / "Documents/Codex/\u667a\u80fd\u7ba1\u5bb6\u6062\u590d\u5bc6\u94a5")
    parser.add_argument("--ssh-key", type=Path, default=HOME / ".ssh/id_ed25519")
    args = parser.parse_args()
    if not DIGEST.fullmatch(args.sha256):
        parser.error("--sha256 requires exactly 64 hexadecimal characters")
    if args.expected_sessions is not None and args.expected_sessions < 0:
        parser.error("--expected-sessions must not be negative")
    try:
        if not hasattr(sqlite3.Connection, "deserialize"):
            raise ValueError("Python 3.11+ with SQLite deserialize support is required")
        if args.cloud_file:
            cipher = fetch(args.cloud_file, args.ssh_key)
        else:
            with args.ciphertext.open("rb") as f:
                cipher = f.read(LIMIT + 1)
        print(json.dumps(verify(cipher, args.sha256, args.openssl,
                                args.key_dir, args.expected_sessions)))
    except ValueError as exc:
        parser.exit(1, f"Verification failed: {exc}\n")
    except OSError:
        parser.exit(1, "Verification failed: cannot open local ciphertext\n")
    except sqlite3.Error:
        parser.exit(1, "Verification failed: cannot read restored SQLite database\n")


if __name__ == "__main__":
    main()
