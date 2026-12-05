import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase
from django.urls import reverse
from dotenv import dotenv_values

from operations_workbench import runtime
from operations_workbench.access import ACCESS_GROUP
from operations_workbench.vendor import downtime_search


class ConnectionSettingsTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.env_path = self.root / ".env"
        self.env_path.write_text("# keep this\nUNRELATED='existing value'\n", encoding="utf-8")
        self.legacy_password = "old-fixture-password"
        (self.root / ".env.connections").write_text(json.dumps({
            "SPLUNK_HOST": "old.splunk.example",
            "SPLUNK_PORT": "8089",
            "SPLUNK_USER": "reader",
            "SPLUNK_PASSWORD": self.legacy_password,
        }), encoding="utf-8")
        self.enterContext(patch.object(runtime, "dotenv_path", return_value=self.env_path))
        self.enterContext(self.settings(OPERATIONS_RUNTIME_DIR=str(self.root)))
        self.admin = get_user_model().objects.create_user(username="admin", is_staff=True)
        self.url = reverse("operations_workbench:connection_settings")
        self.data = {
            "source": "splunk",
            "SPLUNK_HOST": "new.splunk.example",
            "SPLUNK_PORT": "8089",
            "SPLUNK_USER": "reader",
        }

    def test_group_members_can_access_workbench_but_cannot_edit_credentials(self):
        self.assertRedirects(self.client.get(self.url), f"/accounts/login/?next={self.url}")
        reader = get_user_model().objects.create_user(username="reader")
        reader.groups.add(Group.objects.create(name=ACCESS_GROUP))
        self.client.force_login(reader)
        page = self.client.get(reverse("operations_workbench:index"))
        self.assertContains(page, 'data-api-base="/tools/operations/api/"')
        self.assertNotContains(page, self.url)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.assertEqual(runtime.option("SPLUNK_HOST"), "old.splunk.example")

    def test_save_preserves_other_keys_and_round_trips_password_without_rendering_it(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertContains(response, "old.splunk.example")
        self.assertContains(response, 'type="password"')
        self.assertNotContains(response, self.legacy_password)
        self.assertIn("no-store", response["Cache-Control"])

        password = r"fixture # ${LITERAL} \" ' end"
        form = {
            **self.data, "SPLUNK_PASSWORD": password,
            "SPLUNK_CERT_SHA256": ":".join(["AB"] * 32),
            "UNRELATED": "ignored",
        }
        self.assertRedirects(self.client.post(self.url, form), self.url)
        options = dotenv_values(self.env_path, interpolate=False)
        self.assertEqual(options["SPLUNK_PASSWORD"], password)
        self.assertEqual(options["SPLUNK_CERT_SHA256"], "ab" * 32)
        self.assertEqual(options["UNRELATED"], "existing value")
        self.assertEqual(runtime.option("SPLUNK_PASSWORD"), password)
        if os.name == "posix":
            self.assertEqual(self.env_path.stat().st_mode & 0o777, 0o600)
        self.assertNotContains(self.client.get(self.url), password)

        self.assertRedirects(self.client.post(self.url, {**self.data, "SPLUNK_USER": "new-reader"}), self.url)
        self.assertEqual(runtime.option("SPLUNK_PASSWORD"), password)
        self.assertEqual(runtime.option("SPLUNK_USER"), "new-reader")

    def test_checks_csrf_input_and_deployment_overrides(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(self.url, self.data).status_code, 403)
        self.client.force_login(self.admin)
        before = self.env_path.read_bytes()
        malformed = {**self.data, "SPLUNK_PORT": "99999", "SPLUNK_PASSWORD": "fixture\nOTHER=ignored"}
        self.assertEqual(self.client.post(self.url, malformed).status_code, 400)
        self.assertEqual(self.env_path.read_bytes(), before)

        with patch.dict(os.environ, {"OPERATIONS_SPLUNK_HOST": "managed.splunk.example"}):
            self.assertRedirects(self.client.post(self.url, self.data), self.url)
            self.assertEqual(runtime.option("SPLUNK_HOST"), "managed.splunk.example")
            self.assertNotIn("SPLUNK_HOST", dotenv_values(self.env_path))

    def test_oracle_updates_are_available_to_the_existing_data_source(self):
        self.client.force_login(self.admin)
        payload = {
            "source": "oracle", "DOWNTIME_DB_HOST": "oracle.example",
            "DOWNTIME_DB_PORT": "1541", "DOWNTIME_DB_SERVICE": "reporting",
            "DOWNTIME_DB_USER": "report-reader", "DOWNTIME_DB_PASSWORD": " 'oracle-fixture' ",
            "DOWNTIME_DB_TNS_ALIAS": "Reporting", "DOWNTIME_TNS_NAME": "Reporting.ReadOnly",
            "DOWNTIME_DB_DRIVER": "jdbc",
        }
        self.assertRedirects(self.client.post(self.url, payload), self.url)
        config = downtime_search.database_status()
        self.assertTrue(config["configured"])
        self.assertEqual((config["driver"], config["port"], config["tns_name"]),
                         ("jdbc", 1541, "Reporting.ReadOnly"))
        self.assertEqual(downtime_search._required_env("DOWNTIME_DB_PASSWORD"), payload["DOWNTIME_DB_PASSWORD"])
        self.assertNotContains(self.client.get(self.url), "oracle-fixture")
        self.assertEqual(runtime.option("SPLUNK_PASSWORD"), self.legacy_password)
