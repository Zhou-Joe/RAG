"""Exercise the upload decision using real browser file drops and the Django upload view."""
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import ArchivePolicy, Document, DocumentFolder, KbTracker, KnowledgeBase, TrackerItem


class WebRecordUploadTests(StaticLiveServerTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=root, DATA_DIR=root))
        self.enterContext(patch('kb.pipeline.process_document_async'))
        owner = get_user_model().objects.create_user('record-owner')
        self.kb = KnowledgeBase.objects.create(name='Records', slug='web-records', visibility='individual',
                                               created_by=owner, is_folder=True)
        self.client.force_login(owner)
        self.url = self.live_server_url + reverse('kb:manage_detail', args=[self.kb.slug])

    @contextmanager
    def browser_page(self, language='zh-hans', url=None):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={'width': 800, 'height': 800}, reduced_motion='reduce')
                page.set_default_timeout(5000)
                page.context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'url': self.live_server_url,
                                           'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                if language == 'en':
                    page.add_init_script("localStorage.setItem('fos-language','en')")
                page.goto(url or self.url)
                yield page
            finally:
                browser.close()

    def drop(self, page, *names):
        page.locator('.upload-area').evaluate("""
            (area, names) => {
                const transfer = new DataTransfer();
                for (const name of names) transfer.items.add(new File([name], name, {type:'text/plain'}));
                area.dispatchEvent(new DragEvent('drop', {dataTransfer:transfer, bubbles:true, cancelable:true}));
            }
        """, list(names))

    def test_append_from_documents_without_enabling_a_tracker(self):
        child = KnowledgeBase.objects.create(name="Original", slug="loose-source", parent=self.kb)
        original = Document.objects.create(kb=child, original_name="Request.txt", file_type="txt", status="completed")
        with self.browser_page() as page:
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("#dvtGrid").click()
            page.evaluate("window.beforeAppend = document")
            action = page.locator(f'#docList [data-doc-id="{original.pk}"] [data-append-document]')
            expect(action).to_have_text("追加文档")
            action.click()
            expect(page.locator("#uploadPanel")).to_have_attribute("open", "")
            expect(page.locator("#appendTarget")).to_contain_text("Request.txt")
            expect(page.locator("#appendTrackerHint")).to_be_hidden()
            page.locator("#cancelAppend").click()
            expect(page.locator("#appendTarget")).to_be_hidden()
            action.click()
            self.drop(page, "Approval.txt", "Receipt.txt")
            expect(page.locator("#uploadQueue li")).to_have_count(2)
            expect(page.locator("#appendTarget")).to_contain_text("Request.txt")
            page.locator("#uploadBtn").click()
            expect(page.locator("#toastHost")).to_contain_text("已追加文档，正在处理。")
            expect(page.locator("#docList .record-entry .record-source-row")).to_have_count(3)
            expect(page.locator("#docList [data-append-status]")).to_have_count(0)
            expect(page.locator("#docList [data-append-document]")).to_have_count(1)
            expect(page.locator("#docList > .doc-item")).to_have_count(1)
            expect(page.locator("#dvtGrid")).to_have_attribute("aria-pressed", "true")
            self.assertTrue(page.evaluate("window.beforeAppend === document"))
        original.refresh_from_db()
        self.assertFalse(KbTracker.objects.filter(kb=self.kb, enabled=True).exists())
        self.assertCountEqual(original.tracker_item.documents.values_list("original_name", flat=True),
                              ["Request.txt", "Approval.txt", "Receipt.txt"])

    def test_append_to_single_tracker_row_then_append_again_from_the_refreshed_group(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Reference"}])
        child = KnowledgeBase.objects.create(name="Original", slug="single-record", parent=self.kb)
        doc = Document.objects.create(kb=child, original_name="Order.txt", file_type="txt", status="completed")
        row = tracker.rows.create(document=doc, status="done", values={"Reference": "ORD-42"})
        with self.browser_page(url=self.url + "tracker/") as page:
            page.evaluate("window.beforeAppend = document")
            page.locator(f"#record-{row.pk} .trk-expand").click()
            expect(page.locator(f"#record-detail-{row.pk}")).to_be_visible()
            expect(page.locator('#pageContent [href*="append_to="], #pageContent [data-append-document]')).to_have_count(0)
            page.locator(".library-nav").get_by_role("link", name="文档", exact=True).click()
            expect(page.locator(".library-nav [aria-current=page]")).to_have_text("文档")
            action = page.locator("#docList [data-append-document]")
            status = page.locator("#docList [data-append-status]")
            for name, count in (("Invoice.txt", 2), ("Receipt.txt", 3)):
                expect(action).to_have_count(1)
                action.click()
                expect(page.locator("#appendTarget")).to_contain_text("Order.txt")
                expect(page.locator("#appendTrackerHint")).to_be_visible()
                expect(page.locator("#appendTrackerHint")).to_contain_text("保留手动编辑的字段")
                self.drop(page, name)
                expect(page.locator("#uploadQueue li")).to_have_count(1)
                page.locator("#uploadBtn").click()
                expect(page.locator("#toastHost")).to_contain_text("自动更新这条追踪记录")
                expect(page.locator("#docList .record-entry .record-source-row")).to_have_count(count)
                expect(status).to_have_text("追踪记录等待更新")
                self.assertTrue(page.evaluate("window.beforeAppend === document"))
            # Keep polling after indexing finishes, even when the tracker has no summary field.
            def set_state(state):
                from django.db import connections
                try:
                    tracker.rows.filter(pk=row.pk).update(status=state)
                    if state == "running":
                        Document.objects.filter(kb__parent=self.kb).update(status="completed")
                finally:
                    connections.close_all()

            # The synchronous Playwright browser owns this thread's event loop.
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(set_state, "running").result()
                expect(status).to_have_text("正在更新追踪记录", timeout=10000)
                worker.submit(set_state, "failed").result()
                expect(status).to_have_text("追踪记录更新失败", timeout=10000)
                expect(action).to_have_count(1)
        saved = tracker.rows.get()
        self.assertEqual((saved.pk, saved.values), (row.pk, {"Reference": "ORD-42"}))
        self.assertIsNone(saved.document_id)
        self.assertCountEqual(saved.item.documents.values_list("original_name", flat=True),
                              ["Order.txt", "Invoice.txt", "Receipt.txt"])

    def test_append_link_from_tracker_returns_to_the_same_record(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Reference"}])
        child = self.kb.children.create(name="Original", slug="direct-append")
        doc = Document.objects.create(kb=child, original_name="Request.txt", file_type="txt", status="completed")
        row = tracker.rows.create(document=doc, status="done")
        with self.browser_page(url=f"{self.url}?append_to={row.pk}#uploadForm") as page:
            expect(page.locator("#appendTarget")).to_have_text("Request.txt")
            self.drop(page, "receipt.txt")
            expect(page.locator("#recordMode")).to_be_hidden()
            page.locator("#uploadBtn").click()
            expect(page).to_have_url(re.compile(rf"[?]record={row.pk}#record-{row.pk}$"))
        self.assertEqual(tracker.rows.get().item.documents.count(), 2)

    def test_append_targets_the_named_record_instead_of_its_first_file(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        item = TrackerItem.objects.create(tracker=tracker, name="Inspection package")
        row = tracker.rows.create(item=item, status="done")
        child = KnowledgeBase.objects.create(name="Sources", slug="named-record", parent=self.kb)
        for name in ("Request.txt", "Inspection.txt"):
            Document.objects.create(kb=child, tracker_item=item, original_name=name, file_type="txt", status="completed")
        with self.browser_page() as page:
            card = page.locator("#docList > .record-entry")
            card.locator("[data-append-document]").click()
            expect(page.locator("#appendTarget")).to_contain_text(item.name)
            self.drop(page, "Approval.txt")
            page.locator("#uploadBtn").click()
            expect(card.locator(".record-source-row")).to_have_count(3)
            expect(card.locator(".record-open")).to_contain_text(item.name)
        self.assertEqual(tracker.rows.get().pk, row.pk)
        self.assertTrue(item.documents.filter(original_name="Approval.txt").exists())

    def test_existing_library_reveals_upload_for_button_deep_link_and_drop(self):
        child = KnowledgeBase.objects.create(name='Report', slug='report-child', parent=self.kb)
        Document.objects.create(kb=child, original_name="report.txt", status="completed")
        with self.browser_page() as page:
            form = page.locator('#uploadForm')
            expect(form).to_be_hidden()
            page.locator('#kbUploadEntry').click()
            expect(form).to_be_in_viewport()
            page.reload()
            expect(form).to_be_in_viewport()
            page.locator('#uploadPanel > summary').click()
            expect(form).to_be_hidden()
            page.locator('#uploadPanel > summary').evaluate("""summary => {
                const dataTransfer = new DataTransfer();
                dataTransfer.items.add(new File(['a'], 'example.txt'));
                summary.dispatchEvent(new DragEvent('dragenter', {dataTransfer, bubbles:true, cancelable:true}));
            }""")
            expect(form).to_be_visible()
            self.drop(page, 'example.txt')
            expect(page.locator('#uploadQueue')).to_contain_text('example.txt')

    def test_row_actions_and_batch_scope_on_mobile(self):
        child = KnowledgeBase.objects.create(name="Reports", slug="batch-child", parent=self.kb)
        for name in ("Budget.xlsx", "Contract.pdf"):
            Document.objects.create(kb=child, original_name=name, status="completed",
                                    file_type=name.rsplit(".", 1)[1])
        with self.browser_page() as page:
            page.set_viewport_size({"width": 390, "height": 800})
            for view in ("#dvtGrid", "#dvtList"):
                page.locator(view).click()
                budget = page.locator(".doc-item").filter(has_text="Budget.xlsx")
                trigger = budget.locator(".doc-more summary")
                trigger.click()
                expect(budget.locator(".doc-sheet-mode")).to_be_visible()
                expect(budget.locator(".doc-actions-panel")).to_be_in_viewport(ratio=1)
                page.keyboard.press("Escape")
                expect(trigger).to_be_focused()
                expect(budget.locator(".doc-sheet-mode")).to_be_hidden()
                trigger.click()
                page.locator("#documents h2").click()
                expect(budget.locator(".doc-sheet-mode")).to_be_hidden()
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
            expect(page.locator("#documents button:not(.dvt-btn)")).to_have_count(1)
            self.drop(page, "staged.txt")
            page.locator("#openBulkDescriptions").click()
            dialog = page.locator("#bulkDescriptionsDialog")
            expect(dialog.locator("[value=missing]")).to_be_checked()
            expect(dialog.locator("#bulkOverwriteHint")).to_be_hidden()
            dialog.locator("[value=all]").check()
            expect(dialog.locator("#bulkOverwriteHint")).to_be_visible()
            dialog.locator("[data-bulk-cancel]").click()
            page.locator("#openBulkDescriptions").click()
            expect(dialog.locator("[value=missing]")).to_be_checked()
            dialog.locator("#batchDescriptionTemplate").fill("{Project}")
            with patch("kb.ingestion.start"):
                dialog.locator("[type=submit]").click()
                expect(dialog).to_be_hidden()
            expect(budget.locator(".doc-summary-status")).to_have_text("正在生成描述…")
            expect(page.locator("#uploadQueue")).to_contain_text("staged.txt")
            page.locator("#openBulkDescriptions").click()
            expect(dialog.locator("[type=submit]")).to_be_enabled()
        self.assertEqual(Document.objects.filter(description_template="{Project}").count(), 2)

    def test_document_availability_and_retry_preserve_grid_and_uploads(self):
        child = KnowledgeBase.objects.create(name="Reports", slug="retry-child", parent=self.kb)
        doc = Document.objects.create(kb=child, original_name="report.txt", status="failed")
        with self.browser_page(language="en") as page:
            self.drop(page, "staged.txt")
            page.locator("#dvtGrid").click()
            row = page.locator(f'.doc-item[data-doc-id="{doc.pk}"]')
            page.route("**/availability/", lambda route: route.fulfill(status=400, json={"error": "Try again"}), times=1)
            row.locator(".doc-more summary").click()
            disable = row.locator('.doc-availability button[value="disable"]')
            disable.press("Enter")
            expect(page.locator("#toastHost")).to_contain_text("Try again")
            expect(disable).to_be_enabled()
            expect(disable).to_be_focused()
            page.keyboard.press("Escape")
            for action, status in (("disable", "disabled"), ("enable", "failed")):
                row.locator(".doc-more summary").click()
                row.locator(f'.doc-availability button[value="{action}"]').click()
                expect(row).to_have_attribute("data-status", status)
                expect(row.locator(".doc-more summary")).to_be_focused()
            row.locator(".doc-retry-form button").click()
            expect(row).to_have_attribute("data-status", "pending")
            expect(page.locator("#dvtGrid")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#uploadQueue")).to_contain_text("staged.txt")
        doc.refresh_from_db()
        self.assertEqual(doc.status, "pending")

    def test_pdf_visual_mode_updates_badge_without_reloading(self):
        child = KnowledgeBase.objects.create(name="Reports", slug="visual-child", parent=self.kb)
        Document.objects.create(kb=child, original_name="document.pdf", file_type="pdf", status="completed")
        with self.browser_page() as page, patch("kb.pipeline._page_embed_async"), patch("kb.pipeline._remove_page_chunks", return_value=0):
            self.drop(page, "staged.txt")
            for count in (1, 0):
                page.locator(".doc-more summary").click()
                page.locator(".page-embed-btn").click()
                page.locator('dialog[open] button[value=ok]').click()
                expect(page.locator(".badge-vis")).to_have_count(count)
            expect(page.locator("#uploadQueue")).to_contain_text("staged.txt")

    def test_spreadsheet_modes_can_be_set_before_and_after_mobile_upload(self):
        with self.browser_page() as page:
            page.set_viewport_size({"width": 390, "height": 844})
            self.drop(page, "rides.xlsx", "manual.csv")
            choices = page.locator("#uploadQueue select")
            expect(choices).to_have_count(2)
            choices.nth(0).select_option("rows")
            choices.nth(1).select_option("vector")
            page.locator("#uploadBtn").click()
            sheet = page.locator('.doc-item').filter(has_text="rides.xlsx").locator('.doc-sheet-mode')
            expect(sheet.locator("select")).to_have_value("rows")
            expect(sheet).to_be_hidden()
            self.drop(page, "next.csv")
            menu = page.locator(".doc-item").filter(has_text="rides.xlsx").locator(".doc-more summary")
            menu.focus()
            menu.press("Enter")
            expect(sheet).to_be_visible()
            sheet.locator("select").select_option("")
            sheet.locator("button").click()
            expect(sheet).to_be_hidden()
            expect(sheet.locator("select option[selected]")).to_have_attribute("value", "")
            page.locator("#descEditBtn").click()
            page.locator("#sheetDefault").select_option("rows")
            page.locator("#descSaveBtn").click()
            expect(page.locator("#kbEditDialog")).to_be_hidden()
            expect(sheet.locator("select option:checked")).to_have_text("跟随知识库（按行追踪）")
            manual = page.locator('.doc-item').filter(has_text="manual.csv").locator('.doc-sheet-mode select')
            expect(manual).to_have_value("vector")
            expect(manual.locator('option[value=""]')).to_have_text("跟随知识库（按行追踪）")
            expect(choices.locator("option:checked")).to_have_text("跟随知识库（按行追踪）")
            self.drop(page, "later.csv")
            expect(choices.locator("option:checked")).to_have_text(["跟随知识库（按行追踪）"] * 2)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        modes = dict(Document.objects.values_list("original_name", "spreadsheet_mode"))
        self.assertEqual(modes, {"rides.xlsx": "", "manual.csv": "vector"})

    def save_tracker_action(self, page, action, **fields):
        result = page.request.post(
            self.url + 'tracker/', form={'action': action, **fields},
            headers={'X-Requested-With': 'XMLHttpRequest',
                     'X-CSRFToken': page.locator('#uploadForm [name=csrfmiddlewaretoken]').input_value()})
        self.assertTrue(result.json()['ok'])

    def test_combined_pdf_choice_stays_with_the_file_on_mobile(self):
        KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label":"ID"}])
        with self.browser_page() as page:
            page.set_viewport_size({"width":390, "height":844})
            self.drop(page, "combined.pdf", "single.pdf", "note.txt")
            options = page.get_by_role("checkbox", name="合订 PDF，每份报告一条记录")
            expect(options).to_have_count(2)
            options.first.check()
            expect(page.locator("#recordPreview")).to_contain_text("按 OCR 识别出的报告数登记")
            page.get_by_role("radio", name="将所选文件合为一条记录").check()
            expect(options).to_have_count(0)
            page.get_by_role("radio", name="分别上传").check()
            expect(options.first).to_be_checked()
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
            page.locator("#uploadBtn").click()
            expect(page.locator("#uploadQueue")).to_be_hidden()
        self.assertEqual(dict(Document.objects.values_list("original_name", "split_pdf_reports")),
                         {"combined.pdf":True, "single.pdf":False, "note.txt":False})

    @contextmanager
    def held_extraction(self, result):
        release = Event()
        def infer(prompt):
            if not release.wait(20):
                raise TimeoutError("Test extraction was not released")
            return result
        with patch("kb.tracker._llm_invoke", side_effect=infer):
            try:
                yield release
            finally:
                release.set()

    def test_extraction_fills_one_row_while_the_editor_draft_and_scroll_stay_in_place(self):
        from kb.models import TrackerRow
        labels = ["Reading", *[f"Column {i}" for i in range(14)]]
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": name} for name in labels])
        child = KnowledgeBase.objects.create(name="Source", slug="live-child", parent=self.kb, created_by=self.kb.created_by)
        active_doc = Document.objects.create(kb=child, original_name="active.txt", file_type="txt",
                                             status="completed", md_content="measured value: 72")
        active = TrackerRow.objects.create(tracker=tracker, document=active_doc, status="failed")
        for i in range(21):
            doc = Document.objects.create(kb=child, original_name=f"archive-{i}.txt", file_type="txt", status="completed")
            stable = TrackerRow.objects.create(tracker=tracker, document=doc, status="done", values={"Reading": "Original"})
        with self.held_extraction('{"Reading":"72"}') as release, self.browser_page(url=self.url+"tracker/?per=25") as page:
            page.set_default_timeout(12000)
            row = page.locator(f'tr.trk-row[data-row-id="{active.pk}"]')
            other = page.locator(f'tr.trk-row[data-row-id="{stable.pk}"]')
            config = page.locator('#trackerFields')
            expect(config).to_be_hidden()
            page.locator('[data-tracker-settings]').click()
            expect(config).to_be_focused()
            config.fill("unsaved field draft")
            other.locator('.trk-row-select').check()
            row.locator('.trk-retry').click()
            expect(row).to_have_attribute("data-status", "running", timeout=12000)
            row.locator('td.c-time').click()
            other.locator('.trk-edit').click()
            editor = page.locator('#trackerCellDialog')
            value = page.locator('#trackerCellValue')
            value.fill("my draft")
            start = page.evaluate("""id => {
              window.unreloadedTracker = document.querySelector('tr.trk-row[data-row-id="'+id+'"]');
              const wrap = document.querySelector('.trk-table-wrap');
              wrap.scrollLeft = 130; wrap.scrollTop = 80;
              return [wrap.scrollLeft, wrap.scrollTop];
            }""", stable.pk)
            self.assertGreater(start[0], 0)
            self.assertGreater(start[1], 0)
            release.set()
            expect(row).to_have_attribute("data-status", "done", timeout=12000)
            expect(row.locator('.c-val').first).to_have_text('72')
            expect(row.locator('xpath=following-sibling::tr[1]')).to_be_visible()
            expect(editor).to_be_visible()
            expect(value).to_be_focused()
            expect(value).to_have_value("my draft")
            expect(config).to_have_value("unsaved field draft")
            expect(other.locator('.trk-row-select')).to_be_checked()
            self.assertTrue(other.evaluate("row => row === window.unreloadedTracker"))
            self.assertEqual(page.locator('.trk-table-wrap').evaluate("el => [el.scrollLeft, el.scrollTop]"), start)
            page.locator('#trackerCellSave').click()
            expect(other.locator('.c-val').first).to_have_text("my draft")
            expect(config).to_have_value("unsaved field draft")
            expect(row.locator('xpath=following-sibling::tr[1]')).to_be_visible()
            polls = []
            page.on('request', lambda req: polls.append(req.url) if "updates=1" in req.url else None)
            page.clock.install()
            page.clock.run_for(60000)
            self.assertEqual(polls, [])

    def test_a_selected_record_name_survives_completion_and_the_result_appears_on_deselect(self):
        from kb.models import TrackerRow
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Reading"}])
        child = KnowledgeBase.objects.create(name="Source", slug="selected-source", parent=self.kb, created_by=self.kb.created_by)
        doc = Document.objects.create(kb=child, original_name="selected-file.txt", file_type="txt", status="completed")
        target = TrackerRow.objects.create(tracker=tracker, document=doc, status="failed")
        with self.held_extraction('{"Reading":"55"}') as release, self.browser_page(url=self.url+"tracker/") as page:
            row = page.locator(f'tr.trk-row[data-row-id="{target.pk}"]')
            row.locator('.trk-retry').click()
            expect(row).to_have_attribute("data-status", "running", timeout=12000)
            row.locator('td.c-doc').evaluate("""cell => {
              window.originalTrackerDocument = document;
              const range = document.createRange();
              range.selectNodeContents(cell);
              window.getSelection().removeAllRanges();
              window.getSelection().addRange(range);
            }""")
            with page.expect_response(lambda res: "updates=1" in res.url and res.status == 200 and
                                      '55' in res.json().get("rows_html", ""), timeout=12000) as update:
                release.set()
            self.assertIn('55', update.value.json()["rows_html"])
            expect(row).to_have_attribute("data-status", "running")
            self.assertIn("selected-file.txt", page.evaluate("getSelection().toString()"))
            page.evaluate("getSelection().removeAllRanges()")
            expect(row.locator('.c-val')).to_have_text("55")
            self.assertTrue(page.evaluate("document === window.originalTrackerDocument"))

    def test_generated_drafts_can_be_cancelled_edited_and_saved_for_library_and_file(self):
        child = KnowledgeBase.objects.create(name="Manual", slug="description-manual", parent=self.kb,
                                             created_by=self.kb.created_by)
        doc = Document.objects.create(kb=child, original_name="Guide.txt", file_type="txt", status="completed",
                                      description="Old file description.", md_content="Pump alignment steps.")
        with patch("kb.descriptions._invoke", return_value="Covers pump alignment."), self.browser_page("en") as page:
            library = page.locator("#kbEditDialog")
            page.locator("#descEditBtn").click()
            library.get_by_role("button", name="Generate one sentence").click()
            expect(library.locator("[name=description]")).to_have_value("Covers pump alignment.")
            library.get_by_role("button", name="Cancel").click()
            page.locator("#descEditBtn").click()
            expect(library.locator("[name=description]")).to_have_value("")
            library.get_by_role("button", name="Generate one sentence").click()
            expect(library.locator("[name=description]")).to_have_value("Covers pump alignment.")
            library.get_by_role("button", name="Save", exact=True).click()
            expect(page.locator("#kbDescText")).to_have_text("Covers pump alignment.")
            expect(page.locator(".desc-edit-btn")).to_be_hidden()
            page.locator(".doc-more summary").click()
            page.locator(".desc-edit-btn").click()
            editor = page.locator("#documentDescriptionDialog")
            expect(editor.locator("textarea")).to_have_value("Old file description.")
            editor.get_by_role("button", name="Generate one sentence").click()
            expect(editor.locator("textarea")).to_have_value("Covers pump alignment.")
            editor.locator("textarea").fill("Field guide for pump alignment.")
            editor.get_by_role("button", name="Save", exact=True).click()
            expect(page.locator("[data-doc-desc]")).to_have_text("Field guide for pump alignment.")
            row = page.locator("#docList > .doc-item")
            caption = row.locator(".doc-main > .doc-summary")
            expect(caption.get_by_text("Field guide for pump alignment.")).to_be_visible()
            expect(caption.locator(".doc-summary-fallback")).to_be_hidden()
            page.set_viewport_size({"width": 390, "height": 800})
            for button in ("#dvtGrid", "#dvtList"):
                page.locator(button).click()
                expect(caption).to_be_visible()
                self.assertLess(row.locator(".doc-name").bounding_box()["y"], caption.bounding_box()["y"])
                self.assertLess(caption.bounding_box()["y"], row.locator(".doc-detail").bounding_box()["y"])
            page.reload()
            expect(page.locator("[data-doc-desc]")).to_have_text("Field guide for pump alignment.")
            row.locator(".doc-more summary").click()
            row.locator(".desc-edit-btn").click()
            editor.locator("textarea").fill("")
            editor.get_by_role("button", name="Save", exact=True).click()
            expect(caption.get_by_text("No description yet")).to_be_visible()
        doc.refresh_from_db()
        self.assertEqual(doc.description, "")

    def test_mobile_owner_can_review_and_open_a_scoped_chat_from_the_kb(self):
        from kb.models import TrackerRow
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": f"F{i}"} for i in range(12)])
        child = KnowledgeBase.objects.create(name="Inspection source", slug="review-source", parent=self.kb)
        doc = Document.objects.create(kb=child, original_name="inspection.txt", status="completed")
        row = TrackerRow.objects.create(document=doc, tracker=tracker, status="proposed",
                                        values={"F0":"old"}, proposed_values={"F0":"checked"})
        with self.browser_page(language="en") as page:
            page.set_viewport_size({"width":390, "height":844})
            add = page.locator("#addTrackerRecord")
            expect(add).to_be_in_viewport()
            add.click()
            expect(page.locator("#uploadForm")).to_be_in_viewport()
            page.locator('#trkEntry').click()
            queue = page.locator('[data-status-filter="proposed"]')
            queue.click()
            expect(queue).to_have_attribute("aria-current", "true")
            page.locator("#trkRecords .trk-confirm").click()
            expect(page.locator("#trkConfirmDialog")).to_be_visible()
            page.locator("#trkCfAllNew").click()
            page.locator("#trkCfOk").click()
            expect(queue.locator("b")).to_have_text("0")
            page.locator('[data-status-filter="done"]').click()
            page.locator("#trkRecords .trk-expand").click()
            page.locator('#trkRecords a[href*="scope_row="]').click()
            chat = page.frame_locator("#ragChatFrame")
            expect(chat.locator("#chatSourceName")).to_contain_text("inspection.txt")
            chat.locator("#input").fill("Which inspection is due?")
            chat.locator("#chatAttachmentPicker").set_input_files({
                "name": "note.txt", "mimeType": "text/plain", "buffer": b"draft note"})
            chat.locator("#clearChatSource").click()
            expect(chat.locator("#chatSource")).to_be_hidden()
            expect(chat.locator("#input")).to_have_value("Which inspection is due?")
            expect(chat.locator("#chatAttachmentPending")).to_contain_text("note.txt")
            self.assertNotIn("scope_row=", chat.locator("body").evaluate("() => location.href"))
            page.locator("#ragChatClose").click()
            page.goto(self.url + "tracker/")
            selected = page.locator(f"#record-{row.pk}")
            selected.evaluate("row => window.scrollBy(0, row.getBoundingClientRect().top - innerHeight / 2)")
            expect(selected.locator(".c-status")).to_be_in_viewport(ratio=1)
            expect(page.locator(".tracker-manage #trkDisable")).to_be_hidden()
            page.locator(".tracker-manage summary").click()
            expect(page.locator("#trkDisable")).to_be_visible()
            page.set_viewport_size({"width":1440, "height":900})
            expect(selected.locator(".c-status")).to_be_in_viewport()
        row.refresh_from_db()
        self.assertEqual(row.values["F0"], "checked")

    def test_dashboard_recovers_from_transient_read_error_but_does_not_retry_denied_access(self):
        from kb.models import KnowledgeFeed
        self.kb.category = "business"
        self.kb.save(update_fields=["category"])
        KnowledgeFeed.objects.create(kb=self.kb, name=self.kb.name, adapter_spec={"ingest_mode": "documents"})
        KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Reading"}])
        with self.browser_page("en") as page:
            calls = []
            def rows(route):
                calls.append(route.request.method)
                if len(calls) == 2:
                    return route.continue_()
                route.fulfill(status=503 if len(calls) == 1 else 403, content_type="text/html", body="<html>Error</html>")

            page.route("**/tracker-data/?kind=rows**", rows)
            page.reload()
            error = page.locator('#feedKbError')
            expect(page.locator('#feedKbPageInfo')).to_contain_text("0")
            expect(error).to_be_hidden()
            self.assertEqual(calls, ['GET', 'GET'])
            page.locator('#feedKbFilters').evaluate('form => form.requestSubmit()')
            expect(error).to_have_text("You do not have permission to view these records.")
            self.assertEqual(calls, ['GET', 'GET', 'GET'])

    def test_dashboard_updates_processing_records_and_preserves_expanded_details(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connections
        from django.utils import timezone
        from kb.models import TrackerRow
        from kb.models import KnowledgeFeed
        self.kb.category = "business"
        self.kb.save(update_fields=["category"])
        KnowledgeFeed.objects.create(kb=self.kb, name=self.kb.name, adapter_spec={"ingest_mode":"documents"})
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Reading"}])
        child = KnowledgeBase.objects.create(name="Sources", slug="dashboard-progress", parent=self.kb,
                                             created_by=self.kb.created_by)
        rows = []
        for name in ("A.txt", "B.txt"):
            doc = Document.objects.create(kb=child, original_name=name, status="completed")
            rows.append(TrackerRow.objects.create(tracker=tracker, document=doc, status="running"))

        from kb.db_retry import retry_on_db_lock

        @retry_on_db_lock(base_delay=0.05)
        def complete(row, reading):
            try:
                TrackerRow.objects.filter(pk=row.pk).update(status="done", values={"Reading": reading},
                                                            updated_at=timezone.now())
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as worker, self.browser_page("en") as page:
            processing = page.locator('[data-status-filter="processing"] b')
            expect(processing).to_have_text("2")
            first = page.get_by_role("button", name="A.txt", exact=True)
            first_row = first.locator("xpath=ancestor::tr")
            second = page.get_by_role("button", name="B.txt", exact=True)
            expect(first_row.locator(".badge-pending")).to_be_visible()
            page.evaluate("window.originalDashboard = document")
            worker.submit(complete, rows[0], "12").result(timeout=10)
            expect(first_row.locator(".badge-completed")).to_be_visible(timeout=12000)
            second.click()
            expect(second).to_have_attribute("aria-expanded", "true")
            worker.submit(complete, rows[1], "34").result(timeout=10)
            update = page.locator("#refreshTrackerRows")
            expect(update).to_be_visible(timeout=12000)
            expect(processing).to_have_text("0")
            expect(second).to_have_attribute("aria-expanded", "true")
            update.click()
            expect(page.locator("#feedKbRowsBody .badge-completed")).to_have_count(2)
            expect(update).to_be_hidden()
            self.assertTrue(page.evaluate("document === window.originalDashboard"))
            polls = []
            page.on("request", lambda req: polls.append(req.url) if "kind=progress" in req.url else None)
            page.clock.install()
            page.clock.run_for(60000)
            self.assertEqual(polls, [])

    def test_two_drops_in_tracker_without_fields_create_one_named_row(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[])
        with self.browser_page() as page:
            self.drop(page, 'application.txt', 'wrong.txt')
            self.drop(page, 'approval.txt')
            page.get_by_role('button', name='移除 wrong.txt').click()
            expect(page.locator('#uploadQueue li')).to_have_count(2)
            expect(page.locator('#uploadQueue .uq-state')).to_have_text(['待上传', '待上传'])
            expect(page.locator('#uploadQueue .uq-state svg')).to_have_count(0)
            group = page.get_by_role('radio', name='将所选文件合为一条记录')
            expect(group).to_be_visible()
            group.check()
            page.get_by_role('button', name='创建一条记录').click()
            expect(page.get_by_label('记录名称')).to_be_focused()
            page.get_by_label('记录名称').fill('Application 017')
            expect(page.locator('#recordPreview')).to_contain_text('2 个文件')
            expect(page.locator('#recordPreview')).to_contain_text('1 条记录')
            expect(page.locator('#recordPreview')).to_contain_text('Application 017')
            page.get_by_role('button', name='创建一条记录').click()
            page.wait_for_url(lambda url: '/tracker/?record=' in url and '#record-' in url)
            expect(page.locator('tr.trk-row')).to_have_count(1)
            expect(page.locator('tr.trk-detail')).to_be_visible()
            expect(page.locator('tr.trk-detail .trk-sources a')).to_have_count(2)
            for name in ('application.txt', 'approval.txt'):
                expect(page.get_by_role('link', name=name)).to_be_visible()
        row = tracker.rows.get()
        self.assertEqual(row.item.name, 'Application 017')
        self.assertEqual(row.item.documents.count(), 2)

    def test_project_tracker_shows_named_group_in_current_folder_without_reloading(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "项目名称"}])
        ArchivePolicy.objects.create(kb=self.kb, enabled=True, registry=True)
        folder = DocumentFolder.objects.create(kb=self.kb, name="Work packages")
        url = self.url + f"?folder={folder.pk}"
        with self.browser_page(url=url) as page:
            page.evaluate("window.originalDocuments = document")
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("response", lambda r: errors.append(r.url) if r.status >= 400 and "/kb/" in r.url else None)
            for count in (1, 2):
                page.locator("#uploadPanel").evaluate("panel => panel.open = true")
                page.locator("#fileInput").set_input_files([
                    {"name": name, "mimeType": "text/plain", "buffer": name.encode()}
                    for name in ("request.txt", "approval.txt")
                ])
                page.get_by_role("radio", name="将所选文件合为一条记录").check()
                expect(page.locator("#groupUploadHelp")).to_contain_text("追踪表按项目汇总")
                expect(page.get_by_label("记录名称")).to_have_value("")
                page.get_by_label("记录名称").fill("施工报审")
                page.get_by_role("button", name="创建一条记录").click()
                groups = page.locator("#docList > .record-entry:visible")
                expect(groups).to_have_count(count)
                expect(groups.first.locator(".record-open .doc-name-text")).to_have_text("施工报审")
                expect(groups.first.locator(".record-source-row:visible")).to_have_count(2)
                expect(page.locator("#uploadQueue li")).to_have_count(0)
                self.assertEqual(page.url, url)
                self.assertTrue(page.evaluate("document === window.originalDocuments"))
            self.assertEqual(errors, [])
        self.assertEqual(tracker.items.count(), 2)
        self.assertEqual(folder.placements.count(), 2)

    def test_group_post_error_preserves_files_and_name_for_retry(self):
        KbTracker.objects.create(kb=self.kb, enabled=True)
        with self.browser_page() as page:
            self.drop(page, "one.txt", "two.txt")
            page.get_by_role("radio", name="将所选文件合为一条记录").check()
            page.get_by_label("记录名称").fill("First package")
            page.route(self.url, lambda route: route.fulfill(status=404, content_type="text/html", body="<h1>404</h1>"))
            page.locator("#uploadBtn").click()
            expect(page.locator("#itemUploadError")).to_contain_text("HTTP 404")
            expect(page.get_by_label("记录名称")).to_have_value("First package")
            expect(page.locator("#uploadQueue li")).to_have_count(2)
            page.unroute(self.url)
            page.locator("#uploadBtn").click()
            expect(page.locator("tr.trk-detail .trk-sources a")).to_have_count(2)
        self.assertEqual(TrackerItem.objects.get().name, "First package")

    def test_92_files_recover_lost_batch_and_commit_responses_without_duplicate_records(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        ArchivePolicy.objects.create(kb=self.kb, enabled=True, registry=True)
        with self.browser_page() as page:
            page.evaluate("""() => {
                const send = window.fetch;
                window.sentBatches = [];
                window.commits = window.checks = 0;
                window.fetch = async (url, options) => {
                    const body = options?.body;
                    const step = body instanceof FormData && body.get('record_transfer');
                    const response = await send(url, options);
                    const json = {headers: {'content-type': 'application/json'}};
                    if (step === 'stage') {
                        sentBatches.push(body.getAll('part').length);
                        if (sentBatches.length === 2) return new Response('', json);
                    }
                    if (step === 'commit' && ++window.commits === 1) return new Response('{"ok":', json);
                    if (step === 'status') ++window.checks;
                    return response;
                };
            }""")
            # Identical long prefixes must not merge files or become one combined name.
            names = ["工程图" * 83 + f"{i:02}.txt" for i in range(92)]
            self.drop(page, *names)
            page.get_by_role("radio", name="将所选文件合为一条记录").check()
            page.get_by_label("记录名称").fill("92 份报审材料")
            page.locator("#uploadBtn").click()
            expect(page.locator("#docList .record-entry .record-source-row")).to_have_count(92, timeout=20000)
            expect(page.locator("#itemUploadError")).to_be_empty()
            batches = page.evaluate("window.sentBatches")
            self.assertGreater(len(batches), 1)
            self.assertEqual(sum(batches), 92)
            self.assertEqual(page.evaluate("[window.commits, window.checks]"), [1, 2])
        self.assertCountEqual(tracker.items.get().documents.values_list("original_name", flat=True), names)
        self.assertEqual(tracker.rows.count(), 1)

    def test_large_member_resume_after_proxy_limit_and_retry_preserves_bytes(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        with self.browser_page() as page:
            page.evaluate("""() => {
                const send = window.fetch;
                window.received = [];
                window.reject = true;
                window.fetch = async (url, options) => {
                    const body = options?.body;
                    if (body instanceof FormData && body.get('record_transfer') === 'stage') {
                        const size = body.getAll('part').reduce((n, f) => n + f.size, 0);
                        if (size > 1024 * 1024) return new Response(null, {status:413});
                        if (received.length && window.reject) return new Response(null, {status:404});
                        received.push(body.get('position'));
                        sessionStorage.setItem('positions', JSON.stringify(received));
                    }
                    return send(url, options);
                };
            }""")
            raw = b"first" + b"x" * (4 * 1024 * 1024) + b"last"
            page.locator("#fileInput").set_input_files([
                {"name": "plan.pdf", "mimeType": "application/pdf", "buffer": raw},
                {"name": "note.txt", "mimeType": "text/plain", "buffer": b"note"},
            ])
            page.get_by_role("radio", name="将所选文件合为一条记录").check()
            page.get_by_label("记录名称").fill("Engineering")
            page.locator("#uploadBtn").click()
            expect(page.locator("#itemUploadError")).to_contain_text("HTTP 404")
            with ThreadPoolExecutor(max_workers=1) as worker:
                self.assertFalse(worker.submit(tracker.items.exists).result())
            page.evaluate("window.reject = false")
            page.locator("#uploadBtn").click()
            expect(page.locator("tr.trk-detail .trk-sources a")).to_have_count(2, timeout=12000)
            self.assertEqual(page.evaluate("JSON.parse(sessionStorage.getItem('positions'))"),
                             ["0:0", "0:1048576", "0:2097152", "0:3145728", "0:4194304"])
        docs = tracker.items.get().documents
        self.assertEqual(Path(docs.get(original_name="plan.pdf").file.path).read_bytes(), raw)
        self.assertEqual(Path(docs.get(original_name="note.txt").file.path).read_bytes(), b"note")

    def test_editing_a_member_refreshes_the_group_caption_without_reloading(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        item = TrackerItem.objects.create(tracker=tracker, name="Inspection package")
        child = KnowledgeBase.objects.create(name="Sources", slug="group-sources", parent=self.kb)
        first = Document.objects.create(kb=child, tracker_item=item, original_name="Brakes.txt", status="completed",
                                        description="Original brake inspection.")
        Document.objects.create(kb=child, tracker_item=item, original_name="Approval.txt", status="completed")
        with self.browser_page("en") as page:
            card = page.locator("#docList > .record-entry")
            expect(card.locator(".record-descriptions")).to_contain_text("Original brake inspection.")
            card.locator(".record-controls > summary").click()
            source = card.locator(f'.record-source-row[data-doc-id="{first.pk}"]')
            source.locator(".doc-more summary").click()
            source.locator(".desc-edit-btn").click()
            editor = page.locator("#documentDescriptionDialog")
            editor.locator("textarea").fill("Annual parking brake inspection.")
            editor.get_by_role("button", name="Save", exact=True).click()
            expect(card.locator(".record-descriptions")).to_contain_text("Annual parking brake inspection.")
            expect(card.locator(".record-controls")).to_have_attribute("open", "")

    def test_grouping_follows_the_saved_tracker_toggle_without_losing_staged_files(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=False, fields=[{'label': 'Reference'}])
        with self.browser_page(language='en') as page:
            self.drop(page, 'one.txt', 'two.txt')
            modes = page.locator('input[name="record_mode"]')
            expect(modes).to_have_count(0)
            expect(page.locator('#uploadBtn')).to_be_visible()
            self.assertNotIn('.zip', page.locator('#fileInput').get_attribute('accept'))

            def toggle(save=True):
                page.locator('#descEditBtn').click()
                page.locator('#descForm .trk-switch .sl').click()
                page.locator('#descSaveBtn' if save else '#descCancelBtn').click()
                expect(page.locator('#kbEditDialog')).to_be_hidden()

            toggle(save=False)
            expect(modes).to_have_count(0)
            page.route("**/*upload_options=1*", lambda route: route.abort())
            toggle()
            expect(page.get_by_role('radio', name='Upload separately')).to_be_checked()
            self.assertIn('.zip', page.locator('#fileInput').get_attribute('accept'))
            page.get_by_role('radio', name='Group selected files into one record').check()
            page.get_by_label('Record name').fill('Case 8')
            expect(page.locator('[data-extraction-list] li')).to_have_text(['Reference'])
            toggle()
            expect(page.locator('[data-extraction-bar]')).to_have_count(0)
            expect(modes).to_have_count(0)
            expect(page.get_by_label('Record name')).to_have_count(0)
            expect(page.locator('#uploadQueue li')).to_have_count(2)
            self.assertNotIn('.zip', page.locator('#fileInput').get_attribute('accept'))
            page.locator('#uploadBtn').click()
            expect(page.locator('#uploadBtn')).to_be_hidden()
        tracker.refresh_from_db()
        self.assertFalse(tracker.enabled)
        self.assertFalse(tracker.rows.exists())
        self.assertEqual(Document.objects.filter(kb__parent=self.kb, tracker_item__isnull=True).count(), 2)

    def test_local_monitor_keeps_permission_and_sends_only_changed_files(self):
        # Chromium's origin-private filesystem supplies real, serializable
        # FileSystemDirectoryHandles without automating the OS permission dialog.
        from kb import sharepoint_sync
        uploaded = self.enterContext(patch("kb.sharepoint_sync._stage", wraps=sharepoint_sync._stage))
        with self.browser_page(url=self.live_server_url + reverse("kb:manage_list")) as page:
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.evaluate("""async () => {
              const root = await navigator.storage.getDirectory();
              const docs = await root.getDirectoryHandle('Drawings', {create:true});
              window.showDirectoryPicker = async opts => {
                if (opts.mode !== 'read') throw Error('expected read-only access');
                return docs;
              };
              for (const folder of ['A', 'B']) {
                const dir = await docs.getDirectoryHandle(folder, {create:true});
                const file = await dir.getFileHandle('a.txt', {create:true});
                const stream = await file.createWritable();
                await stream.write('folder ' + folder);
                await stream.close();
              }
            }""")
            page.locator("#openKbCreate").click()
            page.locator("[name=purpose][value=local]").check()
            page.locator("#kbCreateNext").click()
            expect(page.locator("#kbAccessLevel")).to_have_value("individual")
            page.locator("#kbCreateName").fill("Local drawings")
            page.locator("#kbCreateSubmit").click()
            expect(page.locator("#kbCreateErr")).to_contain_text("请选择本机文件夹")
            page.locator("[data-local-pick]").click()
            expect(page.locator("[data-local-name]")).to_have_text("Drawings")
            page.locator("#kbCreateBack").click()
            page.locator("[name=purpose][value=sharepoint]").check()
            page.locator("#kbCreateNext").click()
            expect(page.locator("[name=sp_list_url]")).to_be_visible()
            page.locator("#kbCreateBack").click()
            page.locator("[name=purpose][value=local]").check()
            page.locator("#kbCreateNext").click()
            expect(page.locator("[data-local-name]")).to_have_text("Drawings")
            page.locator("#kbCreateSubmit").click()
            run = page.locator(".sp-run").first
            expect(run).to_contain_text("同步完成", timeout=10000)
            expect(run.locator(".sp-counts b").first).to_have_text("2")
            self.assertEqual(uploaded.call_count, 2)
            page.reload()
            expect(page.locator("[data-local-state]")).to_have_text("已连接此浏览器")
            page.locator("button[value=sync]").click()
            expect(run.locator(".sp-counts b").nth(2)).to_have_text("2")
            self.assertEqual(uploaded.call_count, 2)
            page.locator("button[value=pause]").click()
            expect(page.locator("button[value=resume]")).to_be_visible()
            page.evaluate("""async () => {
              const root = await navigator.storage.getDirectory();
              const docs = await root.getDirectoryHandle('Drawings');
              const file = await docs.getFileHandle('new.txt', {create:true});
              const stream = await file.createWritable();
              await stream.write('new text');
              await stream.close();
            }""")
            page.locator("button[value=resume]").click()
            expect(run.locator(".sp-counts b").first).to_have_text("1")
            self.assertEqual(uploaded.call_count, 3)
            # No settings tab is necessary. Simulate a scheduled scan becoming
            # due while the site is closed, then open the library list.
            from django.db import connections
            from django.utils import timezone
            from kb.models import SharePointSource

            def make_due():
                try:
                    SharePointSource.objects.filter(provider="local").update(next_run_at=timezone.now())
                finally:
                    connections.close_all()

            settings_url = page.url
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(make_due).result()
            with page.expect_response(lambda res: "/local-folders/sync/" in res.url and
                                      "counts" in res.json()) as scan:
                page.goto(self.live_server_url + reverse("kb:manage_list"))
            self.assertEqual(scan.value.json()["counts"]["unchanged"], 3)
            self.assertEqual(uploaded.call_count, 3)
            # A lost grant must require a click, even when the owner requested
            # an immediate sync. A normal reload may never prompt on its own.
            page.add_init_script("""{
              window.grantRequests = 0;
              FileSystemDirectoryHandle.prototype.queryPermission = async () => window.grantRequests ? 'granted' : 'prompt';
              FileSystemDirectoryHandle.prototype.requestPermission = async () => {
                window.grantRequests++;
                return 'granted';
              };
            }""")
            page.goto(settings_url)
            expect(page.locator("[data-local-state]")).to_contain_text("读取权限已失效")
            self.assertEqual(page.evaluate("window.grantRequests"), 0)
            page.locator("[data-local-pick]").click()
            expect(page.locator("[data-local-state]")).to_have_text("已连接此浏览器")
            self.assertEqual(page.evaluate("window.grantRequests"), 1)
            self.assertEqual(errors, [])

    def test_unsupported_local_picker_does_not_block_manual_creation(self):
        url = self.live_server_url + reverse("kb:manage_list")
        with self.browser_page(url=url) as page:
            page.add_init_script("window.showDirectoryPicker = undefined")
            page.goto(url + "?template=local")
            expect(page.locator("[data-local-state]")).to_contain_text("HTTPS")
            expect(page.locator("[data-local-pick]")).to_be_disabled()
            page.locator("#kbCreateName").fill("Manual")
            page.locator("#kbCreateBack").click()
            page.locator("[name=purpose][value=documents]").check()
            page.locator("#kbCreateNext").click()
            page.locator("#kbCreateSubmit").click()
            expect(page.locator("#kbCreateDialog")).to_be_hidden()
        self.assertTrue(KnowledgeBase.objects.filter(name="Manual", purpose="documents").exists())

    def test_folder_paths_distinguish_equal_size_files_and_show_skipped_paths(self):
        with TemporaryDirectory() as temp, self.browser_page() as page:
            page.set_viewport_size({"width":390, "height":844})
            folder = Path(temp) / "Reports"
            for sub, content in (("A", "one"), ("B", "two")):
                (folder / sub).mkdir(parents=True)
                (folder / sub / "report.txt").write_text(content)
            (folder / "ignored.bin").write_bytes(b"bin")
            page.locator("#dirInput").set_input_files(str(folder))
            names = page.locator(".uq-file-name")
            expect(names).to_have_count(2)
            self.assertEqual(set(names.all_text_contents()), {"Reports/A/report.txt", "Reports/B/report.txt"})
            page.locator("#uploadSkipped summary").click()
            expect(page.locator("#uploadSkipped ul")).to_contain_text("Reports/ignored.bin · 不支持此文件类型")
            page.locator("#dirInput").set_input_files(str(folder))
            expect(names).to_have_count(2)
            expect(page.locator("#uploadSkipped ul")).to_contain_text("Reports/B/report.txt · 已在队列中")
            page.locator("#uploadBtn").click()
            expect(names).to_have_count(0)
            page.locator(".upload-area").evaluate("""area => {
              const file = data => ({name:'report.txt',isFile:true,file:ok=>ok(new File([data], 'report.txt'))});
              const dir = (name, children) => ({name,isFile:false,createReader() {
                let read = false;
                return {readEntries(ok) {
                  const batch = read ? [] : children;
                  read = true;
                  queueMicrotask(() => ok(batch));
                }};
              }});
              const root = dir('Drop', [dir('A', [file('one')]), dir('B', [file('two')])]);
              const event = new Event('drop', {bubbles:true,cancelable:true});
              Object.defineProperty(event,'dataTransfer',{value:{items:[{webkitGetAsEntry:()=>root}]}});
              area.dispatchEvent(event);
            }""")
            expect(names).to_have_count(2)
            self.assertEqual(set(names.all_text_contents()), {"Drop/A/report.txt", "Drop/B/report.txt"})
        contents = []
        for doc in Document.objects.filter(kb__parent=self.kb):
            with doc.file.open("rb") as uploaded:
                contents.append(uploaded.read())
        self.assertCountEqual(contents, [b"one", b"two"])

    def test_separate_upload_does_not_enable_the_tracker(self):
        with self.browser_page() as page:
            self.drop(page, 'part-a.txt', 'part-b.txt')
            expect(page.locator('input[name="record_mode"]')).to_have_count(0)
            page.locator('#uploadBtn').click()
            expect(page.locator('#uploadBtn')).to_be_hidden()
        self.assertFalse(KbTracker.objects.filter(kb=self.kb).exists())
        names = Document.objects.filter(kb__parent=self.kb, tracker_item__isnull=True).values_list('original_name', flat=True)
        self.assertCountEqual(names, ['part-a.txt', 'part-b.txt'])

    def test_stale_group_submission_is_refused_and_removes_the_option(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        with self.browser_page() as page:
            self.drop(page, 'request.txt', 'decision.txt')
            page.get_by_role('radio', name='将所选文件合为一条记录').check()
            page.get_by_label('记录名称').fill('Case 9')
            self.save_tracker_action(page, 'disable')
            page.locator('#uploadBtn').click()
            expect(page.locator('#itemUploadError')).to_contain_text('请先启用文档追踪表')
            expect(page.locator('input[name="record_mode"]')).to_have_count(0)
            expect(page.locator('#uploadQueue li')).to_have_count(2)
        self.assertFalse(tracker.rows.exists())
        self.assertFalse(Document.objects.filter(kb__parent=self.kb).exists())

    def test_upload_shows_current_extraction_fields_and_preserves_staged_record(self):
        KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {'label':'Reference'}, {'label':'Imported header','spreadsheet':True}])
        with self.browser_page(language='en') as page:
            page.set_viewport_size({'width':390, 'height':844})
            fields = page.locator('#recordUploadSlot [data-extraction-list] li')
            expect(fields).to_have_text(['Reference'])
            self.drop(page, 'first.txt')
            page.get_by_role('radio', name='Group selected files into one record').check()
            page.get_by_label('Record name').fill('Case 8')
            self.save_tracker_action(page, 'config_save', fields_text='Asset ID\nDate')
            self.drop(page, 'second.txt')
            expect(fields).to_have_text(['Asset ID','Date'])
            expect(page.get_by_label('Record name')).to_have_value('Case 8')
            expect(page.locator('#uploadQueue li')).to_have_count(2)
            self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'),390)

    def test_upload_follows_only_automatic_document_designs_without_raw_fields(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[])
        sheet = tracker.sheets.create(definition={'source':'documents', 'fields':[{'label':'景点'}, {'label':'日期'}]})
        tracker.sheets.create(auto_include=False, definition={'source':'documents', 'fields':[{'label':'手动'}]})
        tracker.sheets.create(definition={'source':'records', 'fields':[{'label':'投影'}]})
        with self.browser_page() as page:
            fields = page.locator('#recordUploadSlot [data-extraction-list] li')
            expect(fields).to_have_text(['景点', '日期'])
            self.drop(page, 'first.txt')
            expect(page.locator('[data-preview-records]')).to_have_text('设计表按文件内容生成记录')
            expect(page.locator('#separateUploadHelp')).to_be_hidden()
            result = page.request.post(
                self.live_server_url + reverse('kb:tracker_sheets', args=[self.kb.slug]),
                data={'action':'remove', 'sheet':sheet.pk, 'revision':sheet.revision},
                headers={'X-CSRFToken':page.locator('#uploadForm [name=csrfmiddlewaretoken]').input_value()})
            self.assertTrue(result.json()['ok'])
            self.drop(page, 'second.txt')
            expect(page.locator('[data-extraction-bar]')).to_be_hidden()
            expect(page.locator('#separateUploadHelp')).to_be_visible()
            expect(page.locator('#uploadQueue li')).to_have_count(2)

    def test_file_drop_rechecks_tracker_changes_made_outside_the_upload_form(self):
        KbTracker.objects.create(kb=self.kb, enabled=False)
        with self.browser_page(language='en') as page:
            self.save_tracker_action(page, 'enable')
            self.drop(page, 'first.txt', 'second.txt')
            expect(page.get_by_role('radio', name='Group selected files into one record')).to_be_visible()
            self.save_tracker_action(page, 'disable')
            self.drop(page, 'last.txt')
            expect(page.locator('input[name="record_mode"]')).to_have_count(0)
            expect(page.locator('#uploadQueue li')).to_have_count(3)

    def test_creation_templates_and_visual_mode_copy(self):
        list_url = self.live_server_url + reverse("kb:manage_list")
        with self.browser_page(url=list_url) as page:
            page.locator("#openKbCreate").click()
            for purpose in ("documents", "records", "gallery", "spreadsheets"):
                page.locator(f'[name=purpose][value="{purpose}"]').check()
                page.locator("#kbCreateNext").click()
                expect(page.locator("[name=pdf_layout], [name=sheet_mode]")).to_have_count(0)
                if purpose == "records":
                    expect(page.locator("#kbRecordFields")).to_be_visible()
                else:
                    expect(page.locator("#kbRecordFields")).to_be_hidden()
                if purpose != "spreadsheets":
                    page.locator("#kbCreateBack").click()
            page.locator("#kbCreateName").fill("Workbook")
            page.locator("#kbCreateSubmit").click()
            expect(page.locator("#kbCreateDialog")).to_be_hidden()
        self.assertTrue(KnowledgeBase.objects.get(name="Workbook").table_query)

        from django.core.files.uploadedfile import SimpleUploadedFile
        response = self.client.post(reverse("kb:manage_detail", args=[self.kb.slug]),
                                    {"file": SimpleUploadedFile("plan.pdf", b"PDF")},
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        Document.objects.filter(pk=response.json()["doc_id"]).update(status=Document.Status.COMPLETED)
        with self.browser_page(language="en") as page:
            checkbox = page.locator("label.page-embed-opt")
            expect(checkbox).to_contain_text("Drawings or image-based PDFs")
            expect(checkbox).to_have_attribute("title", re.compile("Text documents use OCR"))
            page.locator(".doc-more summary").click()
            button = page.locator(".page-embed-btn")
            expect(button).to_have_attribute("title", re.compile("image-based PDFs"))
            button.click()
            expect(page.locator("dialog[open] .dialog-msg")).to_contain_text("Text PDFs use OCR by default")

    def test_personal_entra_setup_is_reused_in_two_folder_wizards(self):
        from kb.models import PersonalEntraConnection, SharePointSource
        from kb.tests.test_sharepoint_sync import LIST, READ, reply

        url = self.live_server_url + reverse("kb:manage_list")
        with self.browser_page(url=url) as page:
            page.set_viewport_size({"width": 390, "height": 844})
            for index, (provider, flow) in enumerate([("sharepoint", LIST), ("onedrive", READ)]):
                page.goto(url)
                page.locator("#openKbCreate").click()
                page.locator('[name=purpose][value=sharepoint]').check()
                page.locator("#kbCreateNext").click()
                form = page.locator("#kbCreateForm")
                name = f"Connected folder {index}"
                form.locator("#kbCreateName").fill(name)
                form.locator('[name=sp_provider]').select_option(provider)
                form.locator('[name=sp_list_url]').fill(flow)
                credentials = form.locator('[name=sp_tenant_id], [name=sp_client_id], [name=sp_secret], [name=sp_entra_scope]')
                expect(credentials).to_have_count(0)
                if index == 0:
                    with page.context.expect_page() as opened:
                        form.get_by_role("link", name="在个人信息中设置 Entra 连接").click()
                    profile = opened.value
                    profile.set_viewport_size({"width": 390, "height": 844})
                    expect(profile.get_by_role("heading", name="Microsoft Entra 连接")).to_be_visible()
                    profile.get_by_label("租户 ID").fill("00000000-0000-4000-8000-000000000001")
                    profile.get_by_label("应用 ID").fill("00000000-0000-4000-8000-000000000002")
                    profile.get_by_label("客户端密钥值").fill("sample-browser-secret")
                    profile.get_by_role("button", name="保存 Entra 连接").click()
                    expect(profile.get_by_label("客户端密钥值")).to_have_attribute("placeholder", "已保存，留空保留")
                    expect(profile.get_by_label("客户端密钥值")).to_have_value("")
                    self.assertNotIn("sample-browser-secret", profile.content())
                    self.assertLessEqual(profile.evaluate("document.documentElement.scrollWidth"), 390)
                    profile.close()
                    page.bring_to_front()
                    # A headless browser has no OS focus transition when a tab closes.
                    page.evaluate("window.dispatchEvent(new Event('focus'))")
                expect(form.locator('[data-sp-saved]')).to_be_visible()
                expect(form.locator('[data-sp-profile]')).to_be_hidden()
                expect(credentials).to_have_count(0)
                expect(form.locator("#kbCreateName")).to_have_value(name)
                expect(form.locator('[name=sp_list_url]')).to_have_value(flow)
                with patch("kb.sharepoint_client.read_url", side_effect=[reply({"access_token": "app-token"}), reply([])]):
                    form.locator("[data-sp-test]").click()
                    expect(form.locator("[data-sp-result]")).to_contain_text("目录可读")
                form.locator('[name=sp_start]').uncheck()
                form.locator("#kbCreateSubmit").click()
                expect(page.get_by_role("heading", name="文件夹同步", exact=True)).to_be_visible()
                expect(page.locator("[data-sp-saved]")).to_be_visible()
        self.assertEqual(PersonalEntraConnection.objects.count(), 1)
        self.assertEqual(SharePointSource.objects.filter(entra_owner=self.kb.created_by).count(), 2)

    def test_sharepoint_wizard_uses_entra_and_verifies_onedrive_file_on_mobile(self):
        from kb.models import SharePointSource
        from kb.tests.test_sharepoint_sync import LIST, ROW, reply

        url = self.live_server_url + reverse("kb:manage_list")
        tenant = "00000000-0000-4000-8000-000000000001"
        app_id = "00000000-0000-4000-8000-000000000002"
        self.client.post(reverse("accounts:entra_connection"), {"action": "save", "sp_tenant_id": tenant,
                         "sp_client_id": app_id, "sp_secret": "browser-fixture"})
        with self.browser_page(language="en", url=url) as page:
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("#openKbCreate").click()
            page.locator('[name=purpose][value=sharepoint]').check()
            page.locator("#kbCreateNext").click()
            form = page.locator("#kbCreateForm")
            identity = form.locator('[name=sp_auth]')
            expect(identity).to_have_value("application")
            expect(identity.locator("option")).to_have_count(2)
            expect(form.locator('[data-sp-saved]')).to_contain_text("Using your personal Entra connection.")
            expect(form.locator('[name=sp_token]')).to_be_disabled()
            switch_identity = form.locator('[data-sp-identity] summary')
            switch_identity.click()
            identity.select_option("bearer")
            expect(form.locator('[name=sp_token]')).to_be_visible()
            expect(form.locator('[data-sp-saved]')).to_be_hidden()
            identity.select_option("application")
            switch_identity.click()
            form.locator('[name=sp_provider]').select_option("onedrive")
            expect(identity).to_have_value("application")
            expect(form.get_by_role("link", name=re.compile("solution|ZIP", re.I))).to_have_count(0)
            form.locator('#kbCreateName').fill("Folder browser test")
            form.locator('[name=sp_list_url]').fill(LIST)
            responses = [reply({"access_token": "test-token"}), reply([ROW]), reply(b"hello")]
            with patch("kb.sharepoint_client.read_url", side_effect=responses):
                form.locator('[data-sp-test]').click()
                expect(form.locator('[data-sp-result]')).to_contain_text("File content verified.")
            form.locator('[name=sp_layout]').select_option("separate")
            expect(form.locator('[name=sp_content_url]')).to_be_visible()
            form.locator('[name=sp_start]').uncheck()
            form.locator('#kbCreateSubmit').click()
            expect(page.get_by_role("heading", name="Folder sync", exact=True)).to_be_visible()
            expect(page.locator('[data-sp-busy]')).to_contain_text("Scheduled sync paused")
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            expect(page.locator('[name=sp_provider]')).to_have_value("onedrive")
            expect(page.locator('[name=sp_auth]')).to_have_value("application")
            expect(page.locator('[data-sp-saved]')).to_be_visible()
            expect(page.locator('[name=sp_tenant_id], [name=sp_client_id], [name=sp_secret]')).to_have_count(0)
            expect(page.get_by_role("link", name=re.compile("solution|ZIP", re.I))).to_have_count(0)
            page.locator('[name=sp_start]').check()
            page.locator('[data-sp-settings] [type=submit]').click()
            expect(page.locator('[data-sp-save-error]')).to_be_visible()
        saved = SharePointSource.objects.get(kb__name="Folder browser test")
        self.assertEqual((saved.auth_mode, saved.provider, saved.enabled), ("application", "onedrive", False))
