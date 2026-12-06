"""POST /api/v1/instances/oci mock 端到端：路由 + 审计 + 回落。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v

compute / blockstorage 全部 mock，不发任何真实 OCI 请求。
"""
import re
import unittest
from unittest.mock import patch

import oci
from fastapi.testclient import TestClient

from app.core.deps import get_current_user, get_db
from app.db import models
from app.main import app
from app.routers import instances as instances_router
from tests.helpers import FakeBlockstorageClient, FakeComputeClient, TempDB, fake_user


def valid_body(**over):
    body = {
        "tenant_id": 1,
        "compartment_id": "ocid1.compartment.oc1..c",
        "availability_domain": "AD-1",
        "shape": "VM.Standard.E2.1",
        "subnet_id": "ocid1.subnet.oc1..s",
        "image_id": "ocid1.image.oc1..img",
    }
    body.update(over)
    return body


class OciRouteTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.compute = FakeComputeClient()
        self.blockstorage = FakeBlockstorageClient(availability_domain="AD-1")
        self._patches = [
            patch.object(instances_router, "get_compute_client",
                         return_value=self.compute),
            patch.object(instances_router, "get_blockstorage_client",
                         return_value=self.blockstorage),
        ]
        for p in self._patches:
            p.start()

        def override_get_db():
            db = self.tmp.session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = fake_user
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self):
        for p in self._patches:
            p.stop()
        app.dependency_overrides.clear()
        self.tmp.close()

    def post(self, body):
        return self.client.post("/api/v1/instances/oci", json=body)

    def audit_rows(self, action):
        db = self.tmp.session()
        try:
            return db.query(models.OperationLog).filter(
                models.OperationLog.action == action).all()
        finally:
            db.close()

    def snatch_tasks(self):
        db = self.tmp.session()
        try:
            return db.query(models.SnatchTask).all()
        finally:
            db.close()


class TestSuccessPath(OciRouteTestBase):
    def test_image_mode_success_and_audit(self):
        r = self.post(valid_body(display_name="test-vm"))
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()["data"]
        self.assertEqual(data["instance_id"], "ocid1.instance.oc1..fake123")
        self.assertEqual(data["display_name"], "test-vm")
        self.assertEqual(data["shape"], "VM.Standard.E2.1")
        self.assertEqual(data["availability_domain"], "AD-1")
        # 组装进 compute 的参数与请求一致
        details = self.compute.last_details
        self.assertIsInstance(details.source_details,
                              oci.core.models.InstanceSourceViaImageDetails)
        self.assertEqual(details.source_details.image_id, "ocid1.image.oc1..img")
        # 审计表多一条 oci.instance_create
        rows = self.audit_rows("oci.instance_create")
        self.assertEqual(len(rows), 1)
        self.assertIn("ocid1.instance.oc1..fake123", rows[0].detail)
        self.assertIn("test-vm", rows[0].detail)
        self.assertEqual(self.compute.calls, 1)

    def test_display_name_default_is_panel_timestamp(self):
        r = self.post(valid_body())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertRegex(r.json()["data"]["display_name"], r"^panel-\d{8}-\d{4}$")

    def test_boot_volume_same_ad_allowed(self):
        r = self.post(valid_body(image_id="",
                                 boot_volume_id="ocid1.bootvolume.oc1..bv"))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.blockstorage.calls, 1)
        self.assertIsInstance(self.compute.last_details.source_details,
                              oci.core.models.InstanceSourceViaBootVolumeDetails)

    def test_boot_volume_size_passthrough(self):
        r = self.post(valid_body(boot_volume_size_in_gbs=100))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            self.compute.last_details.source_details.boot_volume_size_in_gbs, 100)

    def test_flex_success(self):
        r = self.post(valid_body(shape="VM.Standard.A1.Flex",
                                 ocpus=2, memory_in_gbs=12))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.compute.last_details.shape_config.ocpus, 2)


