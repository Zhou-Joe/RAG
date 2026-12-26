"""Exercise document organization through the actual KB document page."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import Document, DocumentFolder, DocumentPlacement, KbTracker, KnowledgeBase, TrackerItem, TrackerRow


class DocumentFolderBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media",
                                            MD_ROOT=root / "md", CHROMA_ROOT=root / "chroma"))
        self.enterContext(patch("kb.sharepoint_sync._clean_indexes"))
        self.owner = get_user_model().objects.create_user("folder-manager", is_staff=True)
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="项目资料", slug="folders-web", is_folder=True,
                                               visibility="shared", created_by=self.owner)
        self.url = self.live_server_url + reverse("kb:manage_detail", args=[self.kb.slug])

    def document(self, slug, item=None):
        child = KnowledgeBase.objects.create(name=slug, slug=slug, parent=self.kb, created_by=self.owner)
        return Document.objects.create(kb=child, original_name=slug + ".txt", file_type="txt",
                                       status="completed", tracker_item=item)

    @contextmanager
    def browser_page(self, width=1100):
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": width, "height": 844}, reduced_motion="reduce")
                page.set_default_timeout(7000)
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                           "value": cookie}])
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(self.url)
                page.evaluate("window.originalFolderPage = document")
                yield page
                self.assertTrue(page.evaluate("window.originalFolderPage === document"))
                self.assertEqual(errors, [])
            finally:
                browser.close()

    @staticmethod
    def save(page):
        dialog = page.locator("#docFolderDialog")
        expect(dialog).to_be_visible()
        page.locator("#docFolderSave").click()
        expect(dialog).to_be_hidden()

    def create(self, page, name):
        page.locator("#newDocFolder").click()
        page.locator("#docFolderName").fill(name)
        self.save(page)
        folder = page.locator("[data-open-folder]").filter(has_text=name)
        expect(folder).to_be_visible()
        return folder.get_attribute("data-open-folder")

    def move(self, page, destination):
        page.locator("#moveDocSelection").click()
        page.locator("#docFolderDestination").select_option(destination)
        self.save(page)

    def test_move_existing_group_and_document_then_reparent_and_rename_their_folder_on_mobile(self):
        tracker = KbTracker.objects.create(kb=self.kb, fields=[{"label": "编号"}], enabled=True)
        item = TrackerItem.objects.create(tracker=tracker, name="供应商原始资料")
        row = TrackerRow.objects.create(tracker=tracker, item=item, status="done", values={"编号": "P-17"})
        members = [self.document("certificate", item), self.document("specification", item)]
        loose, outside = self.document("approval"), self.document("keep")
        with self.browser_page(width=390) as page:
            status = reverse("kb:doc_status", args=[self.kb.slug])
            requests = []
            page.on("request", lambda request: requests.append(request.url))
            page.locator("#dvtGrid").click()
            parent = self.create(page, "工程资料")
            child = self.create(page, "临时文件夹")
            group = page.locator(f'.doc-item[data-entry-id="record-{item.pk}"]')
            single = page.locator(f'.doc-item[data-entry-id="{loose.pk}"]')
            sibling = page.locator(f'.doc-item[data-entry-id="{outside.pk}"]')
            group.locator(".doc-entry-select").check()
            single.locator(".doc-entry-select").check()
            self.move(page, child)
            expect(group).to_be_hidden()
            expect(single).to_be_hidden()
            expect(sibling).to_be_visible()
            folder_check = page.locator(f'.doc-folder-select[value="{child}"]')
            folder_check.check()
            page.locator("#renameDocFolder").click()
            page.locator("#docFolderName").fill("采购文件")
            self.save(page)
            nested = page.locator(f'[data-open-folder="{child}"]')
            expect(nested).to_contain_text("采购文件")
            folder_check.check()
            self.move(page, parent)
            expect(nested).to_be_hidden()
            page.locator(f'[data-open-folder="{parent}"]').click()
            nested.click()
            expect(group).to_be_visible()
            expect(single).to_be_visible()
            expect(sibling).to_be_hidden()
            page.locator("#dvtList").click()
            group.locator(".record-controls > summary").click()
            for doc in members:
                expect(group.locator(f'.record-source-row[data-doc-id="{doc.pk}"]')).to_be_visible()
            page.locator(f'[data-parent-folder="{parent}"]').click()
            expect(nested).to_be_visible()
            expect(group).to_be_hidden()
            page.locator('[data-parent-folder=""]').click()
            expect(sibling).to_be_visible()
            self.assertFalse([url for url in requests if status in url])
        row.refresh_from_db()
        self.assertEqual((row.item_id, row.status, row.values), (item.pk, "done", {"编号": "P-17"}))
        self.assertCountEqual(item.documents.values_list("pk", "kb_id"), [(d.pk, d.kb_id) for d in members])
        self.assertEqual(str(DocumentPlacement.objects.get(item=item).folder_id), child)
        self.assertEqual(str(DocumentFolder.objects.get(pk=child).parent_id), parent)

    def test_select_current_folder_only_and_confirm_recursive_delete(self):
        first, second, third, keep = (self.document(slug) for slug in ("plan", "quote", "drawing", "untouched"))
        with self.browser_page() as page:
            parent = self.create(page, "项目 A")
            page.locator(f'[data-open-folder="{parent}"]').click()
            child = self.create(page, "图纸")
            page.locator('[data-parent-folder=""]').click()
            for doc in (first, second):
                page.locator(f'[data-entry-id="{doc.pk}"] .doc-entry-select').check()
            self.move(page, parent)
            page.locator(f'[data-entry-id="{third.pk}"] .doc-entry-select').check()
            self.move(page, child)
            page.locator(f'[data-open-folder="{parent}"]').click()
            expect(page.locator(".doc-entry-select:visible")).to_have_count(2)
            page.locator("#selectAllDocEntries").check()
            expect(page.locator(".doc-entry-select:checked")).to_have_count(2)
            expect(page.locator(f'.doc-folder-select[value="{child}"]')).to_be_checked()
            page.locator("#deleteDocSelection").click()
            dialog = page.locator("#docFolderDialog")
            expect(dialog).to_be_visible()
            expect(dialog).not_to_contain_text(keep.original_name)
            page.locator("#docFolderCancel").click()
            expect(dialog).to_be_hidden()
            expect(page.locator(".doc-entry-select:visible")).to_have_count(2)
            page.locator(f'.doc-folder-select[value="{child}"]').uncheck()
            for doc in (first, second):
                page.locator(f'[data-entry-id="{doc.pk}"] .doc-entry-select').check()
            page.locator("#deleteDocSelection").click()
            self.save(page)
            expect(page.locator(".doc-entry-select:visible")).to_have_count(0)
            page.locator(f'[data-open-folder="{child}"]').click()
            expect(page.locator(f'.doc-item[data-entry-id="{third.pk}"]')).to_be_visible()
            page.locator('[data-parent-folder=""]').click()
            folder = page.locator(f'[data-open-folder="{parent}"]')
            expect(folder).to_be_visible()
            page.locator(f'.doc-folder-select[value="{parent}"]').check()
            page.locator("#deleteDocSelection").click()
            self.save(page)
            expect(folder).to_be_hidden()
            expect(page.locator(f'.doc-item[data-entry-id="{keep.pk}"]')).to_be_visible()
        self.assertEqual(list(Document.objects.values_list("pk", flat=True)), [keep.pk])
        self.assertFalse(DocumentFolder.objects.filter(kb=self.kb).exists())

    def test_delete_two_sources_retains_last_file_in_its_folder(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        item = TrackerItem.objects.create(tracker=tracker, name="分组记录")
        first, second, keep = (self.document(slug, item) for slug in ("first", "second", "last"))
        with self.browser_page() as page:
            folder = self.create(page, "供应商")
            group = page.locator(f'.doc-item[data-entry-id="record-{item.pk}"]')
            group.locator(".doc-entry-select").check()
            self.move(page, folder)
            page.locator(f'[data-open-folder="{folder}"]').click()
            group.locator(".record-controls > summary").click()
            for doc in (first, second):
                group.locator(f'.record-source-row[data-doc-id="{doc.pk}"] .doc-source-select').check()
            expect(page.locator("#moveDocSelection")).to_be_hidden()
            page.locator("#deleteDocSelection").click()
            self.save(page)
            expect(group).to_have_count(0)
            survivor = page.locator(f'.doc-item[data-entry-id="{keep.pk}"]')
            expect(survivor).to_be_visible()
            page.go_back()
            expect(survivor).to_be_hidden()
            page.go_forward()
            expect(survivor).to_be_visible()
        self.assertEqual(list(item.documents.values_list("pk", flat=True)), [keep.pk])
        self.assertEqual(str(DocumentPlacement.objects.get(item=item).folder_id), folder)

    def test_upload_to_open_folder(self):
        with patch("kb.pipeline.process_document_async"), self.browser_page() as page:
            folder = self.create(page, "资料")
            page.locator(f'[data-open-folder="{folder}"]').click()
            page.locator("#uploadPanel").evaluate("panel => panel.open = true")
            page.locator("#fileInput").set_input_files(
                {"name": "manual.txt", "mimeType": "text/plain", "buffer": b"manual"})
            page.locator("#uploadBtn").click()
            doc = page.locator(".doc-item").filter(has_text="manual.txt")
            expect(doc).to_be_visible()
            page.locator('[data-parent-folder=""]').click()
            expect(doc).to_be_hidden()
        self.assertEqual(str(DocumentPlacement.objects.get(document=Document.objects.get()).folder_id), folder)

    def test_readers_browse_saved_folders_without_mutation_controls(self):
        reader = get_user_model().objects.create_user("folder-reader")
        doc = self.document("manual")
        with self.browser_page() as page:
            folder = self.create(page, "手册")
            page.locator(f'[data-entry-id="{doc.pk}"] .doc-entry-select').check()
            self.move(page, folder)
            expect(page.locator(f'.doc-item[data-entry-id="{doc.pk}"]')).to_be_hidden()
        self.client.force_login(reader)
        with self.browser_page(width=390) as page:
            controls = page.locator("#newDocFolder, #moveDocSelection, #deleteDocSelection, #renameDocFolder, "
                                    ".doc-folder-select, .doc-entry-select")
            expect(controls).to_have_count(0)
            card = page.locator(f'.doc-item[data-entry-id="{doc.pk}"]')
            expect(card).to_be_hidden()
            page.locator(f'[data-open-folder="{folder}"]').click()
            expect(card).to_be_visible()
            expect(controls).to_have_count(0)
