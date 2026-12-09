import argparse
import concurrent.futures
import datetime
import ipaddress
import json
import os
import pathlib
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

EXTERNAL_FEEDS = [
    (
        "XIU2",
        [
            "https://raw.githubusercontent.com/XIU2/Yuedu/master/shuyuan",
            "https://cdn.jsdmirror.com/gh/XIU2/Yuedu/shuyuan",
        ],
    ),
    (
        "YCK",
        [
            "https://raw.githubusercontent.com/liufuyou/read/main/sources/yck-novel.json",
            "https://cdn.jsdelivr.net/gh/liufuyou/read@main/sources/yck-novel.json",
        ],
    ),
    (
        "Yiove",
        [
            "https://raw.githubusercontent.com/liufuyou/read/main/sources/yiove-novel.json",
            "https://cdn.jsdelivr.net/gh/liufuyou/read@main/sources/yiove-novel.json",
        ],
    ),
    (
        "Bilinovel",
        [
            "https://raw.githubusercontent.com/jiwangyihao/source-j-legado/main/bilinovel.json",
            "https://fastly.jsdelivr.net/gh/jiwangyihao/source-j-legado@main/bilinovel.json",
        ],
    ),
]

SOURCE_PRIORITY = {
    "XIU2": 5,
    "Bilinovel": 4,
    "Existing": 3,
    "YCK": 2,
    "Yiove": 1,
}

LIGHT_NOVEL_RE = re.compile(r"(轻小说|哔哩轻|bilinovel|linovelib|刺猬猫|sf轻|轻库|esj|真白萌)", re.I)
DEAD_MARK_RE = re.compile(r"(已失效|已停用|已挂|失效源|废源|无法使用|停止维护)")


def build_ssl_context(insecure: bool = False) -> ssl.SSLContext:
    if insecure:
        return ssl._create_unverified_context()
    return ssl.create_default_context()


FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def is_public_http_url(raw_url: str, resolve_dns: bool = True, allow_fake_ip: bool = False) -> bool:
    u = norm_url(raw_url)
    if not u:
        return False
    parsed = urllib.parse.urlsplit(u)
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved)
    except ValueError:
        pass
    if not resolve_dns:
        return True
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            return False
        if allow_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in FAKE_IP_NET:
            continue
        if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            return False
    return True


class _PublicOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_fake_ip: bool = False):
        super().__init__()
        self.allow_fake_ip = allow_fake_ip

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not is_public_http_url(target, allow_fake_ip=self.allow_fake_ip):
            raise urllib.error.URLError("blocked redirect to non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get_json(url: str, timeout: int = 12, ssl_ctx: ssl.SSLContext | None = None):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


def http_post_json(url: str, payload, timeout: int = 20, ssl_ctx: ssl.SSLContext | None = None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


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
    path = p.path.rstrip("/")
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, p.query, ""))


def is_light_novel(item: dict, feeds: set[str] | None = None) -> bool:
    if feeds and "Bilinovel" in feeds:
        return True
    name = str(item.get("bookSourceName") or "")
    url = str(item.get("bookSourceUrl") or "")
    return bool(LIGHT_NOVEL_RE.search(name) or LIGHT_NOVEL_RE.search(url))


def deduplicate_entries(
    all_entries: list[dict],
    protected_origins: set[str] | None = None,
) -> tuple[list[dict], int]:
    protected = protected_origins or set()
    dedup: dict[str, dict] = {}
    filtered_out = 0
    for e in all_entries:
        it = e["item"]
        nu = norm_url(str(it.get("bookSourceUrl") or ""))
        if not nu:
            filtered_out += 1
            continue
        is_protected = nu in protected
        btype = it.get("bookSourceType", 0)
        if not is_protected and btype not in (0, None, "0"):
            filtered_out += 1
            continue
        name = str(it.get("bookSourceName") or "").strip()
        comment = str(it.get("bookSourceComment") or "")
        if not is_protected and (DEAD_MARK_RE.search(name) or DEAD_MARK_RE.search(comment[:120])):
            filtered_out += 1
            continue
        if not is_protected and not it.get("searchUrl") and not it.get("ruleSearch"):
            filtered_out += 1
            continue

        prev = dedup.get(nu)
        if prev is None:
            dedup[nu] = {**e, "norm_url": nu, "feeds": {e["origin_feed"]}}
        else:
            prev["feeds"].add(e["origin_feed"])
            cur_p = SOURCE_PRIORITY.get(e["origin_feed"], 0)
            prev_p = SOURCE_PRIORITY.get(prev["origin_feed"], 0)
            cur_t = int(it.get("lastUpdateTime") or 0)
            prev_t = int(prev["item"].get("lastUpdateTime") or 0)
            if (cur_p, cur_t) > (prev_p, prev_t):
                feeds = prev["feeds"]
                dedup[nu] = {**e, "norm_url": nu, "feeds": feeds}

    return list(dedup.values()), filtered_out


