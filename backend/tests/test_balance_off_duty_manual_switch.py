"""均衡 off_duty_action + 手动切换 + 保护超限 mock 测试。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v

provider / DDNS / 通知全部 mock，不发任何真实云请求、不发真实通知；
流量读数来自临时库里的 cdt_traffic_samples（international 池，配额 200 GB，
默认保护阈值 180 GB）。成员一账号一台：每成员各占一个阿里云租户。
"""
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from app.db import models
from app.providers.base import ProviderStatus
from app.services import cdt_balance_service as balance
from app.services import cdt_protection_service as protection
from tests.helpers import TempDB

RUNNING = ProviderStatus.RUNNING
STOPPED = ProviderStatus.STOPPED


class FakeProvider:
    """假阿里云 provider：记录开机/停机指令并翻转实例状态。"""

    def __init__(self, instances, used_gb):
        self.instances = {i.id: i for i in instances}
        self.used_gb = used_gb
        self.started = []
        self.stopped = []

    def list_instances(self, region_id=None):
        return list(self.instances.values())

    def power_instance(self, instance_id, action, region_id=None):
        self.started.append(instance_id)
        self.instances[instance_id].status = RUNNING

    def stop_instance_with_fallback(self, instance_id, region_id=None):
        self.stopped.append(instance_id)
        self.instances[instance_id].status = STOPPED
        return "StopCharging"

    def get_cdt_traffic(self):
        return {"available": True, "used_gb": self.used_gb}


def fake_inst(instance_id, name, status):
    return SimpleNamespace(id=instance_id, name=name, status=status,
                           public_ip="203.0.113.1")


