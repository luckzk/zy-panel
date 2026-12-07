"""OSS 分片上传 + ImportImage 导入镜像 mock 测试。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v

provider 全部 mock，不发任何真实阿里云请求、不真传文件、不真导入镜像。
"""
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.deps import get_current_user, get_db
from app.db import models
from app.main import app
from app.providers.aliyun import (
    AliyunProvider,
    build_import_image_params,
)
from app.providers.base import ProviderError
from app.routers import aliyun as aliyun_router
from tests.helpers import TempDB, fake_user

PART = aliyun_router.OSS_PART_SIZE


class FakeAliyun:
    """假阿里云 provider：记录分片/导入调用，可注入失败。"""

    def __init__(self):
        self.initiated = []
        self.parts = {}          # part_number -> bytes 长度
        self.completed = None
        self.aborted = []
        self.imported = None
        self.fail_part = None    # 指定分片号上传时抛错
        self.fail_complete = False
        self.import_error = None

    def initiate_multipart_upload(self, bucket, key, region_id=None):
        self.initiated.append((bucket, key, region_id))
        return "fake-upload-id"

    def upload_part(self, bucket, key, upload_id, part_number, data, region_id=None):
        if self.fail_part == part_number:
            raise ProviderError(3104, "OSS 分片上传失败：mock", 502)
        self.parts[part_number] = len(data)
        return f"etag-{part_number}"

    def complete_multipart_upload(self, bucket, key, upload_id, parts, region_id=None):
        if self.fail_complete:
            raise ProviderError(3104, "OSS 分片合并失败：mock", 502)
        self.completed = (bucket, key, upload_id, list(parts))
        return {"key": key, "etag": "final-etag", "request_id": "req-1"}

    def abort_multipart_upload(self, bucket, key, upload_id, region_id=None):
        self.aborted.append((bucket, key, upload_id))

    def put_object(self, bucket, key, data, region_id=None):
        return {"key": key, "etag": "e", "request_id": "r"}

    def import_image(self, **kw):
        if self.import_error is not None:
            raise self.import_error
        self.imported = kw
        return {"image_id": "m-fake", "task_id": "t-fake",
                "region_id": kw.get("region_id") or "cn-hangzhou"}


class RouteTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.fake = FakeAliyun()
        self._patch = patch.object(aliyun_router, "get_provider", return_value=self.fake)
        self._patch.start()
        aliyun_router._oss_sessions.clear()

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
        self._patch.stop()
        aliyun_router._oss_sessions.clear()
        app.dependency_overrides.clear()
        self.tmp.close()

    def audit_actions(self):
        db = self.tmp.session()
        try:
            return [r.action for r in db.query(models.OperationLog).all()]
        finally:
            db.close()

    def initiate(self, total_size, filename="img.qcow2"):
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload/initiate", json={
            "tenant_id": 2, "filename": filename, "prefix": "images",
            "total_size": total_size, "region_id": "cn-hongkong",
        })
        return r

    def send_part(self, session_id, n, size):
        return self.client.post(
            "/api/v1/aliyun/oss/buckets/bkt/upload/part",
            params={"tenant_id": 2, "upload_session_id": session_id, "part_number": n},
            files={"file": ("part", b"x" * size)},
        )


