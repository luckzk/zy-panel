"""CDT 通知事件开关 mock 测试：关类不发 / 开类照发 / 非 CDT 永不拦截。

运行：cd backend && ./.venv/bin/python -m unittest discover -s tests -v

渠道发送全部 mock（替换 _SENDERS 里的 webhook 发送器），不发任何真实通知；
开关与渠道配置只落临时 SQLite 库。
"""
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.deps import get_current_user, get_db
from app.db import models
from app.main import app
from app.services import notification_service as ns
from tests.helpers import TempDB, fake_user


class NotificationSwitchTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDB()
        self.sent = []

        def fake_sender(cfg, title, body, event="notification"):
            self.sent.append({"cfg": cfg, "title": title, "body": body, "event": event})
            return True, "发送成功（mock）"

        db = self.tmp.session()
        try:
            db.add(models.NotificationConfig(
                type="webhook", name="mock-webhook",
                config_json='{"webhook_url": "https://example.invalid/hook"}',
                enabled=True))
            db.commit()
        finally:
            db.close()
        # send_to_all / get_event_settings 无 db 参数时自建 session：指向临时库
        self._patches = [
            patch.object(ns, "SessionLocal", self.tmp.Session),
            patch.dict(ns._SENDERS, {"webhook": fake_sender}),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        app.dependency_overrides.clear()
        self.tmp.close()

    def set_switches(self, **updates):
        db = self.tmp.session()
        try:
            return ns.set_event_settings(db, updates)
        finally:
            db.close()


class TestEventSettingsStore(NotificationSwitchTestBase):
    def test_defaults_all_on(self):
        db = self.tmp.session()
        try:
            settings = ns.get_event_settings(db)
        finally:
            db.close()
        self.assertEqual(set(settings), set(ns.NOTIFY_EVENT_CATEGORIES))
        self.assertEqual(len(settings), 9)
        self.assertTrue(all(settings.values()))

    def test_partial_update_persists_and_keeps_others(self):
        settings = self.set_switches(balance=False)
        self.assertFalse(settings["balance"])
        self.assertTrue(settings["shift"])
        # 落库键名 notify_on_<类别>，且重新读仍是关
        db = self.tmp.session()
        try:
            row = db.get(models.SystemSetting, "notify_on_balance")
            self.assertIsNotNone(row)
            self.assertEqual(row.value, "0")
            self.assertFalse(ns.get_event_settings(db)["balance"])
        finally:
            db.close()

    def test_unknown_category_raises(self):
        with self.assertRaises(ValueError):
            self.set_switches(no_such_category=False)


class TestSendToAllSwitch(NotificationSwitchTestBase):
    def test_closed_category_skipped_and_sender_not_called(self):
        self.set_switches(balance=False)
        result = ns.send_to_all("均衡切换", "正文", event="balance")
        self.assertTrue(result["skipped"])
        self.assertEqual(result["event"], "balance")
        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["results"], [])
        self.assertEqual(self.sent, [])

    def test_open_category_sent(self):
        self.set_switches(balance=False, shift=True)
        result = ns.send_to_all("换班完成", "正文", event="shift")
        self.assertNotIn("skipped", result)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["event"], "shift")

    def test_reopen_after_close_sends_again(self):
        self.set_switches(limit_stop=False)
        self.assertTrue(ns.send_to_all("超限", "正文", event="limit_stop")["skipped"])
        self.set_switches(limit_stop=True)
        result = ns.send_to_all("超限", "正文", event="limit_stop")
        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.sent), 1)

    def test_test_event_never_intercepted(self):
        # 全部 CDT 类别关掉，测试发送照发
        self.set_switches(**{c: False for c in ns.NOTIFY_EVENT_CATEGORIES})
        result = ns.send_to_all("测试", "正文", event="test")
        self.assertEqual(result["sent"], 1)
        self.assertEqual([s["event"] for s in self.sent], ["test"])

    def test_non_cdt_notification_not_intercepted_even_if_error_off(self):
        # error 关只拦 CDT 的 error 类，非 CDT（event="notification"）不受影响
        self.set_switches(error=False)
        blocked = ns.send_to_all("CDT 异常", "正文", event="error")
        self.assertTrue(blocked["skipped"])
        result = ns.send_to_all("抢机成功", "正文", event="notification")
        self.assertEqual(result["sent"], 1)
        # 默认 event（不传）同样是 notification，照发
        result2 = ns.send_to_all("每日报告", "正文")
        self.assertEqual(result2["sent"], 1)
        self.assertEqual([s["event"] for s in self.sent],
                         ["notification", "notification"])


class TestEventSettingsRoute(NotificationSwitchTestBase):
    def setUp(self):
        super().setUp()

        def override_get_db():
            db = self.tmp.session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = fake_user
        self.client = TestClient(app, raise_server_exceptions=False)

    def test_get_put_roundtrip(self):
        r = self.client.get("/api/v1/notifications/event-settings")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(all(r.json()["data"].values()))

        r = self.client.put("/api/v1/notifications/event-settings",
                            json={"keepalive": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["data"]["keepalive"])
        self.assertTrue(r.json()["data"]["balance"])

        r = self.client.get("/api/v1/notifications/event-settings")
        self.assertFalse(r.json()["data"]["keepalive"])

    def test_put_unknown_category_returns_6004(self):
        r = self.client.put("/api/v1/notifications/event-settings",
                            json={"no_such_category": False})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], 6004)


if __name__ == "__main__":
    unittest.main()
