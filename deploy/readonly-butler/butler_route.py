"""Staged Feishu route; no SDK, network, shell, or user-selected input paths."""
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from butler_status import MAX_INPUT, render

COMMANDS = ("管家状态", "家里现在有什么需要我处理", "管家详情")
SNAPSHOT = Path("/app/butler-export/butler-snapshot.json")
UNAVAILABLE = "家庭状态暂未核验：当前读不到可用的只读摘要。"


class Decision(NamedTuple):
    handled: bool
    reply: str | None = None


def classify(text, chat_type, sender_id, owner_id):
    """Pass unrelated messages through; consume recognized requests even if denied."""
    if not isinstance(text, str):
        return "pass"
    command = text.strip().rstrip("？?！!。").strip()
    if command not in COMMANDS:
        return "pass"
    if (chat_type != "p2p" or not isinstance(owner_id, str) or
            not owner_id.startswith("ou_") or len(owner_id) <= 3 or
            not isinstance(sender_id, str) or
            not hmac.compare_digest(owner_id.encode(), sender_id.encode())):
        return "deny"
    return "detail" if command == "管家详情" else "reply"


def read_status(now=None, *, include_details=False):
    try:
        with SNAPSHOT.open("rb") as fh:
            raw = fh.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            return UNAVAILABLE
        snapshot = json.loads(raw)
        if (not isinstance(snapshot, dict) or
                type(snapshot.get("schema_version")) is not int or
                snapshot["schema_version"] != 1):
            return UNAVAILABLE
        return render(snapshot, now if now is not None else datetime.now(timezone.utc),
                      include_details=include_details)
    except (OSError, ValueError, OverflowError, RecursionError):
        return UNAVAILABLE


def route(text, chat_type, sender_id, owner_id, *, now=None):
    outcome = classify(text, chat_type, sender_id, owner_id)
    if outcome == "pass":
        return Decision(False)
    if outcome == "deny":
        return Decision(True)
    return Decision(True, read_status(now, include_details=outcome == "detail"))
