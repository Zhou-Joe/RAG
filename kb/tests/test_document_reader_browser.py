"""Exercise the document reader against real DOM ranges, layout, and PDF page anchors."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.base import ContentFile
from django.test import Client, override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import Document, KbTracker, KnowledgeBase, TrackerItem
from kb.provenance import persist_content_list
from kb.tests.pdf_samples import build_pdf


class DocumentReaderBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=directory, DATA_DIR=directory))
        owner = get_user_model().objects.create_user('reader-owner')
        kb = KnowledgeBase.objects.create(name='工具手册', slug='reader-manual', visibility='individual', created_by=owner)
        filler = '<p>日常维护与保管。</p>' * 35
        html = '<p>先检查扳<strong>手</strong>规格。</p>' + filler + '<p>扳手复核 P[2]。</p>' + filler
        doc = Document.objects.create(kb=kb, original_name='工具手册.pdf', file_type='pdf',
                                      status='completed', html_content=html)
        doc.file.save('tools.pdf', ContentFile(build_pdf([{}, {}])))
        persist_content_list(doc.pk, [
            {'type': 'text', 'page_idx': 0, 'bbox': [50, 50, 250, 75], 'text': '先检查扳手规格。'},
            {'type': 'text', 'page_idx': 1, 'bbox': [200, 100, 600, 150], 'text': '扳手复核 P[2]。'},
        ])
        self.pdf = reverse('kb:document_html', args=[doc.pk]) + '?h=扳手复核'
        plain = Document.objects.create(kb=kb, original_name='附件.txt', file_type='txt', status='completed',
                                        html_content='<details><summary>步骤</summary><p>螺栓 torque</p></details>')
        self.plain = reverse('kb:document_html', args=[plain.pk])
        self.client.force_login(owner)
        self.cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value

    @contextmanager
    def reader(self, width):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={'width': width, 'height': 860}, reduced_motion='reduce')
                context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'value': self.cookie, 'url': self.live_server_url}])
                page = context.new_page()
                page.set_default_timeout(5000)
                page.goto(self.live_server_url + self.pdf)
                yield page
            finally:
                browser.close()

    def test_outline_and_field_link_open_the_correct_ocr_block_on_the_original(self):
        from kb.document_outline import document_index, passage_source, source_query
        doc = Document.objects.get(file_type="pdf")
        doc.md_content = "# Start\n## Exceptions\nSource code A-91."
        doc.html_content = "<h1>Start</h1><h2>Exceptions</h2><p>Source code A-91.</p>"
        doc.save(update_fields=["md_content", "html_content"])
        persist_content_list(doc.pk, [
            {"type":"text", "page_idx":0, "text":"Start", "text_level":1, "bbox":[20,30,300,80]},
            {"type":"text", "page_idx":1, "text":"Exceptions", "text_level":2, "bbox":[30,40,400,100]},
            {"type":"text", "page_idx":1, "text":"Source code A-91.", "bbox":[100,200,800,320]},
        ])
        url = reverse("kb:document_html", args=[doc.pk])
        self.pdf = url
        with self.reader(1200) as page:
            page.locator("[data-doc-outline]").select_option("s2")
            expect(page.locator("[data-page-current]")).to_have_text("2")
            expect(page.locator("[data-page-box]")).to_be_visible()
            self.assertEqual(page.locator("[data-page-box]").evaluate("el => el.style.left"), "3%")
            index = document_index(doc)
            ref = passage_source(index, 1, "Source code A-91.") | {"quote":"Source code A-91."}
            page.goto(self.live_server_url + url + "?" + source_query(ref))
            expect(page.locator("mark.cite-hit")).to_have_text("Source code A-91.")
            expect(page.locator("[data-page-current]")).to_have_text("2")
            expect(page.locator("[data-page-box]")).to_be_visible()
            self.assertEqual(page.locator("[data-page-box]").evaluate("el => el.style.left"), "10%")

    def test_team_member_opens_verified_question_on_the_original_pdf_page(self):
        from accounts.models import assign_departments
        kb = KnowledgeBase.objects.get(slug="reader-manual")
        kb.visibility, kb.department = "shared", "Quality"
        kb.save()
        owner = kb.created_by
        owner.is_staff = True
        owner.save(update_fields=["is_staff"])
        source = Document.objects.get(kb=kb, file_type="pdf")
        source.md_content = "扳手复核 P[2]。"
        source.save(update_fields=["md_content"])
        member = get_user_model().objects.create_user("pilot-reader")
        assign_departments(member, ["Quality"], primary="Quality")
        member_client = Client()
        member_client.force_login(member)
        with self.reader(1280) as page:
            page.goto(self.live_server_url + reverse("kb:team_settings", args=[kb.slug]))
            page.locator('[name="member"]').select_option(str(member.pk))
            page.get_by_role("button", name="添加贡献者").click()
            expect(page.get_by_role("button", name="移除贡献者")).to_be_visible()
            page.locator('[name="featured"]').check()
            page.locator('[name="question_1"]').fill("Where is the tool check?")
            page.locator('[name="document_1"]').select_option(str(source.pk))
            page.locator('[name="excerpt_1"]').fill("扳手复核")
            page.get_by_role("button", name="保存首页设置").click()
            expect(page.locator('[name="featured"]')).to_be_checked()
            page.context.add_cookies([{"name":settings.SESSION_COOKIE_NAME,
                "value":member_client.cookies[settings.SESSION_COOKIE_NAME].value, "url":self.live_server_url}])
            page.goto(self.live_server_url + "/")
            page.get_by_role("link", name="Where is the tool check?").click()
            expect(page.locator("mark.cite-hit")).to_have_text("扳手复核")
            expect(page.locator("[data-page-current]")).to_have_text("2")
            expect(page.locator("[data-page-box]")).to_be_visible()

    def test_record_is_one_entry_and_sources_switch_in_the_same_reader_tab(self):
        kb = KnowledgeBase.objects.get(slug="reader-manual")
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "编号"}])
        item = TrackerItem.objects.create(tracker=tracker, name="Inspection 024")
        kb.documents.update(tracker_item=item)
        kb.documents.filter(original_name="附件.txt").update(description="说明螺栓扭矩复核步骤。")
        pending = Document.objects.create(kb=kb, tracker_item=item, original_name="签字.txt", file_type="txt")
        pending_url = reverse("kb:document_html", args=[pending.pk])
        with self.reader(1100) as page:
            expect(page.locator("mark.cite-hit").first).to_contain_text("扳手复核")
            expect(page.locator('.record-files [aria-current="page"]')).to_contain_text("工具手册.pdf")
            page.evaluate("localStorage.setItem('fos-language', 'en')")
            page.locator(".page-back").click()
            page.locator("#kbDocumentDetails > summary").click()
            entries = page.locator("#docList > .doc-item")
            expect(entries).to_have_count(1)
            entry = entries.first
            entry.locator(".record-controls > summary").click()
            with page.expect_response(lambda response: "/status/?listing=1" in response.url):
                expect(entry.locator(".record-source-row")).to_have_count(3)
            expect(entry.locator(".record-controls")).to_have_attribute("open", "")
            expect(page.locator("#kbDocCount")).to_have_text("1")
            entry.get_by_role("link", name="Inspection 024").click()
            files = page.get_by_role("navigation", name="Files in this record")
            expect(files.get_by_role("link")).to_have_count(3)
            expect(files.locator('[aria-current="page"]')).to_contain_text("工具手册.pdf")
            expect(page.locator("[data-doc-pages]")).to_be_visible()
            attachment = files.get_by_role("link", name="附件.txt", exact=True)
            expect(attachment.locator(".record-file-caption")).to_have_text("说明螺栓扭矩复核步骤。")
            attachment.click()
            expect(page).to_have_url(self.live_server_url + self.plain)
            expect(files.locator('[aria-current="page"]')).to_contain_text("附件.txt")
            expect(page.locator("#docViewer")).to_contain_text("螺栓 torque")
            expect(page.locator("[data-doc-pages]")).to_have_count(0)
            files.get_by_role("link", name="签字.txt", exact=False).click()
            expect(page).to_have_url(self.live_server_url + pending_url)
            expect(files.locator('[aria-current="page"]')).to_contain_text("签字.txt")
            expect(page.locator("#docViewer")).to_have_count(0)
            page.go_back()
            expect(files.locator('[aria-current="page"]')).to_contain_text("附件.txt")
            self.assertEqual(len(page.context.pages), 1)

    def test_drag_keyboard_zoom_and_persisted_width(self):
        with self.reader(1440) as page:
            divider = page.get_by_role('separator')
            text = page.locator('#docViewer')
            width = text.bounding_box()['width']
            handle = divider.bounding_box()
            x = handle['x'] + handle['width'] / 2
            y = max(handle['y'], 0) + 30
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x - 130, y, steps=8)
            page.mouse.up()
            self.assertAlmostEqual(text.bounding_box()['width'], width - 130, delta=3)
            divider.focus()
            divider.press('End')
            expect(divider).to_have_attribute('aria-valuenow', '75')
            divider.press('ArrowLeft')
            expect(divider).to_have_attribute('aria-valuenow', '73')
            page.locator('[data-zoom="text"] [data-step="1"]').click()
            page.locator('[data-zoom="page"] [data-step="1"]').click()
            page.reload()
            expect(divider).to_have_attribute('aria-valuenow', '73')
            expect(text).to_have_css('font-size', '17.5px')
            expect(page.locator('[data-zoom="page"] output')).to_have_text('125%')
            self.assertTrue(page.locator('[data-page-scroll]').evaluate('el => el.scrollWidth > el.clientWidth'))
            page.locator('[data-doc-pages-hide]').click()
            expect(divider).to_be_hidden()
            page.locator('[data-doc-pages-toggle]').click()
            divider.dblclick(position={'x': 8, 'y': 10})
            expect(divider).to_have_attribute('aria-valuenow', '60')

    def test_search_navigation_citations_and_mobile_visibility(self):
        with self.reader(390) as page:
            find = page.locator('[data-doc-find]')
            count = page.locator('[data-find-count]')
            expect(page.get_by_role('separator')).to_be_hidden()
            find.fill('扳手')
            expect(count).to_have_text('1 / 2')
            self.assertEqual(page.locator('.doc-find-active').all_text_contents(), ['扳', '手'])
            find.press('Enter')
            expect(count).to_have_text('2 / 2')
            expect(page.locator('[data-page-current]')).to_have_text('2')
            expect(page.locator('[data-page-box]')).to_be_visible()
            self.assertGreater(page.locator('.doc-find-active').bounding_box()['y'],
                               page.locator('.doc-pages').evaluate('el => el.getBoundingClientRect().bottom'))
            page.locator('[data-find-prev]').click()
            expect(count).to_have_text('1 / 2')
            expect(page.locator('[data-page-current]')).to_have_text('1')
            page.locator('[data-page-follow]').click()
            find.press('Shift+Enter')
            expect(count).to_have_text('2 / 2')
            expect(page.locator('[data-page-current]')).to_have_text('1')
            find.fill('p[2]')
            expect(count).to_have_text('1 / 1')
            find.fill('找不到')
            expect(count).to_have_text('无匹配')
            find.press('Escape')
            expect(page.locator('.doc-find-hit')).to_have_count(0)
            expect(page.locator('.cite-hit')).to_have_text('扳手复核')
            page.goto(self.live_server_url + self.plain)
            expect(page.locator('.doc-pages')).to_have_count(0)
            find.fill('TORQUE')
            expect(count).to_have_text('1 / 1')
            expect(page.locator('details')).to_have_attribute('open', '')