class MultipartUploadTest(RouteTestBase):
    def test_full_flow_two_parts(self):
        total = PART + 100
        r = self.initiate(total)
        self.assertEqual(r.json()["code"], 0, r.text)
        d = r.json()["data"]
        self.assertEqual(d["part_size"], PART)
        self.assertEqual(d["part_count"], 2)
        self.assertEqual(d["key"], "images/img.qcow2")
        sid = d["upload_session_id"]
        self.assertEqual(self.send_part(sid, 1, PART).json()["code"], 0)
        self.assertEqual(self.send_part(sid, 2, 100).json()["code"], 0)
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload/complete",
                             json={"tenant_id": 2, "upload_session_id": sid})
        self.assertEqual(r.json()["code"], 0, r.text)
        self.assertEqual(r.json()["data"]["size"], total)
        # 合并时分片按编号带 etag 提交
        self.assertEqual(self.fake.completed[3], [(1, "etag-1"), (2, "etag-2")])
        self.assertIn("aliyun.oss_object_upload", self.audit_actions())
        self.assertEqual(aliyun_router._oss_sessions, {})

    def test_part_failure_then_abort_cleans_up(self):
        sid = self.initiate(PART + 1).json()["data"]["upload_session_id"]
        self.assertEqual(self.send_part(sid, 1, PART).json()["code"], 0)
        self.fake.fail_part = 2
        r = self.send_part(sid, 2, 1)
        self.assertNotEqual(r.json()["code"], 0)
        # 前端失败后调 abort：OSS 分片被清理、会话销毁
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload/abort",
                             json={"tenant_id": 2, "upload_session_id": sid})
        self.assertTrue(r.json()["data"]["aborted"])
        self.assertEqual(self.fake.aborted, [("bkt", "images/img.qcow2", "fake-upload-id")])
        self.assertEqual(aliyun_router._oss_sessions, {})
        # abort 幂等
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload/abort",
                             json={"tenant_id": 2, "upload_session_id": sid})
        self.assertFalse(r.json()["data"]["aborted"])

    def test_complete_failure_aborts(self):
        sid = self.initiate(10).json()["data"]["upload_session_id"]
        self.send_part(sid, 1, 10)
        self.fake.fail_complete = True
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload/complete",
                             json={"tenant_id": 2, "upload_session_id": sid})
        self.assertNotEqual(r.json()["code"], 0)
        self.assertEqual(len(self.fake.aborted), 1)  # 合并失败自动 abort，不留残留
        self.assertEqual(aliyun_router._oss_sessions, {})

    def test_validation_branches(self):
        # total_size 非法 / 超上限
        self.assertEqual(self.initiate(0).json()["code"], 3002)
        r = self.initiate(aliyun_router.OSS_MAX_UPLOAD_SIZE + 1)
        self.assertEqual(r.json()["code"], 3002)
        self.assertIn("上限", r.json()["msg"])
        # 缺文件名
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload/initiate",
                             json={"tenant_id": 2, "filename": "", "total_size": 10})
        self.assertEqual(r.json()["code"], 3002)
        # 分片大小不对 / 编号越界 / 会话不存在
        sid = self.initiate(PART + 5).json()["data"]["upload_session_id"]
        self.assertEqual(self.send_part(sid, 1, 3).json()["code"], 3002)
        self.assertEqual(self.send_part(sid, 3, 5).json()["code"], 3002)
        self.assertEqual(self.send_part("nope", 1, PART).json()["code"], 3002)
        # 未传齐不能合并
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload/complete",
                             json={"tenant_id": 2, "upload_session_id": sid})
        self.assertEqual(r.json()["code"], 3002)
        self.assertIn("未上传", r.json()["msg"])

    def test_direct_upload_over_limit_rejected(self):
        r = self.client.post("/api/v1/aliyun/oss/buckets/bkt/upload",
                             params={"tenant_id": 2},
                             files={"file": ("big.bin", b"x" * (PART + 1))})
        self.assertEqual(r.json()["code"], 3002)
        self.assertIn("分片", r.json()["msg"])


class ImportImageParamsTest(unittest.TestCase):
    def test_params_assembly_defaults(self):
        p = build_import_image_params(
            region_id="cn-hongkong", image_name="my-img", oss_bucket="bkt",
            oss_object="images/a.qcow2")
        self.assertEqual(p["RegionId"], "cn-hongkong")
        self.assertEqual(p["ImageName"], "my-img")
        self.assertEqual(p["RoleName"], "AliyunECSImageImportDefaultRole")
        self.assertEqual(p["DiskDeviceMapping.1.Format"], "QCOW2")
        self.assertEqual(p["DiskDeviceMapping.1.OSSBucket"], "bkt")
        self.assertEqual(p["DiskDeviceMapping.1.OSSObject"], "images/a.qcow2")
        self.assertNotIn("DiskDeviceMapping.1.DiskImageSize", p)

    def test_params_assembly_full(self):
        p = build_import_image_params(
            region_id="cn-hangzhou", image_name="win", oss_bucket="b",
            oss_object="a.vhd", image_format="vhd", platform="Windows Server 2022",
            architecture="arm64", os_type="windows", disk_image_size=80,
            role_name="MyRole")
        self.assertEqual(p["DiskDeviceMapping.1.Format"], "VHD")  # 小写归一
        self.assertEqual(p["DiskDeviceMapping.1.DiskImageSize"], 80)
        self.assertEqual(p["RoleName"], "MyRole")
        self.assertEqual(p["OSType"], "windows")

    def test_params_validation(self):
        base = dict(region_id="cn-hangzhou", image_name="x", oss_bucket="b", oss_object="a")
        for over in ({"image_format": "ISO"}, {"architecture": "mips"},
                     {"os_type": "macos"}, {"platform": "Plan9"},
                     {"disk_image_size": 0}, {"disk_image_size": 3000}):
            with self.assertRaises(ProviderError) as cm:
                build_import_image_params(**{**base, **over})
            self.assertEqual(cm.exception.code, 3002)


