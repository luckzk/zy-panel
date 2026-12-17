"""boost_service._call / _wait 重试与步骤报错单测。

背景：2026-12-17 一键 500M 撞 OCI virtual_network 503 ServiceUnavailable，
裸调用直接杀死任务且报错看不出步骤。修复后 429/5xx 退避重试，
最终失败抛带步骤名的 OciApiError。

运行：cd backend && ./.venv/bin/python -m unittest tests.test_boost_retry -v
"""
import types
import unittest
from unittest import mock
from unittest.mock import patch

from oci.exceptions import ServiceError

from app.services import boost_service
from app.services.instance_service import OciApiError


def svc(status, code="ServiceUnavailable", message="down"):
    return ServiceError(status, code, {}, message)


class TestCallRetry(unittest.TestCase):
    def test_503_twice_then_success(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            if calls["n"] < 3:
                raise svc(503)
            return "ok"

        with patch.object(boost_service.time, "sleep") as sleep:
            self.assertEqual(boost_service._call("创建 NAT 网关", fn), "ok")
        self.assertEqual(calls["n"], 3)
        # 退避 5s -> 10s
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 10])

    def test_503_exhausted_error_has_step_and_status(self):
        def fn():
            raise svc(503)

        with patch.object(boost_service.time, "sleep"):
            with self.assertRaises(OciApiError) as ctx:
                boost_service._call("查询路由表", fn, attempts=3)
        self.assertIn("查询路由表失败", ctx.exception.message)
        self.assertIn("503", ctx.exception.message)
        self.assertIn("ServiceUnavailable", ctx.exception.message)

    def test_429_retried(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            if calls["n"] == 1:
                raise svc(429, "TooManyRequests", "slow down")
            return "ok"

        with patch.object(boost_service.time, "sleep"):
            self.assertEqual(boost_service._call("查询实例", fn), "ok")
        self.assertEqual(calls["n"], 2)

    def test_403_not_retried(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            raise svc(403, "NotAuthorizedOrNotFound", "nope")

        with patch.object(boost_service.time, "sleep") as sleep:
            with self.assertRaises(OciApiError) as ctx:
                boost_service._call("查询 VCN", fn)
        self.assertEqual(calls["n"], 1)
        sleep.assert_not_called()
        self.assertIn("查询 VCN失败", ctx.exception.message)

    def test_401_message(self):
        def fn():
            raise svc(401, "NotAuthenticated", "bad key")

        with self.assertRaises(OciApiError) as ctx:
            boost_service._call("查询实例", fn)
        self.assertIn("认证失败", ctx.exception.message)

    def test_delay_capped(self):
        def fn():
            raise svc(500, "InternalError", "boom")

        with patch.object(boost_service.time, "sleep") as sleep:
            with self.assertRaises(OciApiError):
                boost_service._call("创建网络负载均衡器", fn,
                                    attempts=4, base_delay=30, max_delay=30)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [30, 30, 30])


class TestWait(unittest.TestCase):
    def test_wait_tolerates_503_poll(self):
        states = iter([svc(503), "PROVISIONING", "AVAILABLE"])

        def get_state():
            v = next(states)
            if isinstance(v, Exception):
                raise v
            return v

        with patch.object(boost_service.time, "sleep"):
            boost_service._wait(get_state, "NAT 网关", timeout=60)

    def test_wait_non_retryable_raises_with_step(self):
        def get_state():
            raise svc(404, "NotAuthorizedOrNotFound", "gone")

        with self.assertRaises(OciApiError) as ctx:
            boost_service._wait(get_state, "NAT 网关", timeout=60)
        self.assertIn("等待NAT 网关就绪失败", ctx.exception.message)


if __name__ == "__main__":
    unittest.main()


class TestTranslateLimitExceeded(unittest.TestCase):
    def test_nat_gateway_limit_friendly_message(self):
        exc = svc(400, "LimitExceeded", "NAT gateway limit per VCN reached")
        err = boost_service._translate(exc, "创建 NAT 网关")
        self.assertIn("创建 NAT 网关失败", err.message)
        self.assertIn("Always Free", err.message)
        self.assertIn("限额为 0", err.message)


class TestListNatGateways(unittest.TestCase):
    def test_searches_all_compartments_without_subtree_kwarg(self):
        calls = []

        def list_nat_gateways(compartment_id, vcn_id):
            calls.append(compartment_id)
            gw = types.SimpleNamespace(id=f"gw-{compartment_id}", lifecycle_state="AVAILABLE")
            return types.SimpleNamespace(data=[gw], headers={})

        network = types.SimpleNamespace(list_nat_gateways=list_nat_gateways)
        identity = types.SimpleNamespace(
            list_compartments=lambda **kw: types.SimpleNamespace(
                data=[types.SimpleNamespace(id="comp-a"), types.SimpleNamespace(id="comp-b")],
                headers={},
            )
        )
        tenant = types.SimpleNamespace(tenancy_ocid="ocid1.tenancy.root")
        with mock.patch.object(boost_service.oci_factory, "get_identity_client", return_value=identity):
            gws = boost_service._list_nat_gateways(network, tenant, "comp-a", "vcn-1")
        self.assertEqual(calls, ["ocid1.tenancy.root", "comp-a", "comp-b"])
        self.assertEqual(len(gws), 3)

    def test_falls_back_to_instance_compartment(self):
        network = types.SimpleNamespace(
            list_nat_gateways=lambda compartment_id, vcn_id: types.SimpleNamespace(data=[], headers={})
        )
        tenant = types.SimpleNamespace(tenancy_ocid="ocid1.tenancy.root")
        with mock.patch.object(
            boost_service.oci_factory, "get_identity_client", side_effect=RuntimeError("boom")
        ):
            gws = boost_service._list_nat_gateways(network, tenant, "comp-a", "vcn-1")
        self.assertEqual(gws, [])
