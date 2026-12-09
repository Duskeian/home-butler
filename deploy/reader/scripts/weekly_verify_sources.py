import argparse
import concurrent.futures
import datetime
import json
import os
import pathlib
import sys
import time
import urllib.request

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import verify_serial_all as vsa


DEFAULT_CONFIG = {
    "fallback_books": [],
    "max_books": 2,
    "weekly_fail_threshold": 2,
    "weekly_freshness_ratio": 0.75,
}


def resolve_default_config_path() -> pathlib.Path:
    cfg_dir = SCRIPT_DIR.parent / "config"
    primary = cfg_dir / "benchmark_books.json"
    if primary.exists():
        return primary
    return cfg_dir / "benchmark_books.example.json"


def load_config(config_path: pathlib.Path | None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if config_path and config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception as exc:
            print(f"[WARN] Failed to load config {config_path}: {exc}")
    return cfg


def is_light_novel_source(item: dict) -> bool:
    name = str(item.get("bookSourceName") or "")
    url = str(item.get("bookSourceUrl") or "")
    group = str(item.get("bookSourceGroup") or "")
    return bool(
        "轻小说" in group
        or vsa.LIGHT_NOVEL_RE.search(name)
        or vsa.LIGHT_NOVEL_RE.search(url)
    )


def select_benchmark_books(
    bookshelf_items: list[dict],
    fallback_books: list[str],
    max_books: int = 2,
) -> list[str]:
    """Select active serial titles from bookshelf first, topped up with fallback_books."""
    chosen: list[str] = []
    seen: set[str] = set()

    sorted_shelf = sorted(
        [b for b in bookshelf_items if isinstance(b, dict)],
        key=lambda b: int(b.get("durChapterTime") or b.get("latestChapterTime") or 0),
        reverse=True,
    )
    for b in sorted_shelf:
        name = str(b.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        chosen.append(name)
        if len(chosen) >= max_books:
            return chosen

    for fb in fallback_books:
        name = str(fb or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        chosen.append(name)
        if len(chosen) >= max_books:
            break
    return chosen


def evaluate_weekly_health(
    sources: list[dict],
    results_map: dict[str, dict],
    shelf_origins: set[str],
    prev_state: dict[str, dict],
    serial_books: list[str],
    freshness_ratio: float = 0.75,
    fail_threshold: int = 2,
) -> dict:
    """Evaluate weekly serial health and compute sources to watch or disable."""
    active_normal = [
        s
        for s in sources
        if isinstance(s, dict)
        and s.get("enabled", True) is not False
        and not is_light_novel_source(s)
        and vsa.norm_url(s.get("bookSourceUrl", ""))
    ]
    already_disabled = [
        s for s in sources if isinstance(s, dict) and s.get("enabled", True) is False
    ]
    skipped_light = [
        s
        for s in sources
        if isinstance(s, dict) and s.get("enabled", True) is not False and is_light_novel_source(s)
    ]

    active_urls = {vsa.norm_url(s.get("bookSourceUrl", "")) for s in active_normal}
    ref_chapters = vsa.compute_ref_chapters(results_map, serial_books, active_urls=active_urls)

    if not any(v > 0 for v in ref_chapters.values()):
        return {
            "aborted": True,
            "reason": "zero_benchmark_hits",
            "ref_chapters": ref_chapters,
            "new_state": dict(prev_state),
            "healthy": [],
            "watching": [],
            "to_disable": [],
            "shelf_warnings": [],
            "skipped_light": skipped_light,
            "already_disabled": already_disabled,
        }

    new_state = {
        k: dict(v) for k, v in prev_state.items() if isinstance(k, str) and isinstance(v, dict)
    }
    healthy = []
    watching = []
    to_disable = []
    shelf_warnings = []
    now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for src in active_normal:
        nu = vsa.norm_url(src.get("bookSourceUrl", ""))
        name = str(src.get("bookSourceName") or nu)
        rec = results_map.get(nu, {})
        serial = rec.get("serial") or {}

        best_ratio = 0.0
        best_detail = ""
        for bk, info in serial.items():
            ref = ref_chapters.get(bk) or 0
            if ref <= 0:
                continue
            ratio = info.get("chapters", 0) / ref
            if ratio > best_ratio:
                best_ratio = ratio
                best_detail = f"《{bk}》{info.get('chapters', 0)}/{ref}章"

        is_ok = bool(serial) and best_ratio >= freshness_ratio
        prev_entry = new_state.get(nu) or {}
        prev_fails = int(prev_entry.get("consecutive_fails") or 0)

        if is_ok:
            new_state[nu] = {
                "name": name,
                "consecutive_fails": 0,
                "last_status": "healthy",
                "last_detail": best_detail,
                "updated_at": now_iso,
            }
            healthy.append({"url": nu, "name": name, "detail": best_detail})
            continue

        fails = prev_fails + 1
        reason = best_detail if serial else ("请求超时/异常" if rec.get("transient_error") else "未搜到基准书")
        is_shelf = nu in shelf_origins
        new_state[nu] = {
            "name": name,
            "consecutive_fails": fails,
            "last_status": "shelf_warn" if is_shelf else ("disabled" if fails >= fail_threshold else "watching"),
            "last_detail": reason,
            "updated_at": now_iso,
        }

        if is_shelf:
            shelf_warnings.append({"url": nu, "name": name, "fails": fails, "reason": reason})
        elif fails >= fail_threshold:
            updated_src = dict(src)
            updated_src["enabled"] = False
            to_disable.append({"url": nu, "name": name, "fails": fails, "reason": reason, "source": updated_src})
        else:
            watching.append({"url": nu, "name": name, "fails": fails, "reason": reason})

    return {
        "aborted": False,
        "reason": "ok",
        "ref_chapters": ref_chapters,
        "new_state": new_state,
        "healthy": healthy,
        "watching": watching,
        "to_disable": to_disable,
        "shelf_warnings": shelf_warnings,
        "skipped_light": skipped_light,
        "already_disabled": already_disabled,
    }


def backup_sources(all_sources: list[dict], backups_dir: pathlib.Path, keep: int = 8) -> pathlib.Path:
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = backups_dir / f"bookSource.{ts}.json"
    out_path.write_text(json.dumps(all_sources, ensure_ascii=False, indent=2), encoding="utf-8")
    existing = sorted(backups_dir.glob("bookSource.*.json"), key=lambda p: p.name, reverse=True)
    for old in existing[keep:]:
        try:
            old.unlink()
        except OSError:
            pass
    return out_path


def send_webhook(message: str, webhook_url: str) -> bool:
    url = (webhook_url or "").strip()
    if not url:
        return False
    try:
        payload = json.dumps({"text": message}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        print(f"[WARN] Webhook notification failed: {exc}")
        return False


def format_report_lines(serial_books: list[str], outcome: dict, elapsed: float, dry_run: bool) -> list[str]:
    mode_tag = "（演练 dry-run）" if dry_run else ""
    ref_str = "、".join(f"《{bk}》{outcome['ref_chapters'].get(bk, 0)}章" for bk in serial_books)
    lines = [
        f"书库 7 天周检报告{mode_tag}",
        f"基准书：{ref_str}",
        f"正常：{len(outcome['healthy'])} ｜ 观察(首周异常)：{len(outcome['watching'])} ｜ 新停用(连续2周异常)：{len(outcome['to_disable'])}",
        f"轻小说免检：{len(outcome['skipped_light'])} ｜ 已禁用历史源：{len(outcome['already_disabled'])} ｜ 耗时：{elapsed}s",
    ]
    if outcome["to_disable"]:
        names = "、".join(x["name"] for x in outcome["to_disable"][:8])
        suffix = f" 等{len(outcome['to_disable'])}个" if len(outcome["to_disable"]) > 8 else ""
        lines.append(f"本次停用：{names}{suffix}")
    if outcome["watching"]:
        names = "、".join(f"{x['name']}({x['reason']})" for x in outcome["watching"][:5])
        suffix = f" 等{len(outcome['watching'])}个" if len(outcome["watching"]) > 5 else ""
        lines.append(f"观察名单：{names}{suffix}")
    if outcome["shelf_warnings"]:
        names = "、".join(f"{x['name']}({x['reason']})" for x in outcome["shelf_warnings"])
        lines.append(f"⚠️ 书架在读源波动（已免疫保底）：{names}")
    return lines


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="7-day scheduled book source verification for Reader.")
    parser.add_argument("--reader-base", default=os.environ.get("READER_BASE", "http://127.0.0.1:4396/reader3"))
    parser.add_argument("--config", default=str(resolve_default_config_path()))
    parser.add_argument("--state-dir", default=os.environ.get("READER_STATE_DIR", "./automation"))
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=8)
    parser.add_argument("--webhook-url", default=os.environ.get("READER_NOTIFY_WEBHOOK", ""))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-notify", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    t0 = time.perf_counter()
    reader_base = args.reader_base.rstrip("/")
    state_dir = pathlib.Path(args.state_dir)
    reports_dir = state_dir / "reports"
    backups_dir = state_dir / "backups"
    state_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    cfg = load_config(pathlib.Path(args.config))
    ssl_ctx = vsa.build_ssl_context(False)

    shelf_res = vsa.http_get_json(f"{reader_base}/getBookshelf", timeout=args.timeout, ssl_ctx=ssl_ctx)
    if not isinstance(shelf_res, dict) or shelf_res.get("isSuccess") is not True or not isinstance(shelf_res.get("data"), list):
        raise RuntimeError(f"getBookshelf failed: {shelf_res}")
    shelf_items = shelf_res["data"]
    shelf_origins = {
        vsa.norm_url(b["origin"])
        for b in shelf_items
        if isinstance(b, dict) and b.get("origin") and vsa.norm_url(b["origin"])
    }
    serial_books = select_benchmark_books(
        shelf_items,
        cfg.get("fallback_books") or [],
        max_books=int(cfg.get("max_books") or 2),
    )
    if not serial_books:
        raise RuntimeError("No benchmark books available. Add books to shelf or configure benchmark_books.json.")

    src_res = vsa.http_get_json(f"{reader_base}/getBookSources", timeout=15, ssl_ctx=ssl_ctx)
    if not isinstance(src_res, dict) or src_res.get("isSuccess") is not True or not isinstance(src_res.get("data"), list):
        raise RuntimeError(f"getBookSources failed: {src_res}")
    all_sources = src_res["data"]

    to_test = [
        s
        for s in all_sources
        if isinstance(s, dict)
        and s.get("enabled", True) is not False
        and not is_light_novel_source(s)
        and vsa.norm_url(s.get("bookSourceUrl", ""))
    ]

    print(f"Weekly check start: benchmark={serial_books}, active_normal={len(to_test)}, shelf_origins={len(shelf_origins)}")
    results_map: dict[str, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [
            pool.submit(vsa.test_one_source, item, reader_base, serial_books, args.timeout, ssl_ctx)
            for item in to_test
        ]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            results_map[res["norm_url"]] = res

    state_file = state_dir / "health_state.json"
    prev_state = {}
    if state_file.exists():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev_state = loaded
        except Exception:
            prev_state = {}

    outcome = evaluate_weekly_health(
        sources=all_sources,
        results_map=results_map,
        shelf_origins=shelf_origins,
        prev_state=prev_state,
        serial_books=serial_books,
        freshness_ratio=float(cfg.get("weekly_freshness_ratio") or 0.75),
        fail_threshold=int(cfg.get("weekly_fail_threshold") or 2),
    )
    elapsed = round(time.perf_counter() - t0, 1)

    if outcome["aborted"]:
        msg = f"书库 7 天周检中止：基准书 {serial_books} 均无命中，疑为网络波动，本次未改动任何书源。"
        print(msg)
        if not args.dry_run and not args.no_notify:
            send_webhook(msg, args.webhook_url)
        return

    if not args.dry_run:
        if outcome["to_disable"]:
            bk_path = backup_sources(all_sources, backups_dir)
            print(f"Saved pre-disable backup: {bk_path}")
            payload = [x["source"] for x in outcome["to_disable"]]
            res = vsa.http_post_json(f"{reader_base}/saveBookSources", payload, timeout=30, ssl_ctx=ssl_ctx)
            if not isinstance(res, dict) or res.get("isSuccess") is not True:
                raise RuntimeError(f"saveBookSources disable failed: {res}")
            print(f"Disabled {len(payload)} consecutive-failing sources.")
        state_file.write_text(json.dumps(outcome["new_state"], ensure_ascii=False, indent=2), encoding="utf-8")
        ref_file = state_dir / "latest_benchmark_ref.json"
        ref_file.write_text(
            json.dumps(
                {
                    "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "ref_chapters": outcome["ref_chapters"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    lines = format_report_lines(serial_books, outcome, elapsed, args.dry_run)
    report_text = "\n".join(lines)
    print(report_text)

    if not args.dry_run:
        day_tag = datetime.datetime.now().strftime("%Y%m%d")
        (reports_dir / f"weekly_report_{day_tag}.md").write_text(report_text + "\n", encoding="utf-8")
        if not args.no_notify and args.webhook_url:
            ok = send_webhook(report_text, args.webhook_url)
            print(f"Webhook notify sent={ok}")


if __name__ == "__main__":
    main()
