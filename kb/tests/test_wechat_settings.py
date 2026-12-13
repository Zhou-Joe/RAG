"""The site-wide WeChat policy is independent of the model endpoint settings."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import WeChatConnection
from kb.models import SiteConfig


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False)
class WeChatSettingsTests(TestCase):
    def setUp(self):
        self.enterContext(patch("fos_rag.offline.configure_api_endpoints"))
        self.url = reverse("kb:settings")
        self.client.force_login(get_user_model().objects.create_user("wx-admin", is_staff=True))

    def toggle(self, enabled):
        return self.client.post(self.url, {"action": "wechat_toggle", "enabled": enabled})

    @patch("kb.wechat_ilink.start_login")
    def test_staff_can_enable_and_disable_personal_pairing(self, start_login):
        api = reverse("accounts:wechat_api")
        page = self.client.get(self.url)
        self.assertTrue(page.context["wechat_allowed"])
        self.assertFalse(page.context["wechat_enabled"])
        self.assertContains(page, 'name="action" value="wechat_toggle"')
        self.assertContains(page, 'name="enabled" value="1"')
        self.assertContains(page, ">开启微信接入</button>")
        self.assertFalse(SiteConfig.get().wechat_enabled)

        self.assertRedirects(self.toggle("1"), self.url, fetch_redirect_response=False)
        page = self.client.get(self.url)
        self.assertTrue(page.context["wechat_enabled"])
        self.assertContains(page, 'name="enabled" value="0"')
        self.assertContains(page, ">关闭微信接入</button>")
        self.assertTrue(self.client.get(api).json()["enabled"])

        self.assertRedirects(self.toggle("0"), self.url, fetch_redirect_response=False)
        self.assertFalse(SiteConfig.get().wechat_enabled)
        self.assertFalse(self.client.get(api).json()["enabled"])
        self.assertEqual(self.client.post(api, {"action": "start"}).status_code, 403)
        start_login.assert_not_called()

    def test_only_staff_can_view_or_change_policy(self):
        self.client.logout()
        for role in ("guest", "member"):
            with self.subTest(role=role):
                if role == "member":
                    self.client.force_login(get_user_model().objects.create_user("wx-member"))
                self.assertEqual(self.client.get(self.url).status_code, 302)
                self.assertEqual(self.toggle("1").status_code, 302)
                self.assertFalse(SiteConfig.get().wechat_enabled)

    def test_invalid_toggle_leaves_state_unchanged(self):
        self.toggle("1")
        self.assertEqual(self.toggle("yes").status_code, 400)
        self.assertEqual(self.client.post(self.url, {"action": "wechat_toggle"}).status_code, 400)
        self.assertTrue(SiteConfig.get().wechat_enabled)

    def test_deployment_locks_override_saved_setting_and_forbid_activation(self):
        for flag in ({"WECHAT_ENABLED": False}, {"LOCAL_ONLY": True}):
            with self.subTest(flag=flag):
                self.toggle("1")
                self.assertTrue(SiteConfig.get().wechat_enabled)
                with self.settings(**flag):
                    page = self.client.get(self.url)
                    self.assertFalse(page.context["wechat_allowed"])
                    self.assertFalse(page.context["wechat_enabled"])
                    self.assertContains(page, "FOS_WECHAT_ENABLED=0")
                    self.assertContains(page, "FOS_LOCAL_ONLY=1")
                    self.assertContains(page, "disabled>部署已锁定")
                    self.assertNotContains(page, ">开启微信接入</button>")
                    self.assertNotContains(page, ">关闭微信接入</button>")
                    self.assertEqual(self.toggle("1").status_code, 403)

    def test_remote_api_switch_does_not_control_wechat(self):
        self.client.post(self.url, {"action": "all_remote_toggle", "enabled": "1"})
        self.assertTrue(SiteConfig.get().all_remote_apis_enabled)
        self.assertFalse(SiteConfig.get().wechat_enabled)
        self.toggle("1")
        self.assertTrue(SiteConfig.get().all_remote_apis_enabled)
        self.client.post(self.url, {"action": "all_remote_toggle", "enabled": "0"})
        self.assertFalse(SiteConfig.get().all_remote_apis_enabled)
        self.assertTrue(SiteConfig.get().wechat_enabled)

    def test_disable_expires_pending_tickets_but_preserves_verified_accounts(self):
        self.toggle("1")
        state = WeChatConnection.State
        pending = []
        for step in (state.WAITING, state.SCANNED, state.PIN):
            pending.append(WeChatConnection.objects.create(
                user=get_user_model().objects.create_user(f"wx-{step}"),
                state=step, expires_at=timezone.now() + timedelta(minutes=2), encrypted_config="ticket",
            ))
        verified = WeChatConnection.objects.create(
            user=get_user_model().objects.create_user("wx-linked"), state=state.CONNECTED,
            peer_id="peer", bot_id="bot", linked_at=timezone.now(), encrypted_config="saved",
        )
        self.toggle("0")
        for ticket in pending:
            ticket.refresh_from_db()
            self.assertEqual(ticket.state, state.EXPIRED)
            self.assertFalse(ticket.encrypted_config)
            self.assertIsNone(ticket.expires_at)
        self.toggle("1")
        verified.refresh_from_db()
        self.assertEqual(verified.state, state.CONNECTED)
        self.assertEqual(verified.encrypted_config, "saved")
