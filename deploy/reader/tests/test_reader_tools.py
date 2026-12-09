import json
import pathlib
import sys
import tempfile
import unittest

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import build_ui_patch
import curate_book_sources
import monthly_expand_sources
import verify_serial_all
import weekly_verify_sources


class TestBuildUiPatch(unittest.TestCase):
    def test_patch_html_injects_escaped_meta_and_matching_js_ver(self):
        sample = "<html><head><title>Reader</title></head><body><div id='app'></div></body></html>"
        ver = '20261209-"test'
        out = build_ui_patch.patch_html(sample, ui_version=ver)
        self.assertIn('<meta name="reader-ui-ver" content="20261209-&quot;test">', out)
        self.assertIn(f"var UI_VERSION = {json.dumps(ver)};", out)
        self.assertIn('<style id="reader-pro-ui-css">', out)
        self.assertIn('<script id="reader-pro-ui-js">', out)

    def test_patch_html_rejects_invalid_html(self):
        with self.assertRaises(ValueError):
            build_ui_patch.patch_html("<html><body></body></html>")
        with self.assertRaises(ValueError):
            build_ui_patch.patch_html("<html><head></head></html>")

    def test_ssh_and_image_validation(self):
        with self.assertRaises(ValueError):
            build_ui_patch.extract_index_html("ddsderek/reader:latest; id", ssh_target="root@192.168.1.2")
        with self.assertRaises(ValueError):
            build_ui_patch.extract_index_html("ddsderek/reader:latest", ssh_target="root@host -oProxyCommand=id")

    def test_cli_input_html_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            src = tmp_path / "raw.html"
            dst = tmp_path / "nested" / "index.html"
            src.write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
            build_ui_patch.main(["--input-html", str(src), "--output", str(dst), "--ui-version", "v99"])
            content = dst.read_text(encoding="utf-8")
            self.assertIn('content="v99"', content)
            self.assertIn('var UI_VERSION = "v99";', content)


