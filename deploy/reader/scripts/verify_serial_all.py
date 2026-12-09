import argparse
import concurrent.futures
import datetime
import json
import os
import pathlib
import re
import ssl
import statistics
import time
import urllib.parse
import urllib.request

LIGHT_NOVEL_RE = re.compile(r"(轻小说|哔哩轻|bilinovel|linovelib|刺猬猫|sf轻|轻库|esj|真白萌)", re.I)


def build_ssl_context(insecure: bool = False) -> ssl.SSLContext:
    if insecure:
        return ssl._create_unverified_context()
    return ssl.create_default_context()


def http_get_json(url: str, timeout: int = 8, ssl_ctx: ssl.SSLContext | None = None):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def http_post_json(url: str, payload, timeout: int = 30, ssl_ctx: ssl.SSLContext | None = None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def norm_url(raw_url: str) -> str:
    s = (raw_url or "").strip()
    if not s:
        return ""
    try:
        p = urllib.parse.urlsplit(s)
    except Exception:
        return ""
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return ""
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))


def load_shelf_origins(reader_base: str, timeout: int = 8, ssl_ctx=None) -> set[str]:
    res = http_get_json(f"{reader_base}/getBookshelf", timeout=timeout, ssl_ctx=ssl_ctx)
    if not isinstance(res, dict) or res.get("isSuccess") is not True or not isinstance(res.get("data"), list):
        raise RuntimeError(f"getBookshelf returned invalid/failed payload: {res}")
    origins = set()
    for b in res["data"]:
        if isinstance(b, dict) and b.get("origin"):
            nu = norm_url(b["origin"])
            if nu:
                origins.add(nu)
    return origins


def test_one_source(
    item: dict,
    reader_base: str,
    serial_books: list[str],
    timeout: int = 8,
    ssl_ctx=None,
) -> dict:
    s_url = item["bookSourceUrl"]
    s_name = str(item.get("bookSourceName") or "")
    nu = norm_url(s_url)
    serial = {}
    had_transient_error = False

    for book_key in serial_books:
        q = urllib.parse.urlencode({"key": book_key, "bookSourceUrl": s_url, "page": 1})
        t0 = time.perf_counter()
        try:
            res = http_get_json(f"{reader_base}/searchBook?{q}", timeout=timeout, ssl_ctx=ssl_ctx)
            s_ms = int((time.perf_counter() - t0) * 1000)
        except Exception:
            had_transient_error = True
            continue

        if not (res.get("isSuccess") and isinstance(res.get("data"), list)):
            continue

        exact = [
            b
            for b in res["data"]
            if isinstance(b, dict) and b.get("bookUrl") and book_key in str(b.get("name") or "")
        ]
        strict = [b for b in exact if str(b.get("name") or "").strip() == book_key]
        chosen = strict[0] if strict else (exact[0] if exact else None)
        if not chosen:
            continue

        b_url = chosen["bookUrl"]
        q2 = urllib.parse.urlencode({"url": b_url, "bookSourceUrl": s_url})
        ch_count = 0
        latest_title = ""
        toc_ms = 99999
        for attempt in range(2):
            t1 = time.perf_counter()
            try:
                res2 = http_get_json(f"{reader_base}/getChapterList?{q2}", timeout=timeout, ssl_ctx=ssl_ctx)
                toc_ms = int((time.perf_counter() - t1) * 1000)
                if res2.get("isSuccess") and isinstance(res2.get("data"), list) and res2["data"]:
                    ch_count = len(res2["data"])
                    latest_title = str(res2["data"][-1].get("title") or "").strip()
                    break
                err = str(res2.get("errorMsg") or "")
                if "ConcurrentException" in err and attempt == 0:
                    time.sleep(1.0)
                    continue
            except Exception:
                had_transient_error = True
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                break

        if ch_count > 0:
            serial[book_key] = {
                "search_ms": s_ms,
                "toc_ms": toc_ms,
                "chapters": ch_count,
                "latest_title": latest_title,
            }
            if book_key == serial_books[0] and ch_count >= 50:
                break

    return {
        "norm_url": nu,
        "name": s_name,
        "serial": serial,
        "transient_error": had_transient_error and not serial,
    }


