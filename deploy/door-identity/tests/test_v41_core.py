import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
REPORTER_DIR = ROOT / "services" / "door-reporter"
IDENTITY_DIR = ROOT / "services" / "door-identity"
EXAMPLES_DIR = ROOT / "examples"

for p in (str(REPORTER_DIR), str(IDENTITY_DIR), str(EXAMPLES_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import description_guard  # noqa: E402
import door_split_report as dsr  # noqa: E402
import ha_rtsp_trigger  # noqa: E402


class TestReporterAndPrivacy(unittest.TestCase):
    def test_description_guard_builtin(self):
        self.assertTrue(description_guard.test())

    def test_confirmed_and_suspected_separation(self):
        hdr = dsr._format_id_header(["Alice"], ["疑似Alice", "疑似Bob"])
        lines = hdr.splitlines()
        self.assertEqual(lines[0], "确认身份：Alice")
        self.assertIn("Bob", lines[1])

    def test_cloud_prompt_excludes_names_and_sites(self):
        prompt = dsr.V2_PROMPT
        for forbidden in ("Alice", "Bob", "Charlie", "Entry-North", "Entry-South"):
            self.assertNotIn(forbidden, prompt)
        self.assertIn("禁止猜测具体姓名", prompt)

    def test_local_fallback_prompt_loads_site_profile(self):
        p = dsr.build_local_fallback_prompt("Entry-South")
        self.assertIn("Charlie", p)
        self.assertIn("推测身份", p)

    def test_ha_trigger_handle_clip_preserves_description(self):
        with (
            mock.patch.object(dsr, "describe", return_value=("确认身份：Alice\n进门", "身份分析（本地）", "local")),
            mock.patch.object(ha_rtsp_trigger, "post_webhook", return_value=True) as m_post,
        ):
            body = ha_rtsp_trigger.handle_clip("clips/test.mp4", "Entry-North", 1700000000)
        self.assertIn("确认身份：Alice", body)
        self.assertIn("进门", body)
        m_post.assert_called_once()

    def test_cloud_disabled_env_overrides_stale_flag(self):
        with tempfile.TemporaryDirectory() as td:
            flag = Path(td) / "cloud-vlm-enabled"
            flag.write_text("1", encoding="ascii")
            with (
                mock.patch.object(dsr, "CLOUD_FLAG", flag),
                mock.patch.dict("os.environ", {"CLOUD_VLM_ENABLED": "false"}),
            ):
                status, text = dsr._describe_cloud([b"jpg"], "Entry-North", "k1", lambda: True)
                self.assertEqual(status, "unavailable")
                self.assertIsNone(text)


class TestIdentityV41(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import app as identity_app  # noqa: E402
            import numpy as np  # noqa: E402
        except ImportError as exc:
            raise unittest.SkipTest(f"door-identity runtime deps not installed in this Python env: {exc}")
        cls.app = identity_app
        cls.np = np
        cls.cfg = json.loads((ROOT / "config" / "thresholds.example.json").read_text(encoding="utf-8"))

    def test_thresholds_v41_values(self):
        self.assertEqual(self.cfg["version"], "v4.1")
        self.assertEqual(self.cfg["l1_face"]["s1_min"], 0.42)
        self.assertEqual(self.cfg["l2_osnet"]["osnet_margin_min"], 0.05)
        self.assertFalse(self.cfg["auto_enrich"]["enabled"])

    def test_competitive_visitor_blocks_resident_confirmation(self):
        np = self.np
        v1 = np.zeros(512, dtype=np.float32)
        v1[0] = 1.0
        v2 = np.zeros(512, dtype=np.float32)
        v2[0] = 0.44
        v2[1] = float(np.sqrt(1.0 - 0.44**2))
        v3 = np.zeros(512, dtype=np.float32)
        v3[0] = 0.425
        v3[2] = float(np.sqrt(1.0 - 0.425**2))

        probe = v1
        entries = [
            {"name": "Alice", "emb": v2},
            {"name": "Charlie", "emb": v3},
        ]
        # Alice (0.44) vs Charlie (0.425, visitor >= 0.42): margin is 0.015 < 0.08 -> blocked!
        top1, s1, top2, s2, margin = self.app.pick_l1_candidate(
            probe, entries, "Entry-North", self.cfg, 26.0
        )
        self.assertEqual(top1, "Alice")
        self.assertLess(margin, 0.08)

    def test_identify_clip_blocks_path_traversal_and_allocates_unique_eid(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            with (
                mock.patch.object(self.app, "DOOR_DATA_DIR", td_path),
                mock.patch.object(self.app, "STATE_JSON", td_path / "state.json"),
                mock.patch.object(self.app, "FEED_JSON", td_path / "recent_feed.json"),
            ):
                bad = self.app.identify_clip("../etc/passwd", "Entry-North")
                self.assertFalse(bad["ok"])
                self.assertEqual(bad["error"], "clip_not_found")
                e1 = self.app.allocate_api_eid()
                e2 = self.app.allocate_api_eid()
                self.assertGreaterEqual(e1, 100000)
                self.assertEqual(e2, e1 + 1)

    def test_open_failed_returns_not_ok_and_render_html_propagates_token(self):
        res = self.app.summarize_identity({"eid": 100001, "error": "open_failed", "tracks": []})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "open_failed")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            feed_path = td_path / "recent_feed.json"
            feed_path.write_text(
                json.dumps([{"eid": 100001, "site": "Entry-North", "camera": "cam1", "created_at": "2026-01-01", "elapsed_s": 1.0, "luma_mode": "day", "tracks": [{"tid": 0, "body_img": "b.jpg", "face_img": "f.jpg", "final_name": "Alice"}]}]),
                encoding="utf-8",
            )
            with (
                mock.patch.object(self.app, "FEED_JSON", feed_path),
                mock.patch.object(self.app, "STATE_JSON", td_path / "state.json"),
                mock.patch.object(self.app, "GALLERY_NPZ", td_path / "missing.npz"),
                mock.patch.object(self.app, "GALLERY_META", td_path / "missing.json"),
            ):
                page = self.app.render_html(token="secret123")
                self.assertIn("/crops/b.jpg?token=secret123", page)
                self.assertIn("/crops/f.jpg?token=secret123", page)


if __name__ == "__main__":
    unittest.main()