def probe_http(
    entry: dict,
    timeout: int = 6,
    ssl_ctx: ssl.SSLContext | None = None,
    allow_private_probes: bool = False,
    allow_fake_ip: bool = False,
) -> dict:
    item = entry["item"]
    u = norm_url(str(item.get("bookSourceUrl") or ""))
    if not u:
        return {**entry, "http_ok": False, "http_reason": "invalid_url"}
    if not allow_private_probes and not is_public_http_url(u, allow_fake_ip=allow_fake_ip):
        return {**entry, "http_ok": False, "http_reason": "blocked_non_public_host"}

    req = urllib.request.Request(
        u,
        method="GET",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    handlers = [urllib.request.HTTPSHandler(context=ssl_ctx)]
    if not allow_private_probes:
        handlers.append(_PublicOnlyRedirectHandler(allow_fake_ip=allow_fake_ip))
    opener = urllib.request.build_opener(*handlers)

    t0 = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            resp.read(1024)
            ms = int((time.perf_counter() - t0) * 1000)
            if 200 <= code < 400:
                return {**entry, "http_ok": True, "http_code": code, "http_ms": ms}
            return {**entry, "http_ok": False, "http_reason": f"HTTP {code}"}
    except urllib.error.HTTPError as e:
        ms = int((time.perf_counter() - t0) * 1000)
        if e.code in (403, 429):
            return {**entry, "http_ok": True, "http_code": e.code, "http_ms": ms}
        return {**entry, "http_ok": False, "http_reason": f"HTTP {e.code}"}
    except Exception as e:
        return {**entry, "http_ok": False, "http_reason": str(e)[:80]}


def search_once(reader_base: str, source_url: str, key: str, timeout: int = 8, ssl_ctx=None) -> tuple[list, int, str]:
    q = urllib.parse.urlencode({"key": key, "bookSourceUrl": source_url, "page": 1})
    t0 = time.perf_counter()
    try:
        res = http_get_json(f"{reader_base}/searchBook?{q}", timeout=timeout, ssl_ctx=ssl_ctx)
        ms = int((time.perf_counter() - t0) * 1000)
        if res.get("isSuccess") and isinstance(res.get("data"), list):
            return res["data"], ms, ""
        return [], ms, str(res.get("errorMsg") or "")
    except Exception as e:
        ms = int((time.perf_counter() - t0) * 1000)
        return [], ms, str(e)[:100]


def test_source_search(entry: dict, reader_base: str, probe_books: list[str], timeout: int = 8, ssl_ctx=None) -> dict:
    s_url = entry["item"]["bookSourceUrl"]
    for key in probe_books:
        hits, ms, _ = search_once(reader_base, s_url, key, timeout=timeout, ssl_ctx=ssl_ctx)
        matched = [
            b
            for b in hits
            if isinstance(b, dict)
            and b.get("bookUrl")
            and (key in str(b.get("name") or "") or len(str(b.get("name") or "")) >= 2)
        ]
        exact = [b for b in matched if key in str(b.get("name") or "")]
        chosen = exact[0] if exact else (matched[0] if matched else None)
        if chosen:
            return {
                **entry,
                "search_ok": True,
                "search_key": key,
                "search_exact": bool(exact),
                "search_hits": len(hits),
                "search_ms": ms,
                "test_book_name": str(chosen.get("name") or ""),
                "test_book_url": str(chosen.get("bookUrl") or ""),
            }
    return {**entry, "search_ok": False, "search_hits": 0, "search_ms": 99999}


def test_source_toc(entry: dict, reader_base: str, timeout: int = 10, ssl_ctx=None) -> dict:
    s_url = entry["item"]["bookSourceUrl"]
    b_url = entry.get("test_book_url") or ""
    if not b_url:
        return {**entry, "toc_ok": False, "chapter_count": 0, "toc_ms": 99999}
    q = urllib.parse.urlencode({"url": b_url, "bookSourceUrl": s_url})
    for attempt in range(2):
        t0 = time.perf_counter()
        try:
            res = http_get_json(f"{reader_base}/getChapterList?{q}", timeout=timeout, ssl_ctx=ssl_ctx)
            ms = int((time.perf_counter() - t0) * 1000)
            if res.get("isSuccess") and isinstance(res.get("data"), list) and len(res["data"]) > 0:
                return {
                    **entry,
                    "toc_ok": True,
                    "chapter_count": len(res["data"]),
                    "toc_ms": ms,
                }
            err = str(res.get("errorMsg") or "")
            if "ConcurrentException" in err and attempt == 0:
                time.sleep(1.2)
                continue
            return {**entry, "toc_ok": False, "chapter_count": 0, "toc_ms": ms, "toc_err": err[:100]}
        except Exception as e:
            ms = int((time.perf_counter() - t0) * 1000)
            return {**entry, "toc_ok": False, "chapter_count": 0, "toc_ms": ms, "toc_err": str(e)[:100]}
    return {**entry, "toc_ok": False, "chapter_count": 0, "toc_ms": 99999}


def load_shelf_origins(reader_base: str, timeout: int = 10, ssl_ctx=None) -> set[str]:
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


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Aggregate public Legado book sources and run HTTP connectivity pre-filtering."
    )
    parser.add_argument(
        "--reader-base",
        default=os.environ.get("READER_BASE", "http://127.0.0.1:4396/reader3"),
        help="Reader3 API base URL (default: $READER_BASE or http://127.0.0.1:4396/reader3)",
    )
    parser.add_argument("--cache-dir", default="./cache", help="Cache directory for http_alive.json")
    parser.add_argument("--out-dir", default="./out", help="Output directory for curated JSON/report")
    parser.add_argument(
        "--stage",
        choices=("http-only", "full"),
        default="http-only",
        help="http-only writes cache/http_alive.json for verify_serial_all.py; full also runs Reader API probe",
    )
    parser.add_argument(
        "--probe-books",
        default=os.environ.get("READER_SERIAL_BOOKS", ""),
        help="Comma-separated book titles required when --stage full",
    )
    parser.add_argument("--http-workers", type=int, default=16, help="Thread count for HTTP probe (default: 16)")
    parser.add_argument("--api-workers", type=int, default=3, help="Thread count for Reader API tests (default: 3)")
    parser.add_argument("--timeout", type=int, default=8, help="Request timeout in seconds (default: 8)")
    parser.add_argument(
        "--allow-private-probes",
        action="store_true",
        help="Allow HTTP prefilter probes to target private/loopback addresses (disabled by default for SSRF safety)",
    )
    parser.add_argument(
        "--allow-empty-shelf",
        action="store_true",
        help="Continue if getBookshelf cannot be reached instead of aborting shelf protection",
    )
    parser.add_argument(
        "--import-to-reader",
        action="store_true",
        help="Explicitly opt in to importing unreviewed candidates into --reader-base via /saveBookSources (required for --stage full)",
    )
    parser.add_argument(
        "--insecure-ssl",
        action="store_true",
        help="Disable SSL certificate verification for external feeds (use only if local cert store fails)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    reader_base = args.reader_base.rstrip("/")
    cache_dir = pathlib.Path(args.cache_dir)
    out_dir = pathlib.Path(args.out_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    ssl_ctx = build_ssl_context(args.insecure_ssl)

    probe_books = [x.strip() for x in args.probe_books.split(",") if x.strip()]
    if args.stage == "full" and not probe_books:
        raise SystemExit("ERROR: --stage full requires --probe-books or $READER_SERIAL_BOOKS")
    if args.stage == "full" and not args.import_to_reader:
        raise SystemExit(
            "ERROR: --stage full imports third-party source rules into --reader-base. "
            "Point --reader-base at an isolated test instance and pass --import-to-reader to confirm."
        )

    t_start = time.perf_counter()
    print("=== [1/3] Fetching feeds & existing sources ===")
    raw_counts = {}
    all_entries = []

    try:
        shelf_origins = load_shelf_origins(reader_base, timeout=args.timeout, ssl_ctx=ssl_ctx)
    except Exception as e:
        if not args.allow_empty_shelf:
            raise SystemExit(
                f"ERROR: Could not read bookshelf origins from {reader_base} ({e}). "
                "Start Reader or pass --allow-empty-shelf to proceed without shelf protection."
            )
        print(f"  [WARN] Could not read bookshelf origins ({e}); continuing without shelf protection")
        shelf_origins = set()
    print(f"  Protected shelf origins: {len(shelf_origins)}")

    try:
        existing_res = http_get_json(f"{reader_base}/getBookSources", timeout=args.timeout, ssl_ctx=ssl_ctx)
        existing = existing_res.get("data") or []
    except Exception as e:
        print(f"  [WARN] Unable to fetch existing sources from {reader_base}: {e}")
        existing = []
    raw_counts["Existing"] = len(existing)
    for it in existing:
        if isinstance(it, dict):
            all_entries.append({"origin_feed": "Existing", "item": it})

    for feed_name, urls in EXTERNAL_FEEDS:
        loaded = None
        for u in urls:
            try:
                data = http_get_json(u, timeout=20, ssl_ctx=ssl_ctx)
                if isinstance(data, list):
                    loaded = data
                    break
            except Exception as e:
                print(f"  [WARN] {feed_name} failed ({u}): {e}")
        if loaded is None:
            raw_counts[feed_name] = 0
            continue
        raw_counts[feed_name] = len(loaded)
        print(f"  Fetched {feed_name}: {len(loaded)} sources")
        for it in loaded:
            if isinstance(it, dict):
                all_entries.append({"origin_feed": feed_name, "item": it})

    candidates, filtered_out = deduplicate_entries(all_entries, protected_origins=shelf_origins)
    print(f"=== [2/3] Deduped candidates: {len(candidates)} (filtered {filtered_out}) ===")

    http_alive = []
    http_dead = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.http_workers) as pool:
        futs = [
            pool.submit(probe_http, c, 6, ssl_ctx, args.allow_private_probes)
            for c in candidates
        ]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            if res["http_ok"] or res["norm_url"] in shelf_origins:
                http_alive.append(res)
            else:
                http_dead.append(res)

    alive_path = cache_dir / "http_alive.json"
    alive_path.write_text(json.dumps([x["item"] for x in http_alive], ensure_ascii=False), encoding="utf-8")
    print(f"=== [3/3] HTTP alive: {len(http_alive)} / {len(candidates)} (dead: {len(http_dead)}) -> {alive_path} ===")

    if args.stage == "http-only":
        print("Next step: run verify_serial_all.py with --serial-books (preferably against a disposable Reader instance).")
        return

    print("  [INFO] Importing candidates into target Reader instance for live validation...")
    items_to_import = [{**x["item"], "enabled": True} for x in http_alive]
    for i in range(0, len(items_to_import), 150):
        batch = items_to_import[i : i + 150]
        r = http_post_json(f"{reader_base}/saveBookSources", batch, timeout=30, ssl_ctx=ssl_ctx)
        if not r.get("isSuccess"):
            raise RuntimeError(f"saveBookSources batch failed: {r}")

    search_hits = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.api_workers) as pool:
        futs = [pool.submit(test_source_search, x, reader_base, probe_books, args.timeout, ssl_ctx) for x in http_alive]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            if res["search_ok"]:
                search_hits.append(res)

    toc_results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.api_workers) as pool:
        futs = [pool.submit(test_source_toc, x, reader_base, args.timeout, ssl_ctx) for x in search_hits]
        for fut in concurrent.futures.as_completed(futs):
            toc_results.append(fut.result())

    jingpin, backup, light_novels = [], [], []
    seen_urls = set()

    def total_ms(r):
        return r.get("search_ms", 9999) + r.get("toc_ms", 9999)

    toc_results.sort(
        key=lambda r: (
            0 if r.get("toc_ok") and r.get("chapter_count", 0) >= 50 else 1,
            0 if r.get("search_exact") else 1,
            0 if "XIU2" in r.get("feeds", set()) else 1,
            total_ms(r),
        )
    )

    for r in toc_results:
        it = dict(r["item"])
        nu = r["norm_url"]
        if is_light_novel(it, r.get("feeds")):
            it.update({"bookSourceGroup": "🎌 轻小说源", "enabled": True, "weight": 90})
            light_novels.append((r, it))
            seen_urls.add(nu)
        elif (
            r.get("toc_ok")
            and r.get("chapter_count", 0) >= 50
            and r.get("search_ms", 9999) <= 4500
            and r.get("toc_ms", 9999) <= 5500
            and r.get("search_exact")
            and len(jingpin) < 80
        ):
            base_w = 180 if "XIU2" in r.get("feeds", set()) else 140
            speed_bonus = max(0, 30 - total_ms(r) // 250)
            it.update({"bookSourceGroup": "🌟 精品书源", "enabled": True, "weight": base_w + speed_bonus})
            jingpin.append((r, it))
            seen_urls.add(nu)
        elif len(backup) < 80 or nu in shelf_origins:
            it.update({"bookSourceGroup": "📚 优质备用", "enabled": True, "weight": 60 if r.get("toc_ok") else 40})
            backup.append((r, it))
            seen_urls.add(nu)

    curated_items = [it for _, it in jingpin] + [it for _, it in backup] + [it for _, it in light_novels]
    (out_dir / "curated_all.json").write_text(json.dumps(curated_items, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "curated_jingpin_only.json").write_text(
        json.dumps([it for _, it in jingpin], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    elapsed = round(time.perf_counter() - t_start, 1)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    (out_dir / "curated_report.md").write_text(
        f"# Legado Curation Report ({now_str})\n- Total curated: {len(curated_items)} in {elapsed}s\n",
        encoding="utf-8",
    )
    print(f"DONE in {elapsed}s -> total={len(curated_items)}")


if __name__ == "__main__":
    main()
