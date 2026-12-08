"""站点配置里的「运维数据工作台连接」：管理员可填写只读凭据，密码只写不回显。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from kb import ops_connection


class OpsConnectionTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(OPERATIONS_RUNTIME_DIR=self.folder))
        self.file = self.folder / ".env.connections"
        self.admin = get_user_model().objects.create_user("ops-admin", password="x", is_staff=True)
        get_user_model().objects.create_user("colleague", password="x")

    def store(self, values):
        ops_connection.save(values)

    def posted(self):
        return json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else {}

    # ---------- 视图层 ----------
    def test_admin_saves_credentials_and_the_page_never_shows_passwords(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("kb:settings"), {
            "action": "ops_save", "splunk_host": "splunk.internal", "splunk_port": "8089",
            "splunk_user": "shdr-readonly", "splunk_password": "sup3r-splunk",
            "oracle_user": "max_ro", "oracle_password": "sup3r-oracle",
        }, follow=True)
        self.assertTrue(any("运维数据工作台连接已保存" in str(m) for m in response.context["messages"]))
        self.assertEqual(self.posted()["SPLUNK_PASSWORD"], "sup3r-splunk")
        self.assertEqual(self.posted()["DOWNTIME_DB_USER"], "max_ro")

        page = self.client.get(reverse("kb:settings"))
        self.assertContains(page, "运维数据工作台")
        self.assertContains(page, "splunk.internal")                   # 非秘密字段回显
        self.assertNotContains(page, "sup3r-splunk")
        self.assertNotContains(page, "sup3r-oracle")
        self.assertContains(page, "已配置")

    def test_non_staff_cannot_open_or_write_the_connection(self):
        self.client.force_login(get_user_model().objects.get(username="colleague"))
        self.assertEqual(self.client.get(reverse("kb:settings")).status_code, 302)
        response = self.client.post(reverse("kb:settings"), {
            "action": "ops_save", "splunk_host": "shdr-splunk", "splunk_port": "8089",
            "splunk_user": "x", "splunk_password": "hunter2",
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.file.exists())

    # ---------- 表单语义 ----------
    def test_blank_secret_keeps_the_stored_password_and_unknown_keys_survive(self):
        self.store({"SPLUNK_HOST": "splunk.old", "SPLUNK_PORT": "8089", "SPLUNK_USER": "ro",
                    "SPLUNK_PASSWORD": "kept-one", "SPLUNK_CA_BUNDLE": "/data/ca.pem",
                    "DOWNTIME_TNS_NAME": "SHA.ReportingDB.PROD"})
        ok, message = ops_connection.apply_form({
            "splunk_host": "splunk.new", "splunk_port": "8089", "splunk_user": "ro", "splunk_password": "",
        })
        self.assertTrue(ok, message)
        stored = self.posted()
        self.assertEqual(stored["SPLUNK_HOST"], "splunk.new")
        self.assertEqual(stored["SPLUNK_PASSWORD"], "kept-one")
        self.assertEqual(stored["SPLUNK_CA_BUNDLE"], "/data/ca.pem")     # 表单没这一项，不能丢
        self.assertEqual(stored["DOWNTIME_TNS_NAME"], "SHA.ReportingDB.PROD")

    def test_half_a_source_is_rejected_and_a_first_password_is_required(self):
        ok, message = ops_connection.apply_form({"splunk_host": "splunk.internal"})
        self.assertFalse(ok)
        self.assertIn("地址、端口和只读账号", message)
        ok, message = ops_connection.apply_form({"splunk_host": "splunk.internal", "splunk_port": "8089",
                                                 "splunk_user": "ro"})
        self.assertFalse(ok)
        self.assertIn("密码", message)
        self.assertFalse(self.file.exists())

    def test_certificate_fingerprint_is_normalized_and_clearable(self):
        self.store({"SPLUNK_HOST": "s", "SPLUNK_PORT": "8089", "SPLUNK_USER": "ro", "SPLUNK_PASSWORD": "p"})
        form = {"splunk_host": "s", "splunk_port": "8089", "splunk_user": "ro"}
        ok, message = ops_connection.apply_form({**form, "splunk_fingerprint":
            "E7 75 37 27 D6 E4 64 4C 07 D8 FD FB C0 0E 55 8A 64 6A 01 67 3F 33 ED 1C 6F 8A CF DE 9F 03 AF 55"})
        self.assertTrue(ok, message)
        self.assertEqual(self.posted()["SPLUNK_CERT_SHA256"],
                         "e7753727d6e4644c07d8fdfbc00e558a646a01673f33ed1c6f8acfde9f03af55")
        ok, message = ops_connection.apply_form({**form, "splunk_cert_clear": "1"})
        self.assertTrue(ok, message)
        self.assertNotIn("SPLUNK_CERT_SHA256", self.posted())
        ok, message = ops_connection.apply_form({**form, "splunk_fingerprint": "not-hex"})
        self.assertFalse(ok)
        self.assertIn("SHA-256", message)

    def test_blank_oracle_host_override_falls_back_to_the_factory_default(self):
        self.store({"DOWNTIME_DB_USER": "ro", "DOWNTIME_DB_PASSWORD": "p", "DOWNTIME_DB_HOST": "db.override"})
        ok, message = ops_connection.apply_form({"oracle_user": "ro", "oracle_password": ""})
        self.assertTrue(ok, message)
        self.assertNotIn("DOWNTIME_DB_HOST", self.posted())

    def test_status_reports_configuration_without_leaking_secrets(self):
        self.store({"SPLUNK_HOST": "s", "SPLUNK_PORT": "8089", "SPLUNK_USER": "ro",
                    "SPLUNK_PASSWORD": "sup3r-stored", "DOWNTIME_DB_USER": "ro"})
        status = ops_connection.status()
        self.assertTrue(status["splunk"]["configured"])
        self.assertEqual(status["splunk"]["user"], "ro")
        self.assertFalse(status["oracle"]["configured"])        # 只有账号没有密码
        self.assertIs(status["splunk"]["password"], True)       # 只报告有没有存
        self.assertNotIn("sup3r-stored", json.dumps(status))
