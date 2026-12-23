"""Exercise the personal WeChat pairing API with a local key and a mock iLink transport."""
import base64
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from kb import wechat_ilink
from kb.models import SiteConfig
from kb.wechat_connection import State, set_enabled, unseal
from .models import WeChatConnection

TICKET = {"qrcode": "private-qr-ticket", "qrcode_img_content": "https://liteapp.weixin.qq.com/test-qr-only"}
LOGIN = {"status": "confirmed", "ilink_bot_id": "test-bot@im.bot", "ilink_user_id": "test-peer@im.wechat",
         "bot_token": "test-credential-keep-private", "baseurl": "https://ilinkai.weixin.qq.com"}


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False)
class WeChatApiTests(TestCase):
    def setUp(self):
        SiteConfig.objects.create(wechat_enabled=True)
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=self.data))
        self.start = self.enterContext(patch.object(wechat_ilink, "start_login", return_value=TICKET))
        self.poll = self.enterContext(patch.object(wechat_ilink, "poll_login", return_value=LOGIN))
        self.page, self.api = reverse("accounts:wechat"), reverse("accounts:wechat_api")
        self.alice = get_user_model().objects.create_user("wx-alice")
        self.bob = get_user_model().objects.create_user("wx-bob")
        self.other = Client()
        self.other.force_login(self.bob)
        self.client.force_login(self.alice)

    def action(self, action, session="", *, client=None, status=200, **extras):
        response = (client or self.client).post(self.api, {"action": action, "session": session, **extras})
        self.assertEqual(response.status_code, status, response.content[:100])
        self.assertIn("no-store", response["Cache-Control"])
        for secret in (*TICKET.values(), LOGIN["bot_token"], LOGIN["ilink_user_id"], LOGIN["ilink_bot_id"]):
            self.assertNotIn(secret, response.content.decode())
        data = response.json()
        self.assertIs(data["ok"], status == 200)
        return data

    def test_only_signed_in_users_and_explicit_csrf_protected_posts_can_start(self):
        guest = Client()
        for path in (self.page, self.api):
            self.assertEqual(guest.get(path).status_code, 302)
        self.assertEqual(guest.post(self.api, {"action": "start"}).status_code, 302)
        self.assertFalse(self.alice.is_staff)
        page = self.client.get(self.page)
        self.assertContains(page, self.api)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(self.client.get(self.api, {"action": "start"}).json()["state"], "off")
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.alice)
        self.assertEqual(strict.post(self.api, {"action": "start"}).status_code, 403)
        self.assertEqual(self.client.put(self.api).status_code, 405)
        self.action("unrecognized", status=400)
        self.start.assert_not_called()
        self.poll.assert_not_called()
        self.assertFalse(WeChatConnection.objects.exists())

    def test_private_qr_scanned_redirect_pin_and_verified_identity(self):
        waiting = self.action("start", user_id=self.bob.pk)
        session = waiting["session"]
        self.assertEqual(waiting["state"], "waiting")
        mime, png = waiting["qr"].split(",", 1)
        self.assertEqual(mime, "data:image/png;base64")
        with Image.open(BytesIO(base64.b64decode(png, validate=True))) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.width, image.height)
            self.assertEqual(image.getextrema(), (0, 255))
        link = WeChatConnection.objects.get(user=self.alice)
        self.assertNotIn(TICKET["qrcode"], link.encrypted_config)
        self.assertEqual(unseal(link)["ticket"], TICKET["qrcode"])
        self.assertEqual(self.action("start")["session"], session)
        self.start.assert_called_once()
        self.action("pin", session, pin="123", status=400)
        self.poll.assert_not_called()
        host = "ilinkai.wechat.com"
        self.poll.return_value = {"status": "scaned_but_redirect", "redirect_host": host}
        self.assertEqual(self.action("poll", session)["state"], "scanned")
        self.poll.return_value = {"status": "need_verifycode"}
        self.assertEqual(self.action("poll", session)["state"], "pin")
        self.poll.assert_called_with(TICKET["qrcode"], host=host, pin="")
        self.poll.reset_mock()
        self.assertEqual(self.action("poll", session)["state"], "pin")
        for bad in ("", "a-b", "0" * 33):
            self.action("pin", session, status=400, pin=bad)
        self.poll.assert_not_called()
        failed = self.action("pin", session, pin="0001")
        self.assertEqual(failed["state"], "pin")
        self.assertIn("message", failed)
        self.poll.return_value = LOGIN
        done = self.action("pin", session, pin="00aB7", user_id=self.bob.pk,
                           peer_id="forged-peer", bot_id="forged-bot", bot_token="forged-token")
        self.poll.assert_called_with(TICKET["qrcode"], host=host, pin="00aB7")
        self.assertEqual(done["state"], "connected")
        self.assertNotIn("qr", done)
        self.assertNotIn("00aB7", str(done))
        self.assertFalse(done["online"])
        link.refresh_from_db()
        self.assertEqual(link.user, self.alice)
        self.assertEqual((link.bot_id, link.peer_id), (LOGIN["ilink_bot_id"], LOGIN["ilink_user_id"]))
        self.assertNotIn(LOGIN["bot_token"], link.encrypted_config)
        self.assertEqual(unseal(link)["token"], LOGIN["bot_token"])
        self.assertNotIn("ticket", unseal(link))
        self.assertNotIn("00aB7", str(unseal(link)))
        self.assertFalse(WeChatConnection.objects.filter(user=self.bob).exists())
        WeChatConnection.objects.filter(pk=link.pk).update(
            last_seen=timezone.now(), lease_owner=uuid4(), lease_until=timezone.now() + timedelta(seconds=20))
        status = self.client.get(self.api)
        self.assertTrue(status.json()["online"])
        self.assertNotContains(status, LOGIN["bot_token"])
        self.assertNotContains(status, link.encrypted_config)
        self.assertEqual(self.action("disconnect", session)["state"], "off")
        self.assertFalse(WeChatConnection.objects.exists())

    def test_another_user_cannot_read_poll_or_disconnect_by_claiming_the_session(self):
        session = self.action("start")["session"]
        status = self.other.get(self.api, {"session": session, "user_id": self.alice.pk})
        self.assertEqual(status.json()["state"], "off")
        self.assertNotIn("qr", status.json())
        self.assertNotContains(status, session)
        for action in ("poll", "disconnect"):
            self.action(action, session, client=self.other, status=409, user_id=self.alice.pk)
        self.poll.assert_not_called()
        self.assertEqual(self.action("poll", session)["state"], "connected")
        self.action("disconnect", session, client=self.other, status=409)
        self.assertEqual(self.client.get(self.api).json()["state"], "connected")

    def test_duplicate_peer_or_bot_releases_only_the_rejected_binding(self):
        session = self.action("start")["session"]
        self.action("poll", session)
        for change in ({"ilink_bot_id": "another-bot"}, {"ilink_user_id": "another-peer"}):
            with self.subTest(change=change):
                new = self.action("start", client=self.other)["session"]
                self.poll.return_value = {**LOGIN, **change}
                failed = self.action("poll", new, client=self.other)
                self.assertEqual(failed["state"], "invalid")
                rejected = WeChatConnection.objects.get(user=self.bob)
                self.assertEqual(rejected.last_error, "duplicate")
                self.assertEqual(rejected.encrypted_config, "")
                self.assertIsNone(rejected.bot_id)
                self.assertIsNone(rejected.peer_id)
                self.assertEqual(self.client.get(self.api).json()["state"], "connected")

    def test_expired_tickets_are_cleared_and_old_sessions_cannot_change_a_new_one(self):
        first = self.action("start")["session"]
        WeChatConnection.objects.filter(user=self.alice).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.action("poll", first)["state"], "expired")
        self.poll.assert_not_called()
        self.assertFalse(WeChatConnection.objects.get(user=self.alice).encrypted_config)
        second = self.action("start")["session"]
        self.assertNotEqual(first, second)
        self.action("disconnect", first, status=409)
        self.action("poll", first, status=409)
        self.poll.return_value = {"status": "expired"}
        self.assertEqual(self.action("poll", second)["state"], "expired")
        self.assertNotIn("qr", self.client.get(self.api).json())

    def test_cancel_and_reconnect_during_poll_cannot_resurrect_the_old_session(self):
        old = self.action("start")["session"]
        another_tab = Client()
        another_tab.force_login(self.alice)

        def confirm_after_reconnect(*args, **kwargs):
            self.action("disconnect", old, client=another_tab)
            self.action("start", client=another_tab)
            return LOGIN

        self.poll.side_effect = confirm_after_reconnect
        self.action("poll", old, status=409)
        current = WeChatConnection.objects.get(user=self.alice)
        self.assertNotEqual(current.session_key.hex, old)
        self.assertEqual(current.state, State.WAITING)
        self.assertIsNone(current.peer_id)
        self.assertNotIn("token", unseal(current))

    def test_disabling_during_qr_or_confirmation_does_not_create_a_binding(self):
        def toggle_during_request(*args, **kwargs):
            set_enabled(False)
            set_enabled(True)
            return TICKET

        self.start.side_effect = toggle_during_request
        self.action("start", status=409)
        self.assertFalse(WeChatConnection.objects.exists())
        self.start.side_effect = None
        session = self.action("start")["session"]
        def confirm_after_toggle(*args, **kwargs):
            toggle_during_request()
            return LOGIN

        self.poll.side_effect = confirm_after_toggle
        self.action("poll", session, status=409)
        self.assertEqual(WeChatConnection.objects.get().state, State.EXPIRED)

    def test_disabled_site_hides_navigation_but_retains_disconnect_for_linked_user(self):
        profile = reverse("accounts:profile")
        session = self.action("start")["session"]
        self.action("poll", session)
        set_enabled(False)
        self.assertNotContains(self.other.get(profile), self.page)
        self.assertContains(self.client.get(profile), self.page)
        self.assertFalse(self.client.get(self.api).json()["enabled"])
        self.action("start", status=403)
        self.action("disconnect", session)
        self.assertNotContains(self.client.get(profile), self.page)
        self.assertFalse(WeChatConnection.objects.exists())

    def test_both_disable_switches_prevent_network_calls_and_allow_disconnect(self):
        for flag in ({"WECHAT_ENABLED": False}, {"LOCAL_ONLY": True}):
            with self.subTest(flag=flag):
                session = self.action("start")["session"]
                self.start.reset_mock()
                with self.settings(**flag):
                    status = self.client.get(self.api).json()
                    self.assertFalse(status["enabled"])
                    self.assertNotIn("qr", status)
                    self.action("start", status=403)
                    self.action("poll", session, status=403)
                    self.action("disconnect", session)
                self.start.assert_not_called()
                self.poll.assert_not_called()

    def test_corrupt_pending_credentials_allow_the_user_to_start_again(self):
        original = self.action("start")["session"]
        WeChatConnection.objects.filter(user=self.alice).update(encrypted_config="broken")
        status = self.client.get(self.api)
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["state"], "invalid")
        self.assertNotIn("qr", status.json())
        self.assertNotEqual(self.action("start")["session"], original)

    def test_credential_swap_cannot_impersonate_another_user_and_allows_reconnection(self):
        original = self.action("start")["session"]
        self.action("poll", original)
        self.action("start", client=self.other)
        wrong = WeChatConnection.objects.get(user=self.bob).encrypted_config
        WeChatConnection.objects.filter(user=self.alice).update(encrypted_config=wrong)
        status = self.client.get(self.api)
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["state"], "invalid")
        self.assertNotIn("qr", status.json())
        self.assertNotContains(status, wrong)
        bad = WeChatConnection.objects.get(user=self.alice)
        self.assertEqual(bad.encrypted_config, "")
        self.assertIsNone(bad.peer_id)
        self.assertIsNone(bad.bot_id)
        self.assertEqual(self.other.get(self.api).json()["state"], "waiting")
        self.assertNotEqual(self.action("start")["session"], original)

    def test_unreadable_key_does_not_cancel_pairing_or_disconnect_the_account(self):
        session = self.action("start")["session"]
        with patch.object(Path, "read_bytes", side_effect=OSError):
            self.assertEqual(self.client.get(self.api).status_code, 503)
            self.action("poll", session, status=503)
        self.poll.assert_not_called()
        self.assertEqual(self.action("poll", session)["state"], "connected")
        before = WeChatConnection.objects.get().encrypted_config
        with patch.object(Path, "read_bytes", side_effect=OSError):
            self.assertEqual(self.client.get(self.api).status_code, 503)
        current = self.client.get(self.api).json()
        self.assertEqual((current["session"], current["state"]), (session, "connected"))
        self.assertEqual(WeChatConnection.objects.get().encrypted_config, before)

    def test_damaged_key_never_gets_replaced_and_repair_allows_a_fresh_login(self):
        current = self.action("start")["session"]
        self.action("poll", current)
        key = self.data / "secrets" / "feed-credentials.key"
        backup = key.read_bytes()
        key.write_bytes(b"damaged")
        status = self.client.get(self.api)
        self.assertEqual(status.json()["state"], "invalid")
        self.assertFalse(status.json()["online"])
        self.action("start", status=503)
        self.assertEqual(key.read_bytes(), b"damaged")
        key.write_bytes(backup)
        fresh = self.action("start")["session"]
        self.assertNotEqual(fresh, current)
        self.assertEqual(self.action("poll", fresh)["state"], "connected")

    def test_transport_failures_are_sanitized_and_do_not_create_fake_connections(self):
        self.start.side_effect = wechat_ilink.ILinkError(TICKET["qrcode"])
        self.action("start", status=502)
        self.assertFalse(WeChatConnection.objects.exists())
        self.start.side_effect = None
        session = self.action("start")["session"]
        self.poll.side_effect = wechat_ilink.ILinkError(LOGIN["bot_token"])
        self.action("poll", session, status=502)
        self.assertEqual(WeChatConnection.objects.get(user=self.alice).state, State.WAITING)
        self.action("disconnect", session)