class TestCurationAndSerialFilter(unittest.TestCase):
    def test_ssrf_blocks_private_and_loopback(self):
        self.assertFalse(curate_book_sources.is_public_http_url("http://127.0.0.1:4396/reader3", resolve_dns=False))
        self.assertFalse(curate_book_sources.is_public_http_url("http://192.168.1.2/test", resolve_dns=False))
        self.assertFalse(curate_book_sources.is_public_http_url("http://169.254.169.254/latest", resolve_dns=False))
        self.assertFalse(curate_book_sources.is_public_http_url("http://localhost/test", resolve_dns=False))
        self.assertTrue(curate_book_sources.is_public_http_url("https://example.com/books", resolve_dns=False))

    def test_norm_url_and_dedup_protects_shelf(self):
        self.assertEqual(curate_book_sources.norm_url("HTTPS://Example.COM/path/"), "https://example.com/path")
        self.assertEqual(curate_book_sources.norm_url("ftp://example.com"), "")

        entries = [
            {
                "origin_feed": "YCK",
                "item": {
                    "bookSourceName": "Source A",
                    "bookSourceUrl": "https://a.example.com/",
                    "searchUrl": "/s",
                    "lastUpdateTime": 100,
                },
            },
            {
                "origin_feed": "XIU2",
                "item": {
                    "bookSourceName": "Source A Better",
                    "bookSourceUrl": "https://a.example.com",
                    "searchUrl": "/s",
                    "lastUpdateTime": 90,
                },
            },
            {
                "origin_feed": "XIU2",
                "item": {
                    "bookSourceName": "Dead Source 已失效",
                    "bookSourceUrl": "https://dead.example.com",
                    "searchUrl": "/s",
                },
            },
            {
                "origin_feed": "Existing",
                "item": {
                    "bookSourceName": "Shelf Protected",
                    "bookSourceUrl": "https://shelf.example.com",
                },
            },
        ]
        deduped, filtered = curate_book_sources.deduplicate_entries(
            entries, protected_origins={"https://shelf.example.com"}
        )
        self.assertEqual(filtered, 1)
        self.assertEqual(len(deduped), 2)
        names = {d["item"]["bookSourceName"] for d in deduped}
        self.assertEqual(names, {"Source A Better", "Shelf Protected"})

    def test_scoped_checkpoint_and_shelf_never_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            cp = pathlib.Path(tmp) / "cp.json"
            verify_serial_all.save_scoped_checkpoint(
                cp,
                "http://127.0.0.1:4396/reader3",
                ["BookA", "BookB"],
                {
                    "https://ok.example.com": {"serial": {"BookA": {"chapters": 500}}, "transient_error": False},
                    "https://err.example.com": {"serial": {}, "transient_error": True},
                },
            )
            loaded_match = verify_serial_all.load_scoped_checkpoint(
                cp, "http://127.0.0.1:4396/reader3", ["BookA", "BookB"]
            )
            self.assertEqual(list(loaded_match.keys()), ["https://ok.example.com"])
            loaded_mismatch = verify_serial_all.load_scoped_checkpoint(
                cp, "http://127.0.0.1:4396/reader3", ["OtherBook"]
            )
            self.assertEqual(loaded_mismatch, {})

        normal_items = [
            {"bookSourceName": "FastLatest", "bookSourceUrl": "https://fast.example.com"},
            {"bookSourceName": "StaleLagging", "bookSourceUrl": "https://stale.example.com"},
            {"bookSourceName": "ProtectedShelf", "bookSourceUrl": "https://shelf.example.com"},
        ] + [
            {"bookSourceName": f"Backup{i}", "bookSourceUrl": f"https://b{i}.example.com"}
            for i in range(45)
        ]
        results_map = {
            "https://fast.example.com": {
                "serial": {"BookA": {"chapters": 600, "search_ms": 500, "toc_ms": 600, "latest_title": "Ch 600"}}
            },
            "https://stale.example.com": {
                "serial": {"BookA": {"chapters": 150, "search_ms": 400, "toc_ms": 500, "latest_title": "Ch 150"}}
            },
            "https://shelf.example.com": {
                "serial": {"BookA": {"chapters": 120, "search_ms": 800, "toc_ms": 900, "latest_title": "Ch 120"}}
            },
            **{
                f"https://ref{i}.example.com": {
                    "serial": {"BookA": {"chapters": 600, "search_ms": 400, "toc_ms": 400, "latest_title": "Ch 600"}}
                }
                for i in range(4)
            },
            **{
                f"https://b{i}.example.com": {
                    "serial": {"BookA": {"chapters": 480, "search_ms": 400, "toc_ms": 400, "latest_title": "Ch 480"}}
                }
                for i in range(45)
            },
        }
        outcome = verify_serial_all.classify_and_filter(
            normal_items=normal_items,
            light_novels=[],
            results_map=results_map,
            shelf_origins={"https://shelf.example.com"},
            serial_books=["BookA"],
            freshness_ratio=0.75,
        )
        # ref0..ref3 are not in normal_items, so active_urls excludes them and ref_chapters uses normal_items only
        self.assertEqual(outcome["ref_chapters"]["BookA"], 480)
        backup_names = {x[1]["bookSourceName"] for x in outcome["backup"]}
        self.assertIn("ProtectedShelf", backup_names)

    def test_jingpin_cap_never_drops_shelf_origin(self):
        normal_items = [
            {"bookSourceName": f"Top{i}", "bookSourceUrl": f"https://top{i}.example.com"}
            for i in range(85)
        ] + [{"bookSourceName": "SlowButSyncShelf", "bookSourceUrl": "https://shelfjp.example.com"}]
        results_map = {
            f"https://top{i}.example.com": {
                "serial": {"BookA": {"chapters": 500, "search_ms": 100, "toc_ms": 100, "latest_title": "Ch 500"}}
            }
            for i in range(85)
        }
        results_map["https://shelfjp.example.com"] = {
            "serial": {"BookA": {"chapters": 500, "search_ms": 3000, "toc_ms": 3000, "latest_title": "Ch 500"}}
        }
        outcome = verify_serial_all.classify_and_filter(
            normal_items=normal_items,
            light_novels=[],
            results_map=results_map,
            shelf_origins={"https://shelfjp.example.com"},
            serial_books=["BookA"],
        )
        jp_names = {x[1]["bookSourceName"] for x in outcome["jingpin"]}
        self.assertEqual(len(outcome["jingpin"]), 80)
        self.assertIn("SlowButSyncShelf", jp_names)


