"""Exercise the mobile mailbox wizard and owner settings with the real form handling."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import SharePointSource
from kb.sharepoint_client import pack, unpack
from kb.tests.test_sharepoint_sync import LIST, READ, reply


class OutlookBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root))
        self.wake = self.enterContext(patch("kb.sharepoint_sync.wake"))
        self.owner = get_user_model().objects.create_user("mail-browser", is_staff=True, is_superuser=True)
        self.client.force_login(self.owner)
        self.client.post(reverse("accounts:entra_connection"), {
            "action": "save", "sp_tenant_id": str(uuid4()), "sp_client_id": str(uuid4()),
            "sp_secret": "mail-browser-fixture",
        })

    @contextmanager
    def mobile_page(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                page.set_default_timeout(6000)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                           "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.add_init_script("localStorage.setItem('fos-language','en')")
                page.goto(self.live_server_url + reverse("kb:manage_list"))
                yield page
                self.assertEqual(errors, [])
            finally:
                browser.close()

    def preview(self, form, include_attachments):
        message = {"id": "mail-1", "subject": "Monthly invoice", "from": "sales@example.com",
                   "receivedDateTime": timezone.now().isoformat(), "body": "Private body"}
        if include_attachments:
            message["attachments"] = [{"id": "part-1", "name": "invoice.txt", "contentBytes": "SGVsbG8="}]
        responses = [reply({"access_token": "sample"}), reply({"value": [message]})]
        with patch("kb.sharepoint_client.read_url", side_effect=responses) as request:
            form.locator("[data-sp-test]").click()
            result = form.locator("[data-sp-result]")
            expect(result).to_contain_text("Outlook connected")
            expect(result).to_contain_text("Matching messages 1")
            expect(result).to_contain_text("Documents to import " + ("2" if include_attachments else "1"))
            self.assertNotIn("Private body", result.inner_text())
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.args[0], LIST)
        payload = request.call_args.kwargs["json_body"]
        self.assertIs(payload["includeAttachments"], include_attachments)
        self.assertEqual(payload["top"], 1)
        self.assertIn("size<200000", payload["searchQuery"])
        self.assertIn("received", payload["searchQuery"])

    def test_retry_failed_thread_files_from_document_list_without_reconnecting(self):
        from kb.models import Document, KbTracker, KnowledgeBase

        kb = KnowledgeBase.objects.create(name="Mail", slug="mail-retry", created_by=self.owner,
                                          purpose="sharepoint", visibility="individual", is_folder=True)
        source = SharePointSource.objects.create(kb=kb, provider="outlook", enabled=False)
        tracker = KbTracker.objects.create(kb=kb, enabled=True)
        item = tracker.items.create(name="Inspection", outlook_key="thread")
        tracker.rows.create(item=item, status="failed")
        for i in range(3):
            child = kb.children.create(name="File", slug=f"mail-retry-{i}", purpose="sharepoint", created_by=self.owner)
            doc = Document.objects.create(kb=child, tracker_item=item, original_name=f"report-{i}.pdf",
                                          status="failed", error_msg="Embedding unavailable")
            source.files.create(remote_id=str(i), pending=doc)
        with patch("kb.pipeline.process_document_async") as queue, self.mobile_page() as page:
            page.goto(self.live_server_url + reverse("kb:manage_detail", args=[kb.slug]))
            page.evaluate("window.beforeRetry = document")
            batch = page.locator("#retryMailIndex")
            expect(batch.locator("[data-retry-count]")).to_have_text("3")
            page.locator(".record-controls > summary").click()
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
            page.locator(".doc-retry-form button").first.click()
            expect(batch.locator("[data-retry-count]")).to_have_text("2")
            expect(page.locator(".record-controls")).to_have_attribute("open", "")
            batch.locator("button").click()
            expect(batch).to_be_hidden()
            expect(page.locator(".doc-retry-form")).to_have_count(0)
            self.assertTrue(page.evaluate("window.beforeRetry === document"))
            self.assertEqual(queue.call_count, 3)
        self.assertEqual(item.documents.filter(status="pending").count(), 3)
        self.wake.assert_not_called()

    def test_create_private_mailbox_switch_drafts_and_retest_saved_flow(self):
        with self.mobile_page() as page:
            page.locator("#openKbCreate").click()
            form = page.locator("#kbCreateForm")
            form.locator("[name=purpose][value=outlook]").check()
            form.locator("#kbCreateNext").click()
            expect(form.locator("#kbAccessLevel")).to_have_value("individual")
            expect(form.locator("[data-sp-saved]")).to_be_visible()
            expect(form.locator("[data-sp-identity], [name=sp_secret], [name=sp_token]")).to_have_count(0)
            grouping = form.locator("[name=ol_grouping]")
            expect(grouping).to_be_enabled()
            expect(grouping).to_have_value("thread")
            expect(form.locator("#olGroupingHint")).to_contain_text("without a conversation ID")
            self.assertEqual(grouping.locator("option").evaluate_all("opts => opts.map(o => o.value)"),
                             ["thread", "message", "separate"])
            form.locator("#kbCreateName").fill("Invoices")
            form.locator("[name=sp_list_url]").fill(LIST)
            form.locator("[name=ol_sender]").fill("@example.com")
            form.locator("[name=ol_subject]").fill("invoice")
            form.locator("[name=ol_days]").fill("30")
            form.locator("[name=sp_interval]").select_option("5")
            form.locator("[name=sp_start]").uncheck()
            form.locator(".ol-setup summary").click()
            expect(form.locator(".ol-setup code")).to_have_count(4)
            self.assertTrue(page.locator("#kbCreateDialog").evaluate("el => el.scrollWidth <= el.clientWidth"))
            form.locator("#kbCreateBack").click()
            form.locator("[name=purpose][value=sharepoint]").check()
            form.locator("#kbCreateNext").click()
            expect(form.locator("[name=ol_mode], [name=ol_grouping]")).to_have_count(0)
            expect(form.locator("[name=sp_list_url]")).to_have_value("")
            form.locator("[name=sp_provider]").select_option("onedrive")
            form.locator("[name=sp_list_url]").fill(READ)
            form.locator("[name=sp_layout]").select_option("separate")
            form.locator("[name=sp_content_url]").fill(READ)
            form.locator("#kbCreateBack").click()
            form.locator("[name=purpose][value=outlook]").check()
            form.locator("#kbCreateNext").click()
            expect(form.locator("[name=sp_list_url]")).to_have_value(LIST)
            payload = form.evaluate("el => Array.from(new FormData(el))")
            self.assertEqual([v for k, v in payload if k == "sp_provider"], ["outlook"])
            self.assertEqual([v for k, v in payload if k == "sp_layout"], ["single"])
            self.assertEqual(dict(payload)["ol_grouping"], "thread")
            self.assertNotIn("sp_content_url", dict(payload))
            self.assertNotIn(READ, dict(payload).values())
            self.preview(form, True)
            form.locator("#kbCreateSubmit").click()
            expect(page.get_by_role("heading", name="Outlook mail sync", exact=True)).to_be_visible()
            expect(page.locator("[data-sp-busy]")).to_contain_text("Scheduled sync paused")
            settings_form = page.locator("[data-sp-settings]")
            expect(settings_form.locator("[name=sp_list_url]")).to_have_value("")
            expect(settings_form.locator("[name=ol_days]")).to_have_value("30")
            expect(settings_form.locator("[name=ol_grouping]")).to_be_disabled()
            expect(settings_form.locator("[name=ol_grouping]")).to_have_value("thread")
            expect(settings_form.locator("[name=sp_interval]")).to_have_value("5")
            expect(settings_form.locator("[name=ol_sender]")).to_have_value("@example.com")
            self.assertNotIn("mail-browser-fixture", page.content())
            self.assertNotIn(LIST, page.content())
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            settings_form.locator("[name=ol_mode]").select_option("body")
            self.preview(settings_form, False)
            with page.expect_navigation():
                settings_form.locator("[type=submit]").click()
            expect(settings_form.locator("[name=ol_mode]")).to_have_value("body")
        source = SharePointSource.objects.select_related("kb").get(kb__name="Invoices")
        self.assertEqual((source.provider, source.kb.visibility), ("outlook", "individual"))
        self.assertEqual(source.entra_owner_id, self.owner.pk)
        self.assertFalse(source.enabled)
        self.assertEqual(unpack(source)["outlook"], {
            "mode": "body", "days": 30, "sender": "@example.com", "subject": "invoice", "grouping": "thread",
        })
        self.assertEqual(unpack(source)["list_url"], LIST)
        self.wake.assert_not_called()

    def test_message_grouping_and_legacy_ungrouped_settings(self):
        with self.mobile_page() as page:
            page.locator("#openKbCreate").click()
            page.locator("[name=purpose][value=outlook]").check()
            page.locator("#kbCreateNext").click()
            page.locator("#kbCreateName").fill("Individual messages")
            page.locator("[name=sp_list_url]").fill(LIST)
            page.locator("[name=ol_grouping]").select_option("message")
            expect(page.locator("[data-ol-thread]")).to_be_hidden()
            expect(page.locator("[data-ol-grouped]")).to_be_visible()
            page.locator("[name=sp_start]").uncheck()
            page.locator("#kbCreateSubmit").click()
            grouping = page.locator("[data-sp-settings] [name=ol_grouping]")
            expect(grouping).to_be_disabled()
            expect(grouping).to_have_value("message")
        source = SharePointSource.objects.get(kb__name="Individual messages")
        saved = unpack(source)
        self.assertEqual(saved["outlook"].pop("grouping"), "message")
        # A source saved before grouping was introduced keeps independent documents.
        source.connection = pack(saved)
        source.save(update_fields=["connection"])
        url = reverse("kb:sharepoint_settings", args=[source.kb.slug])
        with self.mobile_page() as page:
            page.goto(self.live_server_url + url)
            grouping = page.locator("[data-sp-settings] [name=ol_grouping]")
            expect(grouping).to_be_disabled()
            expect(grouping).to_have_value("separate")
            expect(page.locator("#olGroupingHint")).to_contain_text("Grouping is fixed")
        self.wake.assert_not_called()