class BalanceTestBase(unittest.TestCase):
    """租户 2（helpers 种子阿里云）+ 3 + 4，均为 cn-hongkong（international 池）。"""

    def setUp(self):
        self.tmp = TempDB()
        db = self.tmp.session()
        try:
            tenant2 = db.get(models.Tenant, 2)
            tenant2.region = "cn-hongkong"
            for tid in (3, 4):
                db.add(models.Tenant(
                    id=tid, name=f"测试-阿里云{tid}", provider="aliyun",
                    tenancy_ocid="", user_ocid="", fingerprint="",
                    private_key_ciphertext="test", region="cn-hongkong"))
            db.commit()
        finally:
            db.close()
        self.providers = {}   # tenant_id -> FakeProvider
        self.notifications = []
        self._patches = [
            patch.object(balance, "get_provider",
                         side_effect=lambda tenant: self.providers[tenant.id]),
            patch.object(balance, "send_to_all",
                         side_effect=lambda title, body, event="notification":
                         self.notifications.append(
                             {"title": title, "body": body, "event": event})),
            patch.object(balance.cdt_dns_service, "force_verify_dns_for_balance",
                         return_value=None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.close()

    def make_group(self, specs, *, running_instance_id, diff_threshold_gb=10.0):
        """specs: [(tenant_id, instance_id, name, status, used_gb, off_duty)]。

        建组 + 成员 + 每租户一条流量采样 + 对应 FakeProvider。
        返回 (group_id, {instance_id: member_id})。
        """
        db = self.tmp.session()
        try:
            group = models.BalanceGroup(
                tenant_id=2, name="测试均衡组", eval_period_hours=6,
                diff_threshold_gb=diff_threshold_gb, min_duty_minutes=30,
                enabled=True, running_instance_id=running_instance_id,
                # 刚起跑：min_duty 未满，自动评估不会换（手动切换应跳过）
                running_since=int(time.time()))
            db.add(group)
            db.flush()
            member_ids = {}
            for pos, (tid, iid, name, status, used, off_duty) in enumerate(specs):
                member = models.BalanceMember(
                    group_id=group.id, tenant_id=tid, instance_id=iid,
                    instance_name=name, region_id="cn-hongkong", position=pos,
                    enabled=True, off_duty_action=off_duty)
                db.add(member)
                db.flush()
                member_ids[iid] = member.id
                db.add(models.CdtTrafficSample(
                    tenant_id=tid, pool="international", used_gb=used,
                    quota_gb=200.0, available=True, sampled_at=datetime.now()))
                self.providers[tid] = FakeProvider([fake_inst(iid, name, status)], used)
            db.commit()
            return group.id, member_ids
        finally:
            db.close()

    def all_stopped(self):
        return [iid for p in self.providers.values() for iid in p.stopped]

    def all_started(self):
        return [iid for p in self.providers.values() for iid in p.started]


class TestOffDutyOnSettle(BalanceTestBase):
    """切换收尾：目标已 Running 结算时，旧当班按 off_duty_action 处理。"""

    def _switch_to_running_b(self, old_off_duty):
        group_id, member_ids = self.make_group(
            [(2, "i-a", "甲机", RUNNING, 50.0, old_off_duty),
             (3, "i-b", "乙机", RUNNING, 20.0, "stop")],
            running_instance_id="i-a")
        db = self.tmp.session()
        try:
            group = db.get(models.BalanceGroup, group_id)
            result = balance.manual_switch(db, group, member_ids["i-b"])
            db.commit()
            self.assertEqual(result["action"], "settled")
            self.assertEqual(db.get(models.BalanceGroup, group_id).running_instance_id,
                             "i-b")
        finally:
            db.close()

    def test_stop_member_stopped_on_settle(self):
        self._switch_to_running_b("stop")
        self.assertEqual(self.all_stopped(), ["i-a"])
        # 完成通知走 balance 类别
        self.assertEqual([n["event"] for n in self.notifications], ["balance"])

    def test_keep_running_member_not_stopped_on_settle(self):
        self._switch_to_running_b("keep_running")
        self.assertEqual(self.all_stopped(), [])
        self.assertEqual(self.providers[2].instances["i-a"].status, RUNNING)
        self.assertEqual([n["event"] for n in self.notifications], ["balance"])


class TestOffDutyOnReconcile(BalanceTestBase):
    def test_extra_running_correction_only_stops_stop_members(self):
        # 多台在跑纠正：当班甲机保留，多余的乙机（stop）停、丙机（keep_running）不动
        group_id, _ = self.make_group(
            [(2, "i-a", "甲机", RUNNING, 10.0, "stop"),
             (3, "i-b", "乙机", RUNNING, 20.0, "stop"),
             (4, "i-c", "丙机", RUNNING, 30.0, "keep_running")],
            running_instance_id="i-a")
        db = self.tmp.session()
        try:
            group = db.get(models.BalanceGroup, group_id)
            action = balance.evaluate_group_now(db, group)
            db.commit()
        finally:
            db.close()
        self.assertEqual(action, "evaluated")  # 甲机流量最低，无需切换
        self.assertEqual(self.all_stopped(), ["i-b"])
        self.assertEqual(self.providers[4].instances["i-c"].status, RUNNING)


class TestProtectionIgnoresOffDuty(BalanceTestBase):
    def test_over_limit_stops_keep_running_member(self):
        # 保护路径不读 off_duty_action：keep_running 成员超限照停
        group_id, _ = self.make_group(
            [(2, "i-a", "甲机", RUNNING, 190.0, "keep_running")],
            running_instance_id="i-a")
        with patch.object(protection, "SessionLocal", self.tmp.Session), \
                patch.object(protection, "get_provider",
                             side_effect=lambda tenant: self.providers[tenant.id]), \
                patch.object(protection, "send_to_all",
                             side_effect=lambda title, body, event="notification":
                             self.notifications.append(
                                 {"title": title, "body": body, "event": event})):
            summary = protection.run_protection_for_tenant(2)
        self.assertEqual(summary["stopped"], 1, summary)
        self.assertEqual(self.all_stopped(), ["i-a"])
        self.assertEqual([n["event"] for n in self.notifications], ["limit_stop"])
        db = self.tmp.session()
        try:
            row = db.query(models.CdtProtection).filter_by(
                tenant_id=2, instance_id="i-a").one()
            self.assertTrue(row.over_limit)
            # 成员的 keep_running 设置本身不被保护改动
            member = db.query(models.BalanceMember).filter_by(
                group_id=group_id, instance_id="i-a").one()
            self.assertEqual(member.off_duty_action, "keep_running")
        finally:
            db.close()


class TestManualSwitch(BalanceTestBase):
    def test_switches_even_if_diff_and_min_duty_not_met(self):
        # 差值 1 GB < 阈值 10 GB、且当班刚起跑未满 30 分钟：手动切换照切
        group_id, _ = self.make_group(
            [(2, "i-a", "甲机", RUNNING, 50.0, "stop"),
             (3, "i-b", "乙机", STOPPED, 49.0, "stop")],
            running_instance_id="i-a", diff_threshold_gb=10.0)
        db = self.tmp.session()
        try:
            group = db.get(models.BalanceGroup, group_id)
            result = balance.manual_switch(db, group)  # 不传成员：切用量最少可用
            db.commit()
            self.assertEqual(result["target"].instance_id, "i-b")
            self.assertEqual(result["action"], "started")
            run = db.query(models.BalanceRun).filter_by(group_id=group_id).one()
            self.assertEqual(run.phase, "switching")
            self.assertEqual(run.target_instance_id, "i-b")
        finally:
            db.close()
        self.assertEqual(self.all_started(), ["i-b"])
        self.assertEqual(self.all_stopped(), [])  # 目标 Running 后才停旧当班

    def test_specified_member_wins_over_lowest(self):
        # 指定丙机（用量 40，非最低）：切丙机，不切用量最少的乙机（5）
        group_id, member_ids = self.make_group(
            [(2, "i-a", "甲机", RUNNING, 10.0, "stop"),
             (3, "i-b", "乙机", STOPPED, 5.0, "stop"),
             (4, "i-c", "丙机", STOPPED, 40.0, "stop")],
            running_instance_id="i-a")
        db = self.tmp.session()
        try:
            group = db.get(models.BalanceGroup, group_id)
            result = balance.manual_switch(db, group, member_ids["i-c"])
            db.commit()
            self.assertEqual(result["target"].instance_id, "i-c")
            self.assertEqual(result["action"], "started")
        finally:
            db.close()
        self.assertEqual(self.all_started(), ["i-c"])

    def test_target_already_on_duty_rejected(self):
        group_id, member_ids = self.make_group(
            [(2, "i-a", "甲机", RUNNING, 10.0, "stop"),
             (3, "i-b", "乙机", STOPPED, 5.0, "stop")],
            running_instance_id="i-a")
        db = self.tmp.session()
        try:
            group = db.get(models.BalanceGroup, group_id)
            with self.assertRaises(balance.ManualSwitchError) as ctx:
                balance.manual_switch(db, group, member_ids["i-a"])
            self.assertEqual(ctx.exception.code, 3002)
            self.assertIn("已是当班", str(ctx.exception))
        finally:
            db.close()
        self.assertEqual(self.all_started(), [])
        self.assertEqual(self.all_stopped(), [])

    def test_unknown_member_rejected_3004(self):
        group_id, _ = self.make_group(
            [(2, "i-a", "甲机", RUNNING, 10.0, "stop"),
             (3, "i-b", "乙机", STOPPED, 5.0, "stop")],
            running_instance_id="i-a")
        db = self.tmp.session()
        try:
            group = db.get(models.BalanceGroup, group_id)
            with self.assertRaises(balance.ManualSwitchError) as ctx:
                balance.manual_switch(db, group, 999999)
            self.assertEqual(ctx.exception.code, 3004)
            self.assertEqual(ctx.exception.status, 404)
        finally:
            db.close()
        self.assertEqual(self.all_started(), [])


if __name__ == "__main__":
    unittest.main()
