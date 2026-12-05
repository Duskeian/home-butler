import copy
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from butler_status import render

NOW = datetime.fromisoformat("2026-12-05T08:35:00+08:00")
HERE = Path(__file__).parent

class ButlerTest(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((HERE / "sample.json").read_text(encoding="utf-8-sig"))

    def test_sample(self):
        result = render(self.data, NOW)
        self.assertIn("海康 04 取帧巡检失败", result)
        self.assertIn("1 项已逾期", result)
        self.assertIn("云端节点已收到备份", result)
        self.assertIn("通知未核验", result)
        self.assertIn("录像已核验", result)

    def test_stale(self):
        result = render(self.data, NOW + timedelta(minutes=30))
        self.assertEqual(result.count("数据已过期"), 4)
        self.assertNotIn("巡检失败", result)

    def test_missing(self):
        result = render({}, NOW)
        self.assertEqual(result.count("无可用时间戳"), 4)
        self.assertNotIn("全部正常", result)

    def test_future(self):
        self.data["inbox"]["observed_at"] += 3600
        self.assertIn("Inbox 待办无可用时间戳", render(self.data, NOW))

    def test_private_fields_not_rendered(self):
        self.data["inbox"]["title"] = "DO NOT ECHO THIS"
        self.data["door"]["sites"]["site_b"]["identity"] = "DO NOT ECHO THIS"
        self.assertNotIn("DO NOT ECHO THIS", render(self.data, NOW))

    def test_receipt_status_before_cutoff(self):
        prior = datetime.fromisoformat("2026-12-05T04:00:00+08:00")
        self.data["backup"]["observed_at"] = int(prior.timestamp())
        self.data["backup"]["latest_received_at"] = int((prior - timedelta(days=1)).timestamp())
        self.assertIn("已收到备份", render(self.data, prior))

    def test_missing_backup_is_not_missed_unless_verified(self):
        self.data["backup"].pop("latest_received_at")
        self.data["backup"]["receipt_verified"] = False
        self.assertIn("收件状态未核验", render(self.data, NOW))
        self.data["backup"]["receipt_verified"] = True
        self.assertIn("应收备份未收到", render(self.data, NOW))

    def test_event_stage_requires_evidence_time(self):
        stage = self.data["door"]["sites"]["site_b"]["stages"]["notification"] = {"status":"ok"}
        self.assertIn("通知未核验", render(self.data, NOW))
        stage["at"] = self.data["door"]["observed_at"]
        self.assertIn("通知已核验", render(self.data, NOW))

    def test_observation_time_is_not_delivery_time(self):
        door = self.data["door"]
        door["sites"]["site_b"]["stages"]["notification"] = {"status":"ok", "at":door["observed_at"], "basis":"observed"}
        self.assertIn("通知已核验（核对时间", render(self.data, NOW))


if __name__ == "__main__":
    unittest.main()