class TestBootVolumeAdCheck(OciRouteTestBase):
    def test_boot_volume_ad_mismatch_returns_3002(self):
        self.blockstorage.availability_domain = "AD-2"
        r = self.post(valid_body(image_id="",
                                 boot_volume_id="ocid1.bootvolume.oc1..bv"))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 3002)
        self.assertIn("AD-2", r.json()["msg"])
        # 拦截在校验层，未调创建
        self.assertEqual(self.compute.calls, 0)

    def test_boot_volume_not_found_returns_3002(self):
        self.blockstorage.not_found = True
        r = self.post(valid_body(image_id="",
                                 boot_volume_id="ocid1.bootvolume.oc1..missing"))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 3002)
        self.assertEqual(self.compute.calls, 0)


class TestRouteValidation(OciRouteTestBase):
    def test_missing_required_field_returns_422(self):
        body = valid_body()
        del body["shape"]
        r = self.post(body)
        self.assertEqual(r.status_code, 422)

    def test_flex_missing_ocpus_returns_3002(self):
        r = self.post(valid_body(shape="VM.Standard.A1.Flex",
                                 memory_in_gbs=12))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 3002)

    def test_flex_missing_memory_returns_3002(self):
        r = self.post(valid_body(shape="VM.Standard.A1.Flex", ocpus=2))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 3002)

    def test_both_sources_empty_returns_3002(self):
        r = self.post(valid_body(image_id="", boot_volume_id=""))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 3002)

    def test_bad_ssh_key_returns_3002(self):
        r = self.post(valid_body(ssh_public_key="not-a-key"))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 3002)

    def test_non_oci_tenant_returns_400(self):
        r = self.post(valid_body(tenant_id=2))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 3002)
        self.assertEqual(self.compute.calls, 0)

    def test_missing_tenant_returns_404(self):
        r = self.post(valid_body(tenant_id=999))
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["code"], 3004)


class TestOutOfCapacityFallback(OciRouteTestBase):
    def _out_of_capacity_compute(self):
        from oci.exceptions import ServiceError

        class FailingCompute(FakeComputeClient):
            def launch_instance(self, details):
                self.calls += 1
                self.last_details = details
                raise ServiceError(400, "OutOfCapacity", {},
                                   "Out of capacity for shape VM.Standard.A1.Flex")
        return FailingCompute()

    def test_fallback_creates_running_snatch_task(self):
        self.compute = self._out_of_capacity_compute()
        with patch.object(instances_router, "get_compute_client",
                          return_value=self.compute):
            r = self.post(valid_body(shape="VM.Standard.A1.Flex",
                                     ocpus=2, memory_in_gbs=12,
                                     boot_volume_size_in_gbs=100,
                                     fallback_to_snatch=True))
        self.assertEqual(r.status_code, 502, r.text)
        payload = r.json()
        self.assertEqual(payload["code"], 3103)
        # 回落标识：前端靠它与 _translate 的同码 3103 区分
        self.assertTrue(payload["data"]["fallback_to_snatch"])
        task_id = payload["data"]["snatch_task_id"]
        tasks = self.snatch_tasks()
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task.id, task_id)
        self.assertEqual(task.status, "running")
        self.assertEqual(task.boot_volume_size_in_gbs, 100)
        self.assertEqual(task.ocpus, 2)
        self.assertEqual(task.memory_in_gbs, 12)
        # 回落审计
        rows = self.audit_rows("snatch.create")
        self.assertEqual(len(rows), 1)
        self.assertIn(str(task_id), rows[0].detail)

    def test_no_fallback_returns_3103_without_task(self):
        # _translate 把无库存（非回落）也译成 3103，但不建任务、不带回落标识；
        # 前端必须凭 data.fallback_to_snatch 区分，不能只看 code
        self.compute = self._out_of_capacity_compute()
        with patch.object(instances_router, "get_compute_client",
                          return_value=self.compute):
            r = self.post(valid_body(shape="VM.Standard.A1.Flex",
                                     ocpus=2, memory_in_gbs=12,
                                     fallback_to_snatch=False))
        self.assertEqual(r.status_code, 502, r.text)
        self.assertEqual(r.json()["code"], 3103)
        self.assertIsNone(r.json()["data"])
        self.assertEqual(self.snatch_tasks(), [])
        self.assertEqual(self.audit_rows("snatch.create"), [])


if __name__ == "__main__":
    unittest.main()
