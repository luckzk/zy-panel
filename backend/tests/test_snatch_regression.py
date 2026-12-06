"""回归：抢机 worker 与 TG 向导仍走同一组装函数。

- 代码级：worker import 共享函数、旧 _build_launch_details 已删；
  TG 只建 SnatchTask 行，不自建 launch 参数。
- 行为级：用 SnatchTask 行跑 worker.attempt_create（mock compute），
  断言与旧逻辑一致的关键字段（引导卷优先 / shape_config / SSH metadata /
  display_name 带 -N 后缀而 VNIC 名不带）。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v
"""
import asyncio
import json
import os
import re
import unittest
from unittest.mock import patch

import oci

from app.db import models
from tests.helpers import FakeComputeClient, TempDB

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(relpath):
    with open(os.path.join(BACKEND_DIR, relpath), encoding="utf-8") as f:
        return f.read()


class TestSharedFunctionWiring(unittest.TestCase):
    def test_worker_imports_shared_builder(self):
        src = _read("app/workers/snatch_worker.py")
        self.assertIn(
            "from ..services.instance_create_service import "
            "InstanceCreateSpec, build_launch_details", src)
        self.assertIn("build_launch_details(", src)

    def test_worker_old_builder_deleted(self):
        src = _read("app/workers/snatch_worker.py")
        self.assertNotIn("def _build_launch_details", src)

    def test_worker_still_has_multi_ad_picker(self):
        src = _read("app/workers/snatch_worker.py")
        self.assertIn("def _pick_availability_domain", src)

    def test_router_imports_same_builder(self):
        src = _read("app/routers/instances.py")
        self.assertIn(
            "from ..services.instance_create_service import "
            "InstanceCreateSpec, build_launch_details", src)

    def test_tg_wizard_only_creates_snatch_task(self):
        src = _read("app/services/tg_menu.py")
        self.assertIn("models.SnatchTask(", src)
        # TG 向导不自建 launch 参数：不调组装函数、不直接调 OCI 创建
        self.assertNotIn("build_launch_details", src)
        self.assertNotIn("launch_instance", src)

    def test_pick_availability_domain_round_robin(self):
        from app.workers.snatch_worker import _pick_availability_domain

        class T:
            attempts = 1
            availability_domain = "AD-1"
            availability_domains = json.dumps(["AD-1", "AD-2", "AD-3"])

        self.assertEqual(_pick_availability_domain(T()), "AD-2")

        class T2:
            attempts = 0
            availability_domain = "AD-1"
            availability_domains = None

        self.assertEqual(_pick_availability_domain(T2()), "AD-1")


class TestWorkerAttemptCreate(unittest.TestCase):
    """attempt_create 走共享函数：mock compute + 临时库。"""

    def setUp(self):
        self.tmp = TempDB()
        self.compute = FakeComputeClient(
            instance_id="ocid1.instance.oc1..snatched1")
        self._patches = [
            patch("app.workers.snatch_worker.oci_factory.get_compute_client",
                  return_value=self.compute),
            # 成功通知不走真实渠道（临时库无渠道配置也应彻底隔离）
            patch("app.services.notification_service.send_to_all",
                  return_value={"sent": 0, "failed": 0, "results": []}),
        ]
        for p in self._patches:
            p.start()
        # attempt_create 用 worker 模块内的 SessionLocal（默认指真实库），
        # 换成临时库会话工厂
        import app.workers.snatch_worker as worker

        self._orig_session = worker.SessionLocal
        worker.SessionLocal = self.tmp.Session

    def tearDown(self):
        import app.workers.snatch_worker as worker

        worker.SessionLocal = self._orig_session
        for p in self._patches:
            p.stop()
        self.tmp.close()

    def _add_task(self, **over):
        kw = dict(tenant_id=1, name="迪拜ARM抢机-2C12G-一周",
                  shape="VM.Standard.A1.Flex",
                  compartment_id="ocid1.compartment.oc1..c",
                  image_id="ocid1.image.oc1..img",
                  subnet_id="ocid1.subnet.oc1..s",
                  availability_domain="AD-1",
                  ocpus=2, memory_in_gbs=12,
                  display_name="", assign_public_ip=True,
                  ssh_public_key="ssh-ed25519 AAAAC3test",
                  status="running")
        kw.update(over)
        db = self.tmp.session()
        try:
            task = models.SnatchTask(**kw)
            db.add(task)
            db.commit()
            return task.id
        finally:
            db.close()

    def _get_task(self, task_id):
        db = self.tmp.session()
        try:
            return db.get(models.SnatchTask, task_id)
        finally:
            db.close()

    def test_worker_success_matches_old_logic(self):
        from app.workers.snatch_worker import attempt_create

        task_id = self._add_task()
        asyncio.run(attempt_create(task_id))
        task = self._get_task(task_id)
        self.assertEqual(task.status, "success")
        self.assertEqual(task.created_instance_id,
                         "ocid1.instance.oc1..snatched1")
        d = self.compute.last_details
        # Flex shape_config
        self.assertEqual(d.shape_config.ocpus, 2)
        self.assertEqual(d.shape_config.memory_in_gbs, 12)
        # SSH metadata
        self.assertEqual(d.metadata,
                         {"ssh_authorized_keys": "ssh-ed25519 AAAAC3test"})
        # 镜像模式
        self.assertIsInstance(d.source_details,
                              oci.core.models.InstanceSourceViaImageDetails)
        # display_name 带 -N 后缀（attempts=0 -> -1），VNIC 名不带后缀
        self.assertEqual(d.display_name, "迪拜ARM抢机-2C12G-一周-1")
        self.assertEqual(d.create_vnic_details.display_name,
                         "迪拜ARM抢机-2C12G-一周")

    def test_worker_boot_volume_priority(self):
        from app.workers.snatch_worker import attempt_create

        task_id = self._add_task(boot_volume_id="ocid1.bootvolume.oc1..bv",
                                 boot_volume_size_in_gbs=100)
        asyncio.run(attempt_create(task_id))
        task = self._get_task(task_id)
        self.assertEqual(task.status, "success")
        d = self.compute.last_details
        # 引导卷优先于镜像；boot_volume_size_in_gbs 在引导卷模式被忽略
        self.assertIsInstance(d.source_details,
                              oci.core.models.InstanceSourceViaBootVolumeDetails)
        self.assertEqual(d.source_details.boot_volume_id,
                         "ocid1.bootvolume.oc1..bv")
        self.assertIsNone(d.image_id)

    def test_worker_multi_ad_round_robin(self):
        from app.workers.snatch_worker import attempt_create

        task_id = self._add_task(
            availability_domains=json.dumps(["AD-1", "AD-2"]),
            attempts=1)
        asyncio.run(attempt_create(task_id))
        self.assertEqual(self.compute.last_details.availability_domain, "AD-2")


if __name__ == "__main__":
    unittest.main()
