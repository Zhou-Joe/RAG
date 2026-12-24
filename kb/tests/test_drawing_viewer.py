"""Browser coverage of the drawing layers, original image, and linked field rows."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.drawing_reader import document_text, normalise
from kb.models import Document, DrawingSheet, KnowledgeBase
from kb.tests.pdf_samples import build_pdf


class DrawingViewerTests(StaticLiveServerTestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=folder, DATA_DIR=folder))
        user = get_user_model().objects.create_user("viewer")
        kb = KnowledgeBase.objects.create(slug="viewer", name="Viewer", created_by=user,
                                          purpose="drawings", visibility="individual")
        pdf = build_pdf([{"size": (900, 550), "text": [(75, 150, "SHAFT", 18)]}])
        doc = Document.objects.create(kb=kb, original_name="sample.pdf", status="completed",
                                      file=SimpleUploadedFile("sample.pdf", pdf))
        data = normalise({
            "kind": "assembly",
            "title": {"drawing": "S-1", "title": "Shaft", "revision": "A", "sheet": "1/1"},
            "views": [{"view": "Front", "balloons": "1", "box": [50, 100, 530, 500]}],
            "bom": [{"item": "1", "description": "Bolt", "box": [600, 100, 950, 230]},
                    {"item": "2", "description": "Nut", "box": [600, 100, 950, 230]}],
            "notes": [{"number": "3", "text": "Break sharp edges"}],
            "dimensions": [{"callout": "Ø25", "tolerance": "±0.1", "box": [310, 260, 410, 360]}],
        })
        data["positions"] = {"title.drawing": [800, 840, 950, 935], "notes.0": [-1, 2, 3, 4]}
        self.sheet = DrawingSheet.objects.create(document=doc, page=1, data=data)
        doc.md_content, _ = document_text([self.sheet])
        doc.save(update_fields=['md_content'])
        from kb.pipeline import _document_text_chunks
        chunks, _ = _document_text_chunks(doc, doc.md_content, doc.original_name)
        self.rows = [dict(text=c.page_content, section=c.metadata['section'], chunk_id=str(i)) for i, c in enumerate(chunks)]
        self.url = self.live_server_url + reverse("kb:drawing_detail", args=[kb.slug, self.sheet.pk])
        self.client.force_login(user)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        browser = self.enterContext(sync_playwright()).chromium.launch(**launch_options())
        self.addCleanup(browser.close)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
        self.page = context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def assert_aligned(self):
        self.page.wait_for_function("document.querySelector('[data-sheet]').getBoundingClientRect().width > 0")
        sheet = self.page.locator('[data-sheet]').bounding_box()
        box = self.page.locator('.dwg-region[data-layer=views]').bounding_box()
        for key, expected in {"x": sheet['x'] + .05 * sheet['width'], "y": sheet['y'] + .1 * sheet['height'],
                              "width": .48 * sheet['width'], "height": .4 * sheet['height']}.items():
            self.assertAlmostEqual(box[key], expected, delta=1)

    def test_chat_displays_original_crop_and_opens_its_view_on_the_sheet(self):
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        from langchain_core.messages import AIMessage
        from kb.tests.test_conversation_context import ConversationModel, call
        model = ConversationModel(responses=[
            call('drawing_views', {'drawing_no': 'S-1', 'view': 'FRONT'}, 'front'),
            AIMessage(content='Front view [1].')])
        # The live test server is WSGI. Consume the async chat stream on one
        # event loop, then load that saved conversation in the real widget.
        async def ask():
            self.async_client.cookies = self.client.cookies
            response = await self.async_client.post(reverse('kb:stream'), {
                'message': 'Show the front view of drawing S-1.', 'thread_id': 'view-test'})
            return b''.join([part async for part in response.streaming_content]).decode()

        page = self.page
        with patch('kb.config.llm_settings', return_value={'qa_enhance': False}), \
             patch('kb.agent._get_llm', return_value=model), patch('kb.keyword_index.get_chunks', return_value=self.rows):
            with ThreadPoolExecutor(max_workers=1) as worker:
                stream = worker.submit(asyncio.run, ask()).result(timeout=15)
            self.assertIn('target=d.', stream)
            page.goto(self.live_server_url + reverse('kb:ask') + '?embed=1&conv=view-test')
            expect(page.locator('.answer').last).to_contain_text('Front view', timeout=12000)
            expect(page.locator('.chat-source-chip')).to_have_count(1)
            card = page.locator('.chat-kb-image-card')
            expect(card).to_be_visible()
            page.wait_for_function("document.querySelector('.chat-kb-image-card img')?.naturalWidth > 1000")
            card.locator('.chat-kb-image-preview').click()
            expect(page.locator('.chat-kb-image-card.is-expanded')).to_be_visible()
            card.locator('.chat-kb-image-source').click()
            expect(page.locator('.ev-drawing-select')).to_have_value(f'd.{self.sheet.pk}.views.0')
            expect(page.locator('.ev-dialog .ev-box')).to_be_visible()

    def test_layers_group_shared_boxes_and_stay_registered(self):
        page = self.page
        page.goto(self.url)
        expect(page.locator('.dwg-region:visible')).to_have_count(3)
        expect(page.locator('.dwg-region[data-layer=dimensions], .dwg-layers [data-layer=dimensions]')).to_have_count(0)
        expect(page.locator('.dwg-region[data-estimate=no]')).to_have_count(1)
        expect(page.locator('.dwg-region[data-layer=bom]')).to_contain_text("Bolt")
        self.assert_aligned()
        page.locator('[data-mode=boxes]').click()
        expect(page.locator('.dwg-tag:visible')).to_have_count(0)
        expect(page.locator('.dwg-region:visible')).to_have_count(3)
        page.locator('.dwg-layers [data-layer=bom]').click()
        expect(page.locator('.dwg-region:visible')).to_have_count(2)
        page.locator('[data-mode=off]').click()
        expect(page.locator('.dwg-region:visible')).to_have_count(0)
        expect(page.locator('[data-sheet]')).to_be_visible()
        page.locator('[data-mode=labels]').click()
        expect(page.locator('.dwg-tag:visible')).to_have_count(2)
        page.locator('.dwg-layers [data-layer=bom]').click()
        page.locator('.dwg-region[data-layer=bom] .dwg-tag').click()
        expect(page.locator('#dwg-fields .dwg-row:visible')).to_have_count(2)
        expect(page.locator('[data-crop]')).to_be_visible()
        page.locator('[data-hide-region]').click()
        expect(page.locator('.dwg-region[data-layer=bom]')).to_be_hidden()
        page.locator('[data-restore]').click()
        expect(page.locator('.dwg-region:visible')).to_have_count(3)
        page.locator('[data-zoom=in]').click()
        expect(page.locator('[data-scale]')).to_have_text('130%')
        self.assert_aligned()
        page.mouse.move(350, 350)
        page.mouse.down()
        page.mouse.move(440, 380, steps=5)
        page.mouse.up()
        expect(page.locator('dialog[open]')).to_have_count(0)
        self.assert_aligned()
        page.locator('[data-zoom=fit]').click()
        expect(page.locator('[data-scale]')).to_have_text('100%')
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_function("document.querySelector('[data-sheet]').getBoundingClientRect().width < 390")
        self.assert_aligned()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        page.locator('[data-unplaced]').click()
        expect(page.locator('[id="notes.0"]')).to_be_visible()
        expect(page.locator('[data-crop]')).to_be_hidden()
        page.keyboard.press('Escape')
        page.locator('[data-open=dwg-versions]').click()
        expect(page.locator('#dwg-versions')).to_be_visible()

    def test_hash_navigation_and_corrections(self):
        page = self.page
        page.goto(self.url + '#views.0')
        expect(page.locator('[id="views.0"]')).to_be_visible()
        page.locator('[href="#bom.0"]').first.click()
        expect(page.locator('[id="bom.0"]')).to_be_visible()
        expect(page.locator('[id="bom.1"]')).to_be_hidden()
        page.locator('[id="bom.0"] .dwg-edit summary').click()
        expect(page.locator('[id="bom.0"] input[name=description]')).to_have_value('Bolt')
        page.locator('[id="bom.0"] [data-locate]').click()
        expect(page.locator('#dwg-fields')).to_be_hidden()
        expect(page.locator('.dwg-region[data-layer=bom].is-active')).to_have_count(1)
        expect(page.locator('[data-scale]')).not_to_have_text('100%')
        page.goto(self.url + '#dimensions.0')
        expect(page.locator('[id="dimensions.0"]')).to_contain_text('Ø25')
        expect(page.locator('[data-hide-region]')).to_be_hidden()
        page.locator('[id="dimensions.0"] [data-locate]').click()
        expect(page.locator('.dwg-region.is-active')).to_have_count(0)
        expect(page.locator('.dwg-tag')).not_to_contain_text(['Ø25'])