def compute_ref_chapters(
    results_map: dict,
    serial_books: list[str],
    active_urls: set[str] | None = None,
) -> dict[str, int]:
    ref_chapters = {}
    for bk in serial_books:
        counts = sorted(
            [
                v["serial"][bk]["chapters"]
                for nu, v in results_map.items()
                if (active_urls is None or nu in active_urls) and bk in v.get("serial", {})
            ],
            reverse=True,
        )
        top5 = counts[:5]
        ref_chapters[bk] = int(statistics.median(top5)) if top5 else 0
    return ref_chapters


def load_scoped_checkpoint(checkpoint_path: pathlib.Path, reader_base: str, serial_books: list[str]) -> dict:
    if not checkpoint_path.exists():
        return {}
    try:
        raw = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict) or "meta" not in raw or "results" not in raw:
        return {}
    meta = raw.get("meta") or {}
    if meta.get("reader_base") != reader_base or meta.get("serial_books") != serial_books:
        return {}
    return {
        k: v
        for k, v in (raw.get("results") or {}).items()
        if isinstance(v, dict) and not v.get("transient_error")
    }


def save_scoped_checkpoint(
    checkpoint_path: pathlib.Path,
    reader_base: str,
    serial_books: list[str],
    results_map: dict,
) -> None:
    payload = {
        "meta": {"reader_base": reader_base, "serial_books": serial_books},
        "results": {k: v for k, v in results_map.items() if not v.get("transient_error")},
    }
    checkpoint_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def classify_and_filter(
    normal_items: list[dict],
    light_novels: list[dict],
    results_map: dict,
    shelf_origins: set[str],
    serial_books: list[str],
    freshness_ratio: float = 0.75,
    ref_chapters_override: dict[str, int] | None = None,
) -> dict:
    active_urls = {norm_url(it.get("bookSourceUrl", "")) for it in normal_items}
    ref_chapters = compute_ref_chapters(results_map, serial_books, active_urls=active_urls)
    if ref_chapters_override:
        for bk in serial_books:
            ref_chapters[bk] = max(ref_chapters.get(bk, 0), int(ref_chapters_override.get(bk, 0) or 0))
    jingpin = []
    backup_protected = []
    backup_other = []
    stale_dropped = []

    for it in normal_items:
        nu = norm_url(it.get("bookSourceUrl", ""))
        rec = results_map.get(nu, {})
        serial = rec.get("serial") or {}
        if not serial:
            if nu in shelf_origins:
                obj = dict(it)
                obj["bookSourceGroup"] = "📚 优质备用"
                obj["enabled"] = True
                obj["weight"] = 110
                backup_protected.append((rec, obj, None))
            continue

        best_bk = None
        best_ratio = -1.0
        best_info = None
        for bk, info in serial.items():
            ref = ref_chapters.get(bk) or 1
            ratio = info["chapters"] / ref
            if ratio > best_ratio:
                best_ratio = ratio
                best_bk = bk
                best_info = info

        info_bundle = {
            "book": best_bk,
            "chapters": best_info["chapters"],
            "ref": ref_chapters.get(best_bk, 0),
            "ratio": best_ratio,
            "latest_title": best_info["latest_title"],
            "search_ms": best_info["search_ms"],
            "toc_ms": best_info["toc_ms"],
        }

        if best_ratio < freshness_ratio and nu not in shelf_origins:
            stale_dropped.append((it, info_bundle))
            continue

        obj = dict(it)
        obj["enabled"] = True
        if (
            best_ratio >= 0.85
            and best_info["search_ms"] <= 4500
            and best_info["toc_ms"] <= 5500
        ):
            obj["bookSourceGroup"] = "🌟 精品书源"
            speed_bonus = max(0, 35 - (best_info["search_ms"] + best_info["toc_ms"]) // 250)
            sync_bonus = int(min(1.05, best_ratio) * 20)
            obj["weight"] = 160 + speed_bonus + sync_bonus
            jingpin.append((it, obj, info_bundle))
        else:
            obj["bookSourceGroup"] = "📚 优质备用"
            obj["weight"] = 110 if nu in shelf_origins else 75
            if nu in shelf_origins:
                backup_protected.append((it, obj, info_bundle))
            else:
                backup_other.append((it, obj, info_bundle))

    jp_protected = [x for x in jingpin if norm_url(x[1].get("bookSourceUrl", "")) in shelf_origins]
    jp_other = [x for x in jingpin if norm_url(x[1].get("bookSourceUrl", "")) not in shelf_origins]
    jp_protected.sort(key=lambda x: (-min(1.0, x[2]["ratio"]), x[2]["search_ms"] + x[2]["toc_ms"]))
    jp_other.sort(key=lambda x: (-min(1.0, x[2]["ratio"]), x[2]["search_ms"] + x[2]["toc_ms"]))
    jingpin = jp_protected + jp_other[: max(0, 80 - len(jp_protected))]

    backup_protected.sort(key=lambda x: -(x[2]["ratio"] if x[2] else 0))
    backup_other.sort(key=lambda x: -(x[2]["ratio"] if x[2] else 0))
    remaining_slots = max(0, 40 - len(backup_protected))
    backup = backup_protected + backup_other[:remaining_slots]

    ln_objs = []
    for ln in light_novels:
        obj = dict(ln)
        obj["bookSourceGroup"] = "🎌 轻小说源"
        obj["enabled"] = True
        obj["weight"] = 85
        ln_objs.append(obj)

    return {
        "ref_chapters": ref_chapters,
        "jingpin": jingpin,
        "backup": backup,
        "light_novels": ln_objs,
        "stale_dropped": stale_dropped,
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Import alive sources to Reader and benchmark them against active ongoing serial novels."
    )
    parser.add_argument(
        "--reader-base",
        default=os.environ.get("READER_BASE", "http://127.0.0.1:4396/reader3"),
        help="Reader3 API base URL (default: $READER_BASE or http://127.0.0.1:4396/reader3)",
    )
    parser.add_argument("--cache-dir", default="./cache", help="Directory containing http_alive.json & checkpoint")
    parser.add_argument("--out-dir", default="./out", help="Output directory for curated JSON and markdown report")
    parser.add_argument(
        "--serial-books",
        default=os.environ.get("READER_SERIAL_BOOKS", ""),
        help="Comma-separated active ongoing serial novel titles (e.g. BookA,BookB)",
    )
    parser.add_argument("--workers", type=int, default=3, help="Max concurrent Reader API workers (default: 3)")
    parser.add_argument("--timeout", type=int, default=8, help="Request timeout in seconds (default: 8)")
    parser.add_argument("--checkpoint-every", type=int, default=60, help="Checkpoint interval (default: 60)")
    parser.add_argument("--freshness-ratio", type=float, default=0.75, help="Min chapter ratio vs median top-5 (default: 0.75)")
    parser.add_argument(
        "--import-to-reader",
        action="store_true",
        help="Explicitly opt in to importing http_alive.json into --reader-base via /saveBookSources before testing (use a disposable test instance)",
    )
    parser.add_argument("--allow-empty-shelf", action="store_true", help="Continue even if getBookshelf fails")
    parser.add_argument("--insecure-ssl", action="store_true", help="Disable SSL verification if needed")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    serial_books = [x.strip() for x in args.serial_books.split(",") if x.strip()]
    if not serial_books:
        raise SystemExit(
            "ERROR: Please provide active ongoing serial titles via --serial-books \"TitleA,TitleB\" "
            "or set $READER_SERIAL_BOOKS."
        )

    reader_base = args.reader_base.rstrip("/")
    cache_dir = pathlib.Path(args.cache_dir)
    out_dir = pathlib.Path(args.out_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    http_alive_path = cache_dir / "http_alive.json"
    checkpoint_path = cache_dir / "serial_checkpoint.json"
    if not http_alive_path.exists():
        raise SystemExit(f"ERROR: {http_alive_path} not found. Run curate_book_sources.py --stage http-only first.")

    ssl_ctx = build_ssl_context(args.insecure_ssl)
    t0 = time.perf_counter()
    alive_items = json.loads(http_alive_path.read_text(encoding="utf-8"))

    try:
        shelf_origins = load_shelf_origins(reader_base, timeout=args.timeout, ssl_ctx=ssl_ctx)
    except Exception as e:
        if not args.allow_empty_shelf:
            raise SystemExit(
                f"ERROR: Could not load shelf origins from {reader_base} ({e}). "
                "Pass --allow-empty-shelf to proceed without shelf protection."
            )
        print(f"  [WARN] Could not load shelf origins ({e}); continuing without shelf protection")
        shelf_origins = set()

    light_novels, normal_items = [], []
    for it in alive_items:
        name = str(it.get("bookSourceName") or "")
        url = str(it.get("bookSourceUrl") or "")
        if LIGHT_NOVEL_RE.search(name) or LIGHT_NOVEL_RE.search(url):
            light_novels.append(it)
        else:
            normal_items.append(it)

    if args.import_to_reader and normal_items:
        print(f"Importing {len(normal_items)} candidate sources into {reader_base} for live test...")
        to_import = [{**it, "enabled": True} for it in normal_items]
        for i in range(0, len(to_import), 150):
            batch = to_import[i : i + 150]
            res = http_post_json(f"{reader_base}/saveBookSources", batch, timeout=30, ssl_ctx=ssl_ctx)
            if not res.get("isSuccess"):
                raise RuntimeError(f"saveBookSources batch failed: {res}")
    elif normal_items:
        print(
            "  [INFO] --import-to-reader not set; testing against sources already registered in --reader-base. "
            "Pass --import-to-reader on a disposable test instance to auto-import http_alive.json."
        )

    print(f"Loaded {len(alive_items)} alive sources: normal={len(normal_items)}, light={len(light_novels)}")
    results_map = load_scoped_checkpoint(checkpoint_path, reader_base, serial_books)
    if results_map:
        print(f"Resumed scoped checkpoint with {len(results_map)} tested sources")

    pending = [it for it in normal_items if norm_url(it.get("bookSourceUrl", "")) not in results_map]
    print(f"Pending normal sources to test (workers={args.workers}): {len(pending)}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [
            pool.submit(test_one_source, it, reader_base, serial_books, args.timeout, ssl_ctx)
            for it in pending
        ]
        done_now = 0
        for fut in concurrent.futures.as_completed(futs):
            done_now += 1
            res = fut.result()
            results_map[res["norm_url"]] = res
            if done_now % args.checkpoint_every == 0 or done_now == len(pending):
                save_scoped_checkpoint(checkpoint_path, reader_base, serial_books, results_map)
                hits = sum(1 for v in results_map.values() if v.get("serial"))
                print(f"  Progress: {len(results_map)}/{len(normal_items)}, serial_hits={hits}")

    outcome = classify_and_filter(
        normal_items=normal_items,
        light_novels=light_novels,
        results_map=results_map,
        shelf_origins=shelf_origins,
        serial_books=serial_books,
        freshness_ratio=args.freshness_ratio,
    )
    ref_chapters = outcome["ref_chapters"]
    jingpin = outcome["jingpin"]
    backup = outcome["backup"]
    ln_objs = outcome["light_novels"]
    stale_dropped = outcome["stale_dropped"]

    final_all = [x[1] for x in jingpin] + [x[1] for x in backup] + ln_objs
    final_jp = [x[1] for x in jingpin]

    (out_dir / "curated_all.json").write_text(json.dumps(final_all, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "curated_jingpin_only.json").write_text(
        json.dumps(final_jp, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    elapsed = round(time.perf_counter() - t0, 1)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# Legado 精品书源整理与连载同步校验报告 ({now_str})",
        "",
        "## 一、热门在榜连载书实时基准",
    ]
    for bk in serial_books:
        lines.append(f"- **《{bk}》实时最新基准**：**{ref_chapters.get(bk, 0)}** 章")
    lines += [
        f"- **本次实测耗时**：`{elapsed}s`（并发 `{args.workers}`，实测普通源 `{len(normal_items)}` 个 + 轻小说源 `{len(light_novels)}` 个）",
        "",
        "## 二、最终分级与淘汰统计",
        f"- `🌟 精品书源`：**{len(jingpin)}** 个（同步率 ≥ 85% + 搜索与目录均快）",
        f"- `📚 优质备用`：**{len(backup)}** 个（含书架追更源保护 + 同步率 {int(args.freshness_ratio * 100)}%–85% 或稍慢但可用源）",
        f"- `🎌 轻小说源`：**{len(ln_objs)}** 个（轻小说专项书源）",
        f"- **直接淘汰断更/缺章问题源**：**{len(stale_dropped)}** 个（章节数不足基准 {int(args.freshness_ratio * 100)}%）",
        f"- **最终输出总数**：**{len(final_all)}** 个",
    ]
    (out_dir / "curated_report.md").write_text("\n".join(lines), encoding="utf-8")
    print(
        f"ALL DONE in {elapsed}s -> jingpin={len(jingpin)}, backup={len(backup)}, "
        f"light={len(ln_objs)}, stale_dropped={len(stale_dropped)}, total={len(final_all)}"
    )


if __name__ == "__main__":
    main()