class TestWeeklyAndMonthlyAutomation(unittest.TestCase):
    def test_select_benchmark_books_prioritizes_shelf_and_tops_up(self):
        shelf = [
            {"name": "BookOld", "durChapterTime": 100},
            {"name": "BookNew", "durChapterTime": 500},
            {"name": "BookNew", "durChapterTime": 200},
        ]
        chosen = weekly_verify_sources.select_benchmark_books(
            shelf, fallback_books=["BookTitleA", "BookTitleB"], max_books=2
        )
        self.assertEqual(chosen, ["BookNew", "BookOld"])

        chosen_topup = weekly_verify_sources.select_benchmark_books(
            [{"name": "BookNew", "durChapterTime": 500}],
            fallback_books=["BookNew", "BookTitleA", "BookTitleB"],
            max_books=2,
        )
        self.assertEqual(chosen_topup, ["BookNew", "BookTitleA"])

    def test_evaluate_weekly_health_two_strikes_and_protections(self):
        sources = [
            {"bookSourceName": "Healthy", "bookSourceUrl": "https://ok.example.com", "enabled": True},
            {"bookSourceName": "FirstFail", "bookSourceUrl": "https://w1.example.com", "enabled": True},
            {"bookSourceName": "SecondFail", "bookSourceUrl": "https://w2.example.com", "enabled": True},
            {"bookSourceName": "ShelfSource", "bookSourceUrl": "https://shelf.example.com", "enabled": True},
            {"bookSourceName": "LightNovel", "bookSourceUrl": "https://ln.example.com", "bookSourceGroup": "🎌 轻小说源", "enabled": True},
            {"bookSourceName": "Recovered", "bookSourceUrl": "https://rec.example.com", "enabled": True},
        ]
        results_map = {
            "https://ok.example.com": {"serial": {"BookA": {"chapters": 500}}},
            "https://rec.example.com": {"serial": {"BookA": {"chapters": 480}}},
            "https://w1.example.com": {"serial": {}},
            "https://w2.example.com": {"serial": {"BookA": {"chapters": 100}}},
            "https://shelf.example.com": {"serial": {}},
        }
        prev_state = {
            "https://w2.example.com": {"consecutive_fails": 1},
            "https://shelf.example.com": {"consecutive_fails": 3},
            "https://rec.example.com": {"consecutive_fails": 1},
        }
        out = weekly_verify_sources.evaluate_weekly_health(
            sources=sources,
            results_map=results_map,
            shelf_origins={"https://shelf.example.com"},
            prev_state=prev_state,
            serial_books=["BookA"],
            freshness_ratio=0.75,
            fail_threshold=2,
        )
        self.assertFalse(out["aborted"])
        self.assertEqual({x["name"] for x in out["healthy"]}, {"Healthy", "Recovered"})
        self.assertEqual(out["new_state"]["https://rec.example.com"]["consecutive_fails"], 0)
        self.assertEqual([x["name"] for x in out["watching"]], ["FirstFail"])
        self.assertEqual([x["name"] for x in out["to_disable"]], ["SecondFail"])
        self.assertFalse(out["to_disable"][0]["source"]["enabled"])
        self.assertEqual([x["name"] for x in out["shelf_warnings"]], ["ShelfSource"])
        self.assertEqual(len(out["skipped_light"]), 1)

    def test_evaluate_weekly_health_aborts_on_zero_hits(self):
        sources = [{"bookSourceName": "S1", "bookSourceUrl": "https://s1.example.com", "enabled": True}]
        prev_state = {"https://s1.example.com": {"consecutive_fails": 1}}
        out = weekly_verify_sources.evaluate_weekly_health(
            sources=sources,
            results_map={"https://s1.example.com": {"serial": {}}},
            shelf_origins=set(),
            prev_state=prev_state,
            serial_books=["BookA"],
        )
        self.assertTrue(out["aborted"])
        self.assertEqual(out["new_state"], prev_state)
        self.assertEqual(out["to_disable"], [])

    def test_plan_replenishment_threshold_and_quota(self):
        prod = [
            {"bookSourceName": f"P{i}", "bookSourceUrl": f"https://p{i}.example.com", "enabled": True}
            for i in range(42)
        ]
        jp = [{"bookSourceName": "NewJP", "bookSourceUrl": "https://new1.example.com"}]
        bk = [{"bookSourceName": "NewBK", "bookSourceUrl": "https://new2.example.com"}]

        no_need = monthly_expand_sources.plan_replenishment(prod, jp, bk, min_enabled=40, target_enabled=65, max_add=15)
        self.assertFalse(no_need["should_apply"])
        self.assertEqual(no_need["selected_sources"], [])

        prod_low = prod[:30]
        jp_many = [
            {"bookSourceName": "Dup", "bookSourceUrl": "https://p0.example.com"},
        ] + [
            {"bookSourceName": f"JP{i}", "bookSourceUrl": f"https://jp{i}.example.com"}
            for i in range(20)
        ]
        need = monthly_expand_sources.plan_replenishment(
            prod_low, jp_many, bk, min_enabled=40, target_enabled=65, max_add=15
        )
        self.assertTrue(need["should_apply"])
        self.assertEqual(len(need["selected_sources"]), 15)
        self.assertNotIn("https://p0.example.com", [s["bookSourceUrl"] for s in need["selected_sources"]])

    def test_ref_chapters_override_rejects_stale_incremental_source(self):
        normal_items = [{"bookSourceName": "LaggingInc", "bookSourceUrl": "https://lag.example.com"}]
        results_map = {
            "https://lag.example.com": {
                "serial": {"BookA": {"chapters": 150, "search_ms": 300, "toc_ms": 400, "latest_title": "Ch 150"}}
            }
        }
        outcome = verify_serial_all.classify_and_filter(
            normal_items=normal_items,
            light_novels=[],
            results_map=results_map,
            shelf_origins=set(),
            serial_books=["BookA"],
            freshness_ratio=0.75,
            ref_chapters_override={"BookA": 569},
        )
        self.assertEqual(outcome["ref_chapters"]["BookA"], 569)
        self.assertEqual(outcome["jingpin"], [])
        self.assertEqual(len(outcome["stale_dropped"]), 1)


if __name__ == "__main__":
    unittest.main()
