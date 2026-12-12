"""Personal delivery settings are opt-in, user-owned and never expose workflow URLs."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import PersonalTeamsWorkflow
from .teams_workflows import email_choice_for, linked_url, linked_workflow, task_reference, teams_choices

PREFIX = "https://tenant.environment.api.powerplatform.com/workflows/"
SUFFIX = "/triggers/manual/paths/invoke?sig=fixture"
EMAIL, CHAT, CHANNEL = [PREFIX + target + SUFFIX for target in ("mail", "chat", "channel")]


class PersonalDeliveryWorkflowTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = override_settings(DATA_DIR=Path(folder.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.user = get_user_model().objects.create_user("delivery-owner")
        self.other = get_user_model().objects.create_user("delivery-other")
        self.client.force_login(self.user)
        self.endpoint = reverse("accounts:teams_workflows")
        self.profile = reverse("accounts:profile")
        self.email_ref = {"target": "email", "owner": self.user.pk}

    def save(self, **fields):
        response = self.client.post(self.endpoint, fields, follow=True)
        self.assertEqual(response.redirect_chain[0], (self.profile + "#teams-workflows", 302))
        self.assertNotContains(response, "sig=")
        return response

    def test_one_profile_form_and_read_only_status_never_expose_links(self):
        page = self.client.get(self.profile)
        self.assertContains(page, 'id="teams-workflows"')
        self.assertContains(page, "投递工作流")
        for target in ("email", "chat", "channel"):
            self.assertContains(page, f'name="{target}_workflow_url" type="password"', count=1)
        self.assertFalse(self.client.get(self.endpoint).json()["email_choice"]["saved"])
        self.assertFalse(PersonalTeamsWorkflow.objects.exists())
        with patch("kb.feed_reports.post_workflow") as send:
            page = self.save(email_workflow_url=EMAIL, chat_workflow_url=CHAT, channel_workflow_url=CHANNEL,
                             html_attachments_supported="on", owner=self.other.pk)
            send.assert_not_called()
        self.assertContains(page, 'name="html_attachments_supported" checked')
        for row in PersonalTeamsWorkflow.objects.all():
            self.assertEqual(row.user, self.user)
            self.assertNotIn("sig=", row.encrypted_url)
            self.assertNotContains(page, row.encrypted_url)
            self.assertEqual(row.html_attachments_supported, row.target == "email")
            self.assertContains(page, f'name="remove_{row.target}"')
        response = self.client.get(self.endpoint)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json(), {
            "email_choice": {"target": "email", "saved": True, "label": "邮件", "html_attachments_supported": True},
            "teams_choices": [{"target": "chat", "saved": True, "label": "个人聊天"},
                              {"target": "channel", "saved": True, "label": "团队频道"}],
        })
        self.assertEqual([value for value, _ in teams_choices()], ["chat", "channel"])
        self.client.force_login(self.other)
        status = self.client.get(self.endpoint).json()
        self.assertFalse(status["email_choice"]["saved"])
        self.assertFalse(status["email_choice"]["html_attachments_supported"])
        self.assertFalse(any(item["saved"] for item in status["teams_choices"]))
        self.assertNotContains(self.client.get(self.profile), 'name="remove_email"')
        self.save(remove_email="on", owner=self.user.pk)
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), (EMAIL, True))

    def test_url_and_capabilities_are_updated_together_without_clearing_other_settings(self):
        self.save(email_workflow_url=EMAIL, html_attachments_supported="on")
        self.save(email_workflow_url=" ", chat_workflow_url=CHAT)
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), (EMAIL, True))
        self.save(html_attachments_present="1", html_attachments_initial="0", channel_workflow_url=CHANNEL)
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), (EMAIL, True))
        self.save(html_attachments_present="1", html_attachments_initial="1")
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), (EMAIL, False))
        self.save(html_attachments_supported="on")
        self.assertTrue(email_choice_for(self.user)["html_attachments_supported"])
        replacement = EMAIL.replace("/mail/", "/new/")
        self.save(email_workflow_url=replacement)
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), (replacement, False))
        self.save(html_attachments_present="1", html_attachments_initial="1", html_attachments_supported="on",
                  remove_channel="on")
        self.assertFalse(email_choice_for(self.user)["html_attachments_supported"])
        self.save(remove_email="on", html_attachments_supported="on")
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), ("", False))
        self.assertFalse(email_choice_for(self.user)["saved"])
        self.assertEqual(linked_url({"owner": self.user.pk, "target": "chat"}, self.user.pk), CHAT)

    def test_invalid_entries_cannot_partially_change_other_destinations(self):
        self.save(email_workflow_url=EMAIL, html_attachments_supported="on", channel_workflow_url=CHANNEL)
        page = self.save(remove_email="on", channel_workflow_url="https://example.test/invalid?sig=invalid")
        self.assertContains(page, "请粘贴 Microsoft")
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), (EMAIL, True))
        self.assertEqual(linked_url({"owner": self.user.pk, "target": "channel"}, self.user.pk), CHANNEL)
        page = self.save(email_workflow_url=EMAIL, remove_email="on")
        self.assertContains(page, "请选择替换或移除同一个工作流")
        self.assertEqual(linked_workflow(self.email_ref, self.user.pk, kind="email"), (EMAIL, True))
        self.client.force_login(self.other)
        page = self.save(html_attachments_supported="on", chat_workflow_url=CHAT)
        self.assertContains(page, "请先填写邮件工作流链接")
        self.assertFalse(PersonalTeamsWorkflow.objects.filter(user=self.other).exists())

    def test_kind_and_owner_checks_apply_to_linking_and_resolution(self):
        with self.assertRaises(ValueError):
            task_reference(self.user, "email", None, kind="email")
        self.save(email_workflow_url=EMAIL, chat_workflow_url=CHAT)
        self.assertEqual(task_reference(self.user, "email", None, kind="email"), self.email_ref)
        self.assertIsNone(task_reference(self.user, "task", self.email_ref, kind="email"))
        self.assertEqual(linked_url(self.email_ref, self.user.pk), "")
        self.assertEqual(linked_workflow(self.email_ref, self.other.pk, kind="email"), ("", False))
        for target, kind in [("email", "teams"), ("chat", "email"), ("channel", "email"),
                             ("none", "email"), ("email", "desktop"), (None, "email")]:
            reference = {"owner": self.user.pk, "target": target}
            with self.subTest(target=target, kind=kind), self.assertRaises(ValueError):
                task_reference(self.user, target, reference, kind=kind)
            self.assertEqual(linked_workflow(reference, self.user.pk, kind=kind), ("", False))
        PersonalTeamsWorkflow.objects.filter(user=self.user, target="email").update(encrypted_url="broken")
        with self.assertRaisesMessage(ValueError, "无法解密邮件工作流"):
            linked_workflow(self.email_ref, self.user.pk, kind="email")

    def test_status_is_authenticated_and_writes_need_csrf(self):
        self.assertEqual(Client().get(self.endpoint).status_code, 302)
        self.assertEqual(Client().post(self.endpoint, {"email_workflow_url": EMAIL}).status_code, 302)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        self.assertEqual(browser.post(self.endpoint, {"email_workflow_url": EMAIL}).status_code, 403)
        self.assertFalse(PersonalTeamsWorkflow.objects.exists())
