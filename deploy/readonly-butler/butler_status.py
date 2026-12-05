"""Read-only, offline renderer for the household attention snapshot."""
import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
MAX_INPUT = 256 * 1024
SOURCES = {
    "services": ("巡检", 900),
    "backup": ("云端节点备份", 900),
    "door": ("门禁", 900),
    "inbox": ("Inbox 待办", 900),
}
PROBES = {"door_ha": "门禁／HA", "contact_site_b": "副宅门磁", "hik401": "海康 04 取帧"}
STAGES = {"event": "门磁触发", "recording": "录像", "notification": "通知"}
DOOR_SITE = {"site_a": "主宅", "site_b": "副宅"}


def utc_time(value):
    if type(value) is int and 0 <= value <= 253402271999:
        return datetime.fromtimestamp(value, timezone.utc)
    return None


def stamp(value):
    return value.astimezone(TZ).strftime("%m-%d %H:%M:%S")


def counts(value):
    return value if type(value) is int and 0 <= value <= 100000 else None


def object_value(value):
    return value if isinstance(value, dict) else {}


def render(snapshot, now, *, include_details=True):
    if now.utcoffset() is None:
        raise ValueError("reference time must include timezone")
    alerts, unknown, details = [], [], []
    for source, (label, max_age) in SOURCES.items():
        data = object_value(snapshot.get(source))
        observed = utc_time(data.get("observed_at"))
        if observed is None or observed > now + timedelta(seconds=30):
            unknown.append(label + "无可用时间戳")
            continue
        tag = f"{label} {stamp(observed)}"
        if (now-observed).total_seconds() > max_age:
            unknown.append(f"{label}数据已过期（{stamp(observed)}）")
            continue
        if source == "services":
            checks = object_value(data.get("checks"))
            for key, name in PROBES.items():
                check = object_value(checks.get(key))
                value = check.get("ok")
                success = utc_time(check.get("last_ok"))
                last = f"，最近成功 {stamp(success)}" if success and success <= observed else ""
                if value is False:
                    alerts.append(f"{name}巡检失败（{tag}{last}）")
                elif value is True:
                    details.append(f"{name}巡检通过（{tag}{last}）")
                else:
                    unknown.append(f"{name}未核验（{tag}）")
        elif source == "backup":
            accepted = utc_time(data.get("latest_received_at"))
            if accepted and accepted > observed:
                unknown.append(f"备份收件时间异常（{tag}）")
                continue
            local = observed.astimezone(TZ)
            expected = local.date() - timedelta(days=(local.hour, local.minute) < (4, 30))
            if accepted and accepted.astimezone(TZ).date() >= expected:
                details.append(f"云端节点已收到备份（{stamp(accepted)}，不代表已恢复验证）")
            elif data.get("receipt_verified") is True:
                last = stamp(accepted) if accepted else "无历史收件时间"
                alerts.append(f"云端节点应收备份未收到（{tag}，最近：{last}）")
            else:
                unknown.append(f"云端节点备份收件状态未核验（{tag}）")
        elif source == "door":
            sites = object_value(data.get("sites"))
            for key, site in DOOR_SITE.items():
                entry = object_value(sites.get(key))
                ident = counts(entry.get("event_number"))
                event_at = utc_time(entry.get("event_at"))
                if ident is None or event_at is None or event_at > observed:
                    unknown.append(f"{site}没有可核验的近期事件（{tag}）")
                    continue
                if (observed-event_at).total_seconds() > 86400:
                    unknown.append(f"{site}近 24 小时无可核验事件（{tag}）")
                    continue
                when = f"{site} {stamp(event_at)} # {ident}"
                evidence = object_value(entry.get("stages"))
                for name, description in STAGES.items():
                    stage = object_value(evidence.get(name))
                    result = stage.get("status")
                    at = utc_time(stage.get("at"))
                    if result not in ("ok", "failed") or not at or not event_at <= at <= observed:
                        unknown.append(f"{when} {description}未核验")
                    elif stage.get("basis") == "observed":
                        target = alerts if result == "failed" else details
                        verdict = "失败" if result == "failed" else "已核验"
                        target.append(f"{when} {description}{verdict}（核对时间 {stamp(at)}）")
                    elif result == "failed":
                        alerts.append(f"{when} {description}失败（{stamp(at)}）")
                    else:
                        details.append(f"{when} {description}已核验（{stamp(at)}）")
        else:
            overdue = counts(data.get("overdue"))
            due = counts(data.get("due_soon"))
            if overdue is None or due is None:
                unknown.append(f"待办数量未核验（{tag}）")
            elif overdue or due:
                alerts.append(f"Inbox 有 {overdue} 项已逾期，{due} 项三天内到期（{tag}）")
            else:
                details.append(f"Inbox 无逾期或三天内到期事项（{tag}）")
    header = f"家庭管家｜{stamp(now)}（北京时间）"
    summary = ["需要处理："] + [f"• {item}" for item in alerts] if alerts else ["已核验的项目未发现需要立即处理的异常。"]
    summary += ["未核验："] + [f"• {item}" for item in unknown] if unknown else []
    if include_details and details:
        summary += ["已确认："] + [f"• {item}" for item in details]
    elif not include_details:
        summary.append("完整巡检请发「管家详情」。")
    return "\n".join([header, *summary])


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("snapshot", type=Path, help="local allowlisted JSON export")
    cli.add_argument("--as-of", help="timezone-aware ISO timestamp for repeatable testing")
    args = cli.parse_args()
    try:
        with args.snapshot.open("rb") as file:
            raw = file.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("too large")
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            raise ValueError("unsupported schema")
        now = datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(timezone.utc)
        print(render(data, now))
    except (OSError, ValueError, OverflowError, RecursionError):
        cli.exit(2, "无法读取或核验状态快照；不推断家庭状态。\n")


if __name__ == "__main__":
    main()
