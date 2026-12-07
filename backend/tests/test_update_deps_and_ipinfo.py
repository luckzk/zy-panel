"""一键更新依赖补装 + IP 总览按厂商分发 的 mock 测试。

背景（2026-12-07 服务器只读巡检发现）：
- OSS 页 500：容器缺 oss2。更新服务本有“pyproject 变更则重装依赖”，
  但它在覆盖循环之后才读旧 pyproject，读到的已是新版，永远比不出差异。
  且服务器上 pyproject 已含 oss2，只修比较顺序下一次更新仍不会补装，
  必须同时查“声明了却没装上”的包。
- IP 总览超时变空列表：串行遍历全部租户，且阿里云租户被当 OCI 查。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v
全部 mock，不碰真实账号、不真跑 pip。
"""
import io
import os
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from app.services import ipinfo_service, update_service
from tests.helpers import TempDB

PP_WITH_MISSING = (
    b'[project]\nname = "x"\nversion = "0.1"\n'
    b'dependencies = ["oss2>=2.18", "zy-panel-no-such-pkg>=1.0"]\n'
)
PP_ALL_PRESENT = (
    b'[project]\nname = "x"\nversion = "0.1"\n'
    b'dependencies = ["oss2>=2.18", "httpx>=0.27"]\n'
)


def _update_zip(pyproject: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("backend/app/main.py", "# fake\n")
        zf.writestr("backend/pyproject.toml", pyproject)
    return buf.getvalue()


class TestMissingDependencies(unittest.TestCase):
    def test_reports_only_uninstalled(self):
        self.assertEqual(
            update_service._missing_dependencies(PP_WITH_MISSING),
            ["zy-panel-no-such-pkg"],
        )

    def test_all_present_is_empty(self):
        self.assertEqual(update_service._missing_dependencies(PP_ALL_PRESENT), [])

    def test_malformed_pyproject_is_empty(self):
        self.assertEqual(update_service._missing_dependencies(b"not toml ["), [])


class TestApplyUpdateDeps(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="zy-panel-update-test-")
        self.app_root = self._tmp.name
        os.makedirs(os.path.join(self.app_root, "app"))
        self.pip_calls = []

        def fake_run(cmd, **kwargs):
            self.pip_calls.append(cmd)
            return SimpleNamespace(returncode=0)

        self._patches = [
            patch.object(update_service, "_app_root", return_value=self.app_root),
            patch.object(update_service, "_schedule_restart", lambda: None),
            patch.object(update_service.subprocess, "run", fake_run),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def _seed_current_pyproject(self, content: bytes):
        with open(os.path.join(self.app_root, "pyproject.toml"), "wb") as f:
            f.write(content)

    def test_same_pyproject_but_missing_dep_still_installs(self):
        # 服务器现状：pyproject 已是新版（含 oss2）但包没装上
        self._seed_current_pyproject(PP_WITH_MISSING)
        result = update_service.apply_update(_update_zip(PP_WITH_MISSING))
        self.assertEqual(len(self.pip_calls), 1)
        self.assertIn("补装 zy-panel-no-such-pkg", result["notes"])

    def test_changed_pyproject_installs(self):
        self._seed_current_pyproject(PP_ALL_PRESENT)
        changed = PP_ALL_PRESENT.replace(b'"0.1"', b'"0.2"')
        result = update_service.apply_update(_update_zip(changed))
        self.assertEqual(len(self.pip_calls), 1)
        self.assertIn("依赖已重装", result["notes"])

    def test_unchanged_and_all_present_skips_pip(self):
        self._seed_current_pyproject(PP_ALL_PRESENT)
        result = update_service.apply_update(_update_zip(PP_ALL_PRESENT))
        self.assertEqual(self.pip_calls, [])
        self.assertEqual(result["notes"], "")

    def test_pip_failure_is_reported_not_claimed_success(self):
        self._seed_current_pyproject(PP_WITH_MISSING)
        with patch.object(
            update_service.subprocess, "run",
            lambda cmd, **kw: SimpleNamespace(returncode=1),
        ):
            result = update_service.apply_update(_update_zip(PP_WITH_MISSING))
        self.assertIn("依赖重装失败", result["notes"])
        self.assertNotIn("依赖已重装", result["notes"])


class TestIpInfoProviderDispatch(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()  # 租户 1=OCI，2=阿里云

    def tearDown(self):
        self.tmp.close()

    def _collect(self, oci_instances, aliyun_instances):
        locations = {
            "203.0.113.1": {"country": "JP", "city": "Tokyo", "lat": 35.0,
                            "lon": 139.0, "isp": "oci-isp"},
            "203.0.113.2": {"country": "HK", "city": "Hong Kong", "lat": 22.0,
                            "lon": 114.0, "isp": "ali-isp"},
        }
        fake_provider = SimpleNamespace(
            list_instances=lambda: aliyun_instances)
        db = self.tmp.session()
        try:
            with patch.object(ipinfo_service, "list_instances",
                              return_value=oci_instances) as oci_mock, \
                 patch.object(ipinfo_service, "get_provider",
                              return_value=fake_provider) as provider_mock, \
                 patch.object(ipinfo_service, "resolve_locations",
                              return_value=locations):
                points = ipinfo_service.collect_instance_points(db)
        finally:
            db.close()
        return points, oci_mock, provider_mock

    def test_aliyun_tenant_not_queried_as_oci(self):
        points, oci_mock, provider_mock = self._collect(
            [{"display_name": "oci-vm", "public_ip": "203.0.113.1"}],
            [SimpleNamespace(name="ali-vm", public_ip="203.0.113.2")],
        )
        # OCI 查询只应被 OCI 租户调用一次，阿里云走 Provider
        self.assertEqual(oci_mock.call_count, 1)
        self.assertEqual(oci_mock.call_args[0][0].provider, "oci")
        self.assertEqual(provider_mock.call_count, 1)
        self.assertEqual(provider_mock.call_args[0][0].provider, "aliyun")
        by_ip = {p["ip"]: p for p in points}
        self.assertEqual(by_ip["203.0.113.1"]["instance_name"], "oci-vm")
        self.assertEqual(by_ip["203.0.113.2"]["instance_name"], "ali-vm")

    def test_one_tenant_failure_does_not_drop_others(self):
        locations = {"203.0.113.2": {"country": "HK", "city": "Hong Kong",
                                     "lat": 22.0, "lon": 114.0, "isp": "ali-isp"}}
        fake_provider = SimpleNamespace(
            list_instances=lambda: [SimpleNamespace(name="ali-vm",
                                                    public_ip="203.0.113.2")])
        db = self.tmp.session()
        try:
            with patch.object(ipinfo_service, "list_instances",
                              side_effect=RuntimeError("oci down")), \
                 patch.object(ipinfo_service, "get_provider",
                              return_value=fake_provider), \
                 patch.object(ipinfo_service, "resolve_locations",
                              return_value=locations):
                points = ipinfo_service.collect_instance_points(db)
        finally:
            db.close()
        self.assertEqual([p["ip"] for p in points], ["203.0.113.2"])


if __name__ == "__main__":
    unittest.main()
