"""Background progress must not navigate, scroll the reader or replace a form."""
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import ArchivePolicy, ArchiveRecord, Document, KnowledgeBase


class ArchiveBrowserTests(StaticLiveServerTestCase):
    def test_status_changes_in_place_with_live_selection_and_editor(self):
        owner = get_user_model().objects.create_user("archive-owner")
        self.client.force_login(owner)
        kb = KnowledgeBase.objects.create(name="Manuals", slug="manuals", visibility="individual", created_by=owner)
        ArchivePolicy.objects.create(kb=kb, enabled=True, registry=True)
        for n in range(14):
            doc = Document.objects.create(kb=kb, status="completed", original_name=f"{n}.txt", file_type="txt")
            ArchiveRecord.objects.create(document=doc, status="running")
        url = self.live_server_url + reverse("kb:archive", args=[kb.slug])
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 720})
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                           "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(url)
                page.evaluate("window.archiveRoot = document.querySelector('[data-archive]')")
                first = page.locator('[data-document]').first
                first.locator('[name=document][type=checkbox]').check()
                last = page.locator('[data-document]').last
                last.locator('summary').last.click()
                editor = last.locator('select[name=kind]')
                editor.select_option('manual')
                editor.focus()
                anchor = last.bounding_box()['y']
                self.assertTrue(page.evaluate("scrollY > 0 || document.querySelector('#pageContent').scrollTop > 0"))
                def finish():
                    try:
                        ArchiveRecord.objects.update(status="ready", kind="manual")
                    finally:
                        connections.close_all()
                with ThreadPoolExecutor(max_workers=1) as worker:
                    worker.submit(finish).result()
                expect(page.locator("[data-busy][data-archive]")).to_have_count(0, timeout=10000)
                self.assertTrue(page.evaluate("window.archiveRoot === document.querySelector('[data-archive]')"))
                expect(first.locator('[name=document][type=checkbox]')).to_be_checked()
                expect(first.locator('.arc-tag')).to_have_count(1)
                expect(last.locator('[data-status] .arc-tag')).to_have_count(1)
                expect(editor).to_be_focused()
                expect(editor).to_have_value('manual')
                self.assertAlmostEqual(last.bounding_box()['y'], anchor, delta=3)
                self.assertEqual(errors, [])
            finally:
                browser.close()