class ImportImageRouteTest(RouteTestBase):
    BODY = {"tenant_id": 2, "region_id": "cn-hongkong", "image_name": "my-img",
            "oss_bucket": "bkt", "oss_object": "images/a.qcow2", "format": "QCOW2",
            "platform": "Ubuntu", "architecture": "x86_64", "os_type": "linux"}

    def test_import_success_and_audit(self):
        r = self.client.post("/api/v1/aliyun/images/import", json=self.BODY)
        self.assertEqual(r.json()["code"], 0, r.text)
        self.assertEqual(r.json()["data"]["image_id"], "m-fake")
        self.assertEqual(r.json()["data"]["task_id"], "t-fake")
        self.assertIn("aliyun.image_import", self.audit_actions())

    def test_import_missing_fields(self):
        for field in ("image_name", "oss_bucket", "oss_object"):
            r = self.client.post("/api/v1/aliyun/images/import",
                                 json={**self.BODY, field: "  "})
            self.assertEqual(r.json()["code"], 3002, field)


class ImportImageProviderTest(unittest.TestCase):
    """provider 层：_ecs mock，验参数透传与角色错误引导文案。"""

    def _provider(self):
        p = AliyunProvider.__new__(AliyunProvider)
        p.credentials = {"region_id": "cn-hangzhou"}
        return p

    def test_role_error_gets_guidance(self):
        p = self._provider()
        err = ProviderError(
            3104,
            "阿里云 API 调用失败 [ImportImage]：HTTP Status: 403 "
            "Error:NoSetRoletoECSServiceAcount ECS service account Have no right",
            502)
        with patch.object(AliyunProvider, "_ecs", side_effect=err):
            with self.assertRaises(ProviderError) as cm:
                p.import_image(image_name="x", oss_bucket="b", oss_object="a.qcow2")
        msg = cm.exception.message
        self.assertIn("NoSetRoletoECSServiceAcount", msg)       # 原错误码透出
        self.assertIn("AliyunECSImageImportDefaultRole", msg)   # 授权引导
        self.assertIn("AliyunECSImageImportRolePolicy", msg)

    def test_other_error_passthrough(self):
        p = self._provider()
        err = ProviderError(3104, "阿里云 API 调用失败 [ImportImage]：InvalidOSSObject.NotFound", 502)
        with patch.object(AliyunProvider, "_ecs", side_effect=err):
            with self.assertRaises(ProviderError) as cm:
                p.import_image(image_name="x", oss_bucket="b", oss_object="a.qcow2")
        self.assertEqual(cm.exception.message, err.message)

    def test_success_maps_response(self):
        p = self._provider()
        resp = {"ImageId": "m-1", "TaskId": "t-1", "RegionId": "cn-hongkong"}
        with patch.object(AliyunProvider, "_ecs", return_value=resp) as ecs:
            r = p.import_image(image_name="x", oss_bucket="b", oss_object="a.qcow2",
                               region_id="cn-hongkong")
        self.assertEqual(r, {"image_id": "m-1", "task_id": "t-1", "region_id": "cn-hongkong"})
        action, params = ecs.call_args[0][0], ecs.call_args[0][1]
        self.assertEqual(action, "ImportImage")
        self.assertEqual(params["DiskDeviceMapping.1.OSSBucket"], "b")


if __name__ == "__main__":
    unittest.main()
