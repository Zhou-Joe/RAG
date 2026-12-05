from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from kb import sharepoint_sync
from kb.feed_credentials import _cipher
from kb.models import KnowledgeBase, PersonalEntraConnection, SharePointSource
from kb.sharepoint_client import FolderError, pack, unpack
from kb.sharepoint_entra import runtime_config
from kb.tests.test_sharepoint_sync import LIST, READ, ROW, reply


class PersonalEntraTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=self.root, MEDIA_ROOT=self.root))
        self.enterContext(patch("kb.sharepoint_sync.wake"))
        self.owner = get_user_model().objects.create_user("entra-owner")
        self.other = get_user_model().objects.create_user("entra-reader", is_staff=True)
        self.client.force_login(self.owner)
        self.profile = reverse("accounts:entra_connection")
        self.tenant, self.app = str(uuid4()), str(uuid4())
        self.identity = {"sp_tenant_id": self.tenant, "sp_client_id": self.app, "sp_secret": "first-secret"}
        self.form = {"action": "create_kb", "purpose": "sharepoint", "access_level": "individual",
                     "sp_entra_scope": "personal", "sp_list_url": LIST, "sp_start": "on"}

    def save(self, **overrides):
        return self.client.post(self.profile, {"action": "save", **self.identity, **overrides})

    def create(self, name, **overrides):
        return self.client.post(reverse("kb:manage_list"), {**self.form, "name": name, **overrides},
                                HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_profile_is_private_and_rotates_for_multiple_folders_and_scheduled_work(self):
        result = self.save()
        self.assertEqual(result.url, reverse("accounts:profile") + "#entra-connection")
        row = PersonalEntraConnection.objects.get(user=self.owner)
        self.assertNotIn("first-secret", row.encrypted_secret)
        self.assertNotContains(self.client.get(reverse("accounts:profile")), "first-secret")
        self.assertEqual(self.client.get(self.profile).json(), {"configured": True})
        self.assertEqual(self.create("First folder").status_code, 200)
        self.assertEqual(self.create("Second folder", sp_provider="onedrive", sp_list_url=READ).status_code, 200)
        sources = list(SharePointSource.objects.select_related("kb").order_by("pk"))
        self.assertEqual([s.entra_owner_id for s in sources], [self.owner.pk, self.owner.pk])
        self.assertEqual([unpack(s) for s in sources], [
            {"layout": "single", "list_url": url, "content_url": ""} for url in (LIST, READ)])
        self.save(sp_secret="")
        self.save(sp_secret="", sp_client_id=str(uuid4()))
        self.assertEqual(runtime_config(sources[0])["secret"], "first-secret")
        self.assertEqual(runtime_config(sources[0])["client_id"], self.app)
        self.save(sp_secret="rotated-secret")
        with patch("kb.sharepoint_client.read_url", side_effect=[reply({"access_token": "fixture-token"}), reply([])] * 2) as http:
            self.assertEqual([r.status for r in sharepoint_sync.run_due()], ["done", "done"])
        for token, listing in zip(http.call_args_list[::2], http.call_args_list[1::2]):
            self.assertIn(self.tenant, token.args[0])
            self.assertEqual(token.kwargs["form_body"]["client_secret"], "rotated-secret")
            self.assertEqual(token.kwargs["form_body"]["client_id"], self.app)
            self.assertEqual(listing.kwargs["headers"], {"Authorization": "Bearer fixture-token"})
            self.assertNotIn("rotated-secret", str(listing))

        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.profile, {"user_id": self.owner.pk}).json(), {"configured": False})
        self.assertNotContains(self.client.get(reverse("accounts:profile")), self.tenant)
        with patch("kb.sharepoint_client.read_url") as http:
            denied = self.client.post(reverse("kb:sharepoint_preview"), {**self.form, "entra_owner_id": self.owner.pk})
        self.assertEqual(denied.status_code, 400)
        http.assert_not_called()
        self.assertEqual(self.client.post(reverse("kb:sharepoint_test", args=[sources[0].kb.slug]), self.form).status_code, 404)
        other_app = str(uuid4())
        self.save(sp_client_id=other_app, sp_secret="other-secret")
        self.assertEqual(self.create("Other folder", entra_owner_id=self.owner.pk).status_code, 200)
        other_source = SharePointSource.objects.get(kb__name="Other folder")
        self.assertEqual(runtime_config(other_source)["client_id"], other_app)
        self.assertEqual(runtime_config(sources[0])["client_id"], self.app)

    def test_first_wizard_preview_failure_and_success_have_distinct_write_effects(self):
        options = {**self.form, **self.identity}
        with patch("kb.sharepoint_client.read_url", side_effect=[reply({"access_token": "preview-token"}),
                                                               reply([ROW]), reply(b"hello")]):
            response = self.client.post(reverse("kb:sharepoint_preview"), options)
        self.assertEqual((response.status_code, response.json()["sample"]), (200, ROW["Name"]))
        self.assertFalse(PersonalEntraConnection.objects.exists())
        self.assertEqual(self.create("Broken", **self.identity, sp_layout="separate").status_code, 400)
        self.assertFalse(KnowledgeBase.objects.filter(name="Broken").exists())
        self.assertFalse(PersonalEntraConnection.objects.exists())
        self.assertEqual(self.create("First", **self.identity).status_code, 200)
        self.assertEqual(self.create("Next").status_code, 200)
        self.assertEqual(self.create("Matching retry", **self.identity).status_code, 200)
        # A stale wizard cannot overwrite the saved profile.
        self.assertEqual(self.create("Stale", **{**self.identity, "sp_secret": "unexpected"}).status_code, 400)
        first = SharePointSource.objects.get(kb__name="First")
        self.assertEqual(runtime_config(first)["secret"], "first-secret")
        self.assertNotIn("secret", unpack(first))

    def test_import_only_an_owned_library_and_preserve_other_local_connections(self):
        def legacy(name):
            kb = KnowledgeBase.objects.create(slug=name, name=name, created_by=self.owner, is_folder=True,
                                              purpose="sharepoint", visibility="individual")
            return SharePointSource.objects.create(kb=kb, connection=pack(
                {"layout": "single", "list_url": LIST, "content_url": "", "tenant_id": self.tenant,
                 "client_id": self.app, "secret": "legacy-secret"}))
        selected, other = legacy("old-folder"), legacy("separate-folder")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse("accounts:profile")), "old-folder")
        self.assertEqual(self.client.post(self.profile, {"action": "import", "source": selected.kb.slug}).status_code, 404)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("accounts:profile")), "old-folder")
        self.client.post(self.profile, {"action": "import", "source": selected.kb.slug})
        selected.refresh_from_db()
        self.assertEqual(selected.entra_owner_id, self.owner.pk)
        self.assertNotIn("secret", unpack(selected))
        self.assertEqual(runtime_config(selected)["secret"], "legacy-secret")
        self.assertEqual(self.create("Reuse").status_code, 200)
        self.save(sp_secret="new-secret")
        self.assertEqual(runtime_config(other)["secret"], "legacy-secret")
        self.assertEqual(runtime_config(selected)["secret"], "new-secret")
        legacy_settings = reverse("kb:sharepoint_settings", args=[other.kb.slug])
        changed = self.client.post(legacy_settings, {"action": "save", "sp_list_url": READ, "sp_start": "on"},
                                   HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(changed.status_code, 400)
        # Opt in explicitly, then the profile can be used with that library's chosen flow.
        changed = self.client.post(legacy_settings, {"action": "save", "sp_entra_scope": "personal",
                                   "sp_list_url": READ, "sp_start": "on"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(changed.status_code, 200)
        other.refresh_from_db()
        self.assertEqual(runtime_config(other)["secret"], "new-secret")
        self.assertEqual(unpack(other)["list_url"], READ)

    def test_removed_profile_waits_and_reuses_new_credentials_without_changing_other_users(self):
        self.save()
        self.create("Linked")
        linked = SharePointSource.objects.get(kb__name="Linked")
        self.client.post(self.profile, {"action": "remove"})
        self.assertEqual(self.client.get(self.profile).json(), {"configured": False})
        with patch("kb.sharepoint_client.read_url") as http:
            self.assertEqual(sharepoint_sync.run_due(), [])
            result = self.client.post(reverse("kb:sharepoint_settings", args=[linked.kb.slug]), {"action": "resume"},
                                      HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertEqual(result.status_code, 400)
        http.assert_not_called()
        self.save(sp_secret="new-secret")
        self.assertEqual(runtime_config(linked)["secret"], "new-secret")
        linked.kb.created_by = self.other
        linked.kb.save(update_fields=["created_by"])
        with self.assertRaises(FolderError):
            runtime_config(linked)
        SharePointSource.objects.filter(pk=linked.pk).update(next_run_at=timezone.now())
        with patch("kb.sharepoint_client.read_url") as http:
            self.assertEqual(sharepoint_sync.execute(linked.pk).status, "failed")
        http.assert_not_called()

    def test_profile_only_encryption_key_loss_is_detected(self):
        self.save()
        (self.root / "secrets" / "feed-credentials.key").unlink()
        with self.assertRaises(ValueError):
            _cipher(create=True)
        self.assertFalse((self.root / "secrets" / "feed-credentials.key").exists())
