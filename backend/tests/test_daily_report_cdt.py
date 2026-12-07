"""日报 CDT 段 mock 测试：有 CDT 配置时出现、无配置时整段省略。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v

实例巡检 mock 掉（不打云 API）；CDT 段只读临时库里的采样/保活/均衡/保护行。
"""
import unittest
from datetime import datetime
from unittest.mock import patch

from app.db import models
from app.services import report_service
from tests.helpers import TempDB

FAKE_INSPECTION = {
    "per_tenant": [
        {"tenant": "测试-OCI", "total": 1, "running": 1, "stopped": 0},
        {"tenant": "测试-阿里云", "total": 1, "running": 1, "stopped": 0},
    ],
    "issues": [],
    "errors": [],
}


class DailyReportCdtTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self._patch = patch.object(report_service.inspection_service,
                                   "inspect_all", return_value=FAKE_INSPECTION)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmp.close()

    def build(self):
        db = self.tmp.session()
        try:
            return report_service.build_daily_report(db)
        finally:
            db.close()

    def seed(self, *rows):
        db = self.tmp.session()
        try:
            db.add_all(rows)
            db.commit()
        finally:
            db.close()


class TestDailyReportCdtSection(DailyReportCdtTestBase):
    def test_no_cdt_config_section_omitted(self):
        body = self.build()
        self.assertIn("实例总览", body)
        self.assertNotIn("CDT 流量与调度", body)
        self.assertNotIn("保活：", body)
        self.assertNotIn("均衡组", body)
        self.assertNotIn("超限标记", body)

    def test_cdt_config_section_present_with_real_db_values(self):
        now = datetime.now()
        self.seed(
            models.CdtTrafficSample(
                tenant_id=2, pool="international", used_gb=12.34,
                quota_gb=200.0, available=True, sampled_at=now),
            models.CdtTrafficSample(
                tenant_id=2, pool="china", used_gb=1.5,
                quota_gb=20.0, available=True, sampled_at=now),
            models.Keepalive(
                tenant_id=2, instance_id="i-keep-1", instance_name="保活机",
                region_id="cn-hongkong", enabled=True),
            models.BalanceGroup(
                id=1, tenant_id=2, name="均衡甲组", enabled=True,
                running_instance_id="i-bal-1"),
            models.BalanceMember(
                group_id=1, tenant_id=2, instance_id="i-bal-1",
                instance_name="均衡当班机", region_id="cn-hongkong",
                position=0, enabled=True, off_duty_action="stop"),
            models.CdtProtection(
                tenant_id=2, instance_id="i-over-1", instance_name="超限机",
                enabled=True, over_limit=True, last_used_gb=190.0),
        )
        body = self.build()
        self.assertIn("CDT 流量与调度", body)
        self.assertIn("测试-阿里云", body)
        self.assertIn("中国内地 1.50/20 GB", body)
        self.assertIn("非中国内地（含香港） 12.34/200 GB", body)
        self.assertIn("保活：共 1 台（启用 1 台，窗口暂停 0 台）", body)
        self.assertIn("均衡组「均衡甲组」", body)
        self.assertIn("当班 均衡当班机", body)
        self.assertIn("超限标记", body)
        self.assertIn("超限机", body)

    def test_only_keepalive_config_still_shows_section(self):
        # 无流量样本、只有保活配置也算有 CDT 配置，整段出现且如实写暂无采样
        self.seed(models.Keepalive(
            tenant_id=2, instance_id="i-keep-1", instance_name="保活机",
            region_id="cn-hongkong", enabled=False))
        body = self.build()
        self.assertIn("CDT 流量与调度", body)
        self.assertIn("暂无采样", body)
        self.assertIn("保活：共 1 台（启用 0 台，窗口暂停 0 台）", body)
        self.assertIn("超限标记：无", body)


if __name__ == "__main__":
    unittest.main()
