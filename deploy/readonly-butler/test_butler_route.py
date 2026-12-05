import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import butler_route as route
from butler_status import MAX_INPUT

NOW = datetime.fromisoformat("2026-12-05T08:35:00+08:00")
OWNER = "ou_example_owner"
HERE = Path(__file__).resolve().parent


class RouteTest(unittest.TestCase):
    def test_owner_private_exact_queries_read_summary(self):
        with patch.object(route, "SNAPSHOT", HERE / "sample.json"):
            for text in (" 管家状态？ ", "家里现在有什么需要我处理"):
                result = route.route(text, "p2p", OWNER, OWNER, now=NOW)
                self.assertTrue(result.handled)
                self.assertIn("家庭管家", result.reply)
                self.assertIn("Inbox", result.reply)

    def test_other_commands_keep_old_route_without_reading(self):
        with patch.object(route, "read_status") as read:
            for text in ("燃气", "门禁重启", "帮我看管家状态", "管家状态 ../../etc/passwd"):
                self.assertEqual(route.route(text, "p2p", OWNER, OWNER), (False, None))
            read.assert_not_called()

    def test_denied_requests_are_consumed_never_forwarded_or_read(self):
        with patch.object(route, "read_status") as read:
            for chat, sender, owner in (
                    ("group", OWNER, OWNER), ("p2p", "ou_other", OWNER),
                    ("p2p", OWNER, ""), ("p2p", OWNER, None),
                    ("p2p", "ou_测试", OWNER)):
                self.assertEqual(route.route("管家状态", chat, sender, owner), (True, None))
                self.assertEqual(route.route("管家详情", chat, sender, owner), (True, None))
            read.assert_not_called()

    def test_both_displays_keep_problems_and_unknowns(self):
        with patch.object(route, "SNAPSHOT", HERE / "sample.json"):
            short = route.route("管家状态", "p2p", OWNER, OWNER, now=NOW).reply
            full = route.route("管家详情。", "p2p", OWNER, OWNER, now=NOW).reply
        self.assertNotIn("已确认：", short)
        self.assertIn("完整巡检请发「管家详情」", short)
        self.assertIn("已确认：", full)
        self.assertGreater(len(full), len(short))
        for s in (short, full):
            self.assertIn("海康 04 取帧巡检失败", s)
            self.assertIn("通知未核验", s)
            self.assertIn("Inbox 有 1 项已逾期", s)
        self.assertEqual(short.splitlines()[:-1], full.split("已确认：")[0].splitlines())

    def test_stale_snapshot_does_not_pass_as_current(self):
        with patch.object(route, "SNAPSHOT", HERE / "sample.json"):
            result = route.route("管家状态", "p2p", OWNER, OWNER, now=NOW + timedelta(hours=2))
        self.assertIn("数据已过期", result.reply)
        self.assertNotIn("已确认：", result.reply)

    def test_missing_malformed_version_and_oversize_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prospective.json"
            with patch.object(route, "SNAPSHOT", path):
                self.assertEqual(route.read_status(NOW), route.UNAVAILABLE)
                for blob in (b"{", b"[]", b'{"schema_version":true}',
                             b'{"schema_version":2}', b" " * (MAX_INPUT + 1)):
                    path.write_bytes(blob)
                    self.assertEqual(route.read_status(NOW), route.UNAVAILABLE)

    def test_snapshot_does_not_pass_through_unknown_text(self):
        data = json.loads((HERE / "sample.json").read_bytes())
        data["inbox"]["headline"] = "PRIVATE_MARKER"
        data["door"]["sites"]["site_b"]["clip_url"] = "SECRET_MARKER"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prospective.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with patch.object(route, "SNAPSHOT", path):
                result = route.route("管家状态", "p2p", OWNER, OWNER, now=NOW)
        self.assertNotIn("PRIVATE_MARKER", result.reply)
        self.assertNotIn("SECRET_MARKER", result.reply)
