import argparse
import concurrent.futures
import datetime
import json
import os
import pathlib
import sys
import time

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import curate_book_sources as cbs
import verify_serial_all as vsa
import weekly_verify_sources as wvs


DEFAULT_CONFIG = {
    "fallback_books": [],
    "max_books": 2,
    "weekly_freshness_ratio": 0.75,
    "monthly_min_enabled": 40,
    "monthly_target_enabled": 65,
    "monthly_max_add": 15,
}


def plan_replenishment(
    prod_sources: list[dict],
    curated_jingpin: list[dict],
    curated_backup: list[dict],
    min_enabled: int = 40,
    target_enabled: int = 65,
    max_add: int = 15,
    force_apply: bool = False,
    simulate_enabled: int | None = None,
) -> dict:
    """Decide whether production needs auto-replenishment and select top non-duplicate sources."""
    existing_urls = {
        vsa.norm_url(s.get("bookSourceUrl", ""))
        for s in prod_sources
        if isinstance(s, dict) and vsa.norm_url(s.get("bookSourceUrl", ""))
    }
    actual_enabled = sum(
        1
        for s in prod_sources
        if isinstance(s, dict)
        and s.get("enabled", True) is not False
        and not wvs.is_light_novel_source(s)
        and vsa.norm_url(s.get("bookSourceUrl", ""))
    )
    prod_enabled_count = simulate_enabled if simulate_enabled is not None else actual_enabled

    if not force_apply and prod_enabled_count >= min_enabled:
        return {
            "prod_enabled_count": prod_enabled_count,
            "actual_enabled_count": actual_enabled,
            "should_apply": False,
            "selected_sources": [],
            "reason": f"现有有效普通源 {prod_enabled_count} ≥ 阈值 {min_enabled}，无需自动进补",
        }

    needed = max(0, target_enabled - prod_enabled_count)
    if force_apply and needed == 0:
        needed = max_add
    quota = min(max_add, needed) if max_add > 0 else 0

    selected: list[dict] = []
    seen = set(existing_urls)
    for src in list(curated_jingpin) + list(curated_backup):
        if len(selected) >= quota:
            break
        if not isinstance(src, dict):
            continue
        nu = vsa.norm_url(src.get("bookSourceUrl", ""))
        if not nu or nu in seen:
            continue
        seen.add(nu)
        item = dict(src)
        item["enabled"] = True
        selected.append(item)

    reason = (
        f"强制进补模式（当前 {prod_enabled_count}）"
        if force_apply
        else f"现有有效普通源 {prod_enabled_count} < 阈值 {min_enabled}，触发自动进补（目标 {target_enabled}，上限 {max_add}）"
    )
    return {
        "prod_enabled_count": prod_enabled_count,
        "actual_enabled_count": actual_enabled,
        "should_apply": bool(selected),
        "selected_sources": selected,
        "reason": reason,
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="30-day isolated sandbox source discovery and auto-replenishment.")
    parser.add_argument("--prod-base", default=os.environ.get("READER_BASE", "http://127.0.0.1:4396/reader3"))
    parser.add_argument("--sandbox-base", default=os.environ.get("READER_SANDBOX_BASE", "http://127.0.0.1:14396/reader3"))
    parser.add_argument("--config", default=str(wvs.resolve_default_config_path()))
    parser.add_argument("--state-dir", default=os.environ.get("READER_STATE_DIR", "./automation"))
    parser.add_argument("--http-workers", type=int, default=20)
    parser.add_argument("--api-workers", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=8)
    parser.add_argument("--limit-candidates", type=int, default=0, help="Limit alive incremental candidates tested in sandbox (0 = all)")
    parser.add_argument("--allow-fake-ip", action="store_true", help="Allow 198.18.0.0/15 fake-ip DNS responses for transparent proxy environments")
    parser.add_argument("--force-apply", action="store_true", help="Apply top curated sources even if prod_enabled >= min_enabled")
    parser.add_argument("--simulate-enabled", type=int, default=None, help="Override prod_enabled count in dry-run tests")
    parser.add_argument("--webhook-url", default=os.environ.get("READER_NOTIFY_WEBHOOK", ""))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-notify", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    t0 = time.perf_counter()
    prod_base = args.prod_base.rstrip("/")
    sandbox_base = args.sandbox_base.rstrip("/")
    if args.simulate_enabled is not None and not args.dry_run:
        raise SystemExit("ERROR: --simulate-enabled can only be used with --dry-run.")
    if vsa.norm_url(sandbox_base) == vsa.norm_url(prod_base):
        raise SystemExit("ERROR: --sandbox-base must not point to --prod-base.")
    state_dir = pathlib.Path(args.state_dir)
    reports_dir = state_dir / "reports"
    backups_dir = state_dir / "backups"
    state_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    cfg = dict(DEFAULT_CONFIG)
    cfg.update(wvs.load_config(pathlib.Path(args.config)))
    ssl_ctx = vsa.build_ssl_context(False)

    shelf_res = vsa.http_get_json(f"{prod_base}/getBookshelf", timeout=args.timeout, ssl_ctx=ssl_ctx)
    if not isinstance(shelf_res, dict) or shelf_res.get("isSuccess") is not True or not isinstance(shelf_res.get("data"), list):
        raise RuntimeError(f"prod getBookshelf failed: {shelf_res}")
    shelf_items = shelf_res["data"]
    serial_books = wvs.select_benchmark_books(
        shelf_items,
        cfg.get("fallback_books") or [],
        max_books=int(cfg.get("max_books") or 2),
    )
    if not serial_books:
        raise RuntimeError("No benchmark books available. Add books to shelf or configure benchmark_books.json.")

    prod_res = vsa.http_get_json(f"{prod_base}/getBookSources", timeout=15, ssl_ctx=ssl_ctx)
    if not isinstance(prod_res, dict) or prod_res.get("isSuccess") is not True or not isinstance(prod_res.get("data"), list):
        raise RuntimeError(f"prod getBookSources failed: {prod_res}")
    prod_sources = prod_res["data"]
    existing_urls = {
        vsa.norm_url(s.get("bookSourceUrl", ""))
        for s in prod_sources
        if isinstance(s, dict) and vsa.norm_url(s.get("bookSourceUrl", ""))
    }

    all_entries = []
    feed_counts = {}
    for feed_name, urls in cbs.EXTERNAL_FEEDS:
        loaded = None
        for u in urls:
            try:
                data = cbs.http_get_json(u, timeout=20, ssl_ctx=ssl_ctx)
                if isinstance(data, list):
                    loaded = data
                    break
            except Exception as exc:
                print(f"  [WARN] {feed_name} failed ({u}): {exc}")
        feed_counts[feed_name] = len(loaded) if loaded else 0
        if loaded:
            for it in loaded:
                if isinstance(it, dict):
                    all_entries.append({"origin_feed": feed_name, "item": it})

    deduped, filtered_out = cbs.deduplicate_entries(all_entries, protected_origins=set())
    incremental = [c for c in deduped if c["norm_url"] not in existing_urls]
    print(f"Feeds fetched={sum(feed_counts.values())}, deduped={len(deduped)}, incremental_new={len(incremental)} (filtered={filtered_out})")

    http_alive = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.http_workers) as pool:
        futs = [pool.submit(cbs.probe_http, c, 6, ssl_ctx, False, args.allow_fake_ip) for c in incremental]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            if res["http_ok"]:
                http_alive.append(res)

    http_alive.sort(
        key=lambda x: (-max((cbs.SOURCE_PRIORITY.get(f, 0) for f in x.get("feeds", set())), default=0), x["norm_url"])
    )
    if args.limit_candidates and args.limit_candidates > 0:
        http_alive = http_alive[: args.limit_candidates]

    light_novels, normal_items = [], []
    for res in http_alive:
        it = res["item"]
        if wvs.is_light_novel_source(it):
            light_novels.append(it)
        else:
            normal_items.append(it)

    print(f"HTTP alive incremental={len(http_alive)} (normal={len(normal_items)}, light={len(light_novels)})")

    results_map = {}
    if normal_items:
        to_import = [{**it, "enabled": True} for it in normal_items]
        for i in range(0, len(to_import), 150):
            batch = to_import[i : i + 150]
            r = vsa.http_post_json(f"{sandbox_base}/saveBookSources", batch, timeout=30, ssl_ctx=ssl_ctx)
            if not isinstance(r, dict) or r.get("isSuccess") is not True:
                raise RuntimeError(f"sandbox saveBookSources failed: {r}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.api_workers) as pool:
            futs = [
                pool.submit(vsa.test_one_source, it, sandbox_base, serial_books, args.timeout, ssl_ctx)
                for it in normal_items
            ]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                results_map[res["norm_url"]] = res

    baseline_ref: dict[str, int] = {}
    ref_file = state_dir / "latest_benchmark_ref.json"
    if ref_file.exists():
        try:
            ref_payload = json.loads(ref_file.read_text(encoding="utf-8"))
            if isinstance(ref_payload, dict) and isinstance(ref_payload.get("ref_chapters"), dict):
                baseline_ref = {str(k): int(v or 0) for k, v in ref_payload["ref_chapters"].items()}
        except Exception as exc:
            print(f"  [WARN] Failed to load {ref_file}: {exc}")

    outcome = vsa.classify_and_filter(
        normal_items=normal_items,
        light_novels=light_novels,
        results_map=results_map,
        shelf_origins=set(),
        serial_books=serial_books,
        freshness_ratio=float(cfg.get("weekly_freshness_ratio") or 0.75),
        ref_chapters_override=baseline_ref,
    )
    curated_jp = [x[1] for x in outcome["jingpin"]]
    curated_bk = [x[1] for x in outcome["backup"]]
    curated_ln = outcome["light_novels"]
    all_candidates = curated_jp + curated_bk + curated_ln

    min_enabled = int(cfg["monthly_min_enabled"]) if cfg.get("monthly_min_enabled") is not None else 40
    target_enabled = int(cfg["monthly_target_enabled"]) if cfg.get("monthly_target_enabled") is not None else 65
    max_add = int(cfg["monthly_max_add"]) if cfg.get("monthly_max_add") is not None else 15
    plan = plan_replenishment(
        prod_sources=prod_sources,
        curated_jingpin=curated_jp,
        curated_backup=curated_bk,
        min_enabled=min_enabled,
        target_enabled=target_enabled,
        max_add=max_add,
        force_apply=args.force_apply,
        simulate_enabled=args.simulate_enabled,
    )

    applied_count = 0
    if plan["should_apply"] and plan["selected_sources"]:
        if not args.dry_run:
            bk_path = wvs.backup_sources(prod_sources, backups_dir)
            print(f"Saved pre-replenish backup: {bk_path}")
            res = vsa.http_post_json(
                f"{prod_base}/saveBookSources",
                plan["selected_sources"],
                timeout=30,
                ssl_ctx=ssl_ctx,
            )
            if not isinstance(res, dict) or res.get("isSuccess") is not True:
                raise RuntimeError(f"prod saveBookSources replenish failed: {res}")
        applied_count = len(plan["selected_sources"])

    elapsed = round(time.perf_counter() - t0, 1)
    month_tag = datetime.datetime.now().strftime("%Y%m")
    mode_tag = "（演练 dry-run）" if args.dry_run else ""
    ref_str = "、".join(f"《{bk}》{outcome['ref_chapters'].get(bk, 0)}章" for bk in serial_books)
    lines = [
        f"书库 30 天沙盒扩源月报{mode_tag}",
        f"基准书：{ref_str}",
        f"增量实测：{len(http_alive)} 个（普通 {len(normal_items)} / 轻小说 {len(light_novels)}），耗时 {elapsed}s",
        f"沙盒精选：精品 {len(curated_jp)} ｜ 备用 {len(curated_bk)} ｜ 轻小说 {len(curated_ln)}",
        f"生产状态：{plan['reason']}",
    ]
    if plan["should_apply"]:
        names = "、".join(str(s.get("bookSourceName") or "") for s in plan["selected_sources"][:8])
        suffix = f" 等{applied_count}个" if applied_count > 8 else ""
        action_word = "计划进补" if args.dry_run else "已自动进补"
        lines.append(f"{action_word} {applied_count} 个新源：{names}{suffix}")
    report_text = "\n".join(lines)
    print(report_text)

    if not args.dry_run:
        (reports_dir / f"candidates_{month_tag}.json").write_text(
            json.dumps(all_candidates, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (reports_dir / f"monthly_report_{month_tag}.md").write_text(report_text + "\n", encoding="utf-8")
        if not args.no_notify and args.webhook_url:
            ok = wvs.send_webhook(report_text, args.webhook_url)
            print(f"Webhook notify sent={ok}")


if __name__ == "__main__":
    main()
