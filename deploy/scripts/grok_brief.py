"""Use Grok to draft a Chinese household morning/evening brief from a status snapshot.

Reads the same read-only snapshot format as deploy/readonly-butler/sample.json
(schema_version 1: services, backup, door, inbox, each with observed_at) and
asks xAI Grok to turn the aggregated facts into one short brief.

Privacy: only aggregated facts are sent to the API -- probe pass/fail, backup
receipt time, door-event stage results, todo counts. No names, addresses,
credentials, raw message text or image content ever leaves the machine.

Configuration (environment only, never hardcode a key):
  GROK_API_KEY  xAI API key, required for a real call.
  GROK_MODEL    model name, default "grok-4".

Usage:
  python grok_brief.py ../readonly-butler/sample.json --dry-run
  GROK_API_KEY="xai-..." python grok_brief.py snapshot.json --type morning
  GROK_API_KEY="xai-..." python grok_brief.py snapshot.json --type evening
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_URL = "https://api.x.ai/v1/chat/completions"
DEFAULT_MODEL = "grok-4"
MAX_INPUT = 256 * 1024
TZ = timezone(timedelta(hours=8))
FRESH_SECONDS = 900

SOURCES = {
    "services": ("巡检", FRESH_SECONDS),
    "backup": ("云端节点备份", FRESH_SECONDS),
    "door": ("门禁", FRESH_SECONDS),
    "inbox": ("Inbox 待办", FRESH_SECONDS),
}
PROBES = {"door_ha": "门禁／HA", "contact_site_b": "副宅门磁", "hik401": "海康 04 取帧"}
STAGES = {"event": "门磁触发", "recording": "录像", "notification": "通知"}
DOOR_SITE = {"site_a": "主宅", "site_b": "副宅"}

SYSTEM_PROMPT = (
    "你是家庭智能管家的简报撰写助手。根据给出的家庭状态摘要写一段简明中文简报。"
    "摘要里只有设备巡检结果、备份收件状态、门禁事件阶段和待办数量。"
    "只陈述摘要里有的事实，不编造、不推测、不提及任何人名、地址、凭据或原始消息内容。"
    "语气平实，先说需要处理的事，再说已确认正常的事，最后提未核验的项。"
    "控制在 200 字以内。"
)


def utc_time(value):
    if type(value) is int and 0 <= value <= 253402271999:
        return datetime.fromtimestamp(value, timezone.utc)
    return None


def stamp(value):
    return value.astimezone(TZ).strftime("%m-%d %H:%M")


def counts(value):
    return value if type(value) is int and 0 <= value <= 100000 else None


def object_value(value):
    return value if isinstance(value, dict) else {}


def load_snapshot(path):
    """Read and validate a schema_version 1 snapshot file."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("snapshot too large")
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取状态快照 {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("不支持的快照格式：需要 schema_version 为 1")
    return data


def summarize(snapshot, now):
    """Collapse the snapshot into privacy-safe fact lines.

    Only aggregated facts are kept: pass/fail per probe, backup receipt time,
    door-event stage results, and todo counts. Nothing else is forwarded.
    """
    facts, unknown = [], []
    for source, (label, max_age) in SOURCES.items():
        data = object_value(snapshot.get(source))
        observed = utc_time(data.get("observed_at"))
        if observed is None or observed > now + timedelta(seconds=30):
            unknown.append(f"{label}无可用时间戳")
            continue
        if (now - observed).total_seconds() > max_age:
            unknown.append(f"{label}数据已过期（{stamp(observed)}）")
            continue
        if source == "services":
            checks = object_value(data.get("checks"))
            parts = []
            for key, name in PROBES.items():
                check = object_value(checks.get(key))
                if check.get("ok") is True:
                    parts.append(f"{name}通过")
                elif check.get("ok") is False:
                    success = utc_time(check.get("last_ok"))
                    last = f"，最近成功 {stamp(success)}" if success else ""
                    parts.append(f"{name}失败{last}")
                else:
                    unknown.append(f"{name}未核验")
            if parts:
                facts.append(f"{label}（{stamp(observed)}）：{'；'.join(parts)}")
        elif source == "backup":
            accepted = utc_time(data.get("latest_received_at"))
            if accepted and accepted.astimezone(TZ).date() >= observed.astimezone(TZ).date():
                facts.append(f"{label}：云端节点已收到备份（{stamp(accepted)}，未做恢复验证）")
            elif data.get("receipt_verified") is True:
                facts.append(f"{label}：云端节点应收备份未收到")
            else:
                unknown.append(f"{label}收件状态未核验")
        elif source == "door":
            sites = object_value(data.get("sites"))
            for key, site in DOOR_SITE.items():
                entry = object_value(sites.get(key))
                ident = counts(entry.get("event_number"))
                event_at = utc_time(entry.get("event_at"))
                if ident is None or event_at is None or event_at > observed:
                    continue
                if (observed - event_at).total_seconds() > 86400:
                    continue
                stages = object_value(entry.get("stages"))
                done = [desc for name, desc in STAGES.items()
                        if object_value(stages.get(name)).get("status") == "ok"]
                failed = [desc for name, desc in STAGES.items()
                          if object_value(stages.get(name)).get("status") == "failed"]
                line = f"{site} {stamp(event_at)} #{ident}"
                if done:
                    line += f"，已核验：{'、'.join(done)}"
                if failed:
                    line += f"；失败：{'、'.join(failed)}"
                facts.append(f"{label}：{line}")
        else:
            overdue = counts(data.get("overdue"))
            due = counts(data.get("due_soon"))
            if overdue is None or due is None:
                unknown.append(f"{label}数量未核验")
            else:
                facts.append(f"{label}：逾期 {overdue} 项，三天内到期 {due} 项")
    return facts, unknown


def build_messages(snapshot, now, brief_type):
    """Build the chat messages sent to Grok."""
    facts, unknown = summarize(snapshot, now)
    kind = "早报" if brief_type == "morning" else "晚报"
    lines = [f"快照时间（北京时间）：{stamp(now)}", f"请写一段家庭{kind}。"]
    if facts:
        lines.append("已核验的事实：")
        lines.extend(f"- {item}" for item in facts)
    if unknown:
        lines.append("未核验的项（不要对这些内容做任何推断）：")
        lines.extend(f"- {item}" for item in unknown)
    if not facts and not unknown:
        lines.append("快照中没有任何可用事实。")
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def call_grok(messages, model, api_key):
    """Call the xAI chat completions API and return the brief text."""
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.3,
    }).encode("utf-8")
    request = urllib.request.Request(
        API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"Grok API 返回 HTTP {exc.code}：{detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 Grok API：{exc.reason}") from exc
    try:
        return body["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, AttributeError) as exc:
        raise RuntimeError(f"Grok API 返回了无法解析的响应：{json.dumps(body)[:500]}") from exc


def main(argv=None):
    cli = argparse.ArgumentParser(
        description="用 Grok 根据家庭状态快照写一段中文早报/晚报（只发送聚合事实，不含人名与凭据）。",
    )
    cli.add_argument("snapshot", type=Path, help="本地状态快照 JSON 文件（与 deploy/readonly-butler/sample.json 同格式）")
    cli.add_argument("--type", dest="brief_type", choices=("morning", "evening"),
                     default="morning", help="简报类型：morning 早报（默认），evening 晚报")
    cli.add_argument("--model", default=None,
                     help="Grok 模型名，默认取环境变量 GROK_MODEL，未设置则为 grok-4")
    cli.add_argument("--dry-run", action="store_true",
                     help="只打印将要发送给 Grok 的请求内容，不真的调用 API")
    cli.add_argument("--as-of", default=None,
                     help="以此时刻（带时区的 ISO 时间，如 2026-12-05T08:35:00+08:00）作为“现在”，用于可重复测试")
    args = cli.parse_args(argv)
    try:
        snapshot = load_snapshot(args.snapshot)
    except ValueError as exc:
        cli.exit(2, f"{exc}\n")
    try:
        now = datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(timezone.utc)
    except ValueError:
        cli.exit(2, "--as-of 需要带时区的 ISO 时间，例如 2026-12-05T08:35:00+08:00\n")
    if now.utcoffset() is None:
        cli.exit(2, "--as-of 需要带时区的 ISO 时间，例如 2026-12-05T08:35:00+08:00\n")
    model = args.model or os.environ.get("GROK_MODEL", DEFAULT_MODEL)
    messages = build_messages(snapshot, now, args.brief_type)
    if args.dry_run:
        print(json.dumps({"model": model, "messages": messages},
                         ensure_ascii=False, indent=2))
        print("\n-- dry-run：未调用 Grok API --", file=sys.stderr)
        return 0
    api_key = os.environ.get("GROK_API_KEY", "").strip()
    if not api_key:
        print(
            "未设置 GROK_API_KEY，无法调用 Grok API。\n"
            "获取 Key：https://console.x.ai/ ，然后执行：\n"
            '  export GROK_API_KEY="xai-..."\n'
            "或先用 --dry-run 只查看将要发送的提示词，不调用 API。",
            file=sys.stderr,
        )
        return 1
    try:
        print(call_grok(messages, model, api_key))
    except RuntimeError as exc:
        cli.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
