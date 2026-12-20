"""文档查看页的原文对照：正文里的页码锚点 + 任意一页原文的渲染接口。"""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import Client, SimpleTestCase, TestCase, override_settings

from kb.doc_pages import annotate, page_anchors
from kb.md2html import md_to_html
from kb.models import Document, KnowledgeBase
from kb.pipeline import rewrite_img_srcs
from kb.provenance import persist_content_list

DOC_ID = "0d0c0000-0000-0000-0000-000000000001"

_MD = """## 检验报告

游乐设施为创极速光轮，**工作单号** 7336768。

<table><tr><td>收件数量</td><td>19</td></tr><tr><td>检验数量</td><td>19</td></tr></table>

1. 第一步检查
2. 第二步

![示意图](images/abc123.jpg)
"""

_CONTENT_LIST = [
    {"type": "text", "text": "检验报告", "page_idx": 0, "bbox": [100, 50, 300, 90]},
    {"type": "text", "text": "游乐设施为创极速光轮，工作单号 7336768。", "page_idx": 0,
     "bbox": [50, 120, 700, 160]},
    {"type": "table", "table_body": "<table><tr><td>收件数量</td><td>19</td></tr></table>",
     "table_caption": [], "page_idx": 1, "bbox": [40, 200, 900, 600]},
    {"type": "list", "text": "第一步检查", "page_idx": 2},
    {"type": "text", "text": "正文里没有的一段话，应当被跳过", "page_idx": 2},
    {"type": "image", "img_path": "images/abc123.jpg", "page_idx": 3, "bbox": [200, 300, 800, 700]},
    # 页眉不参与；太短的、页码不对的块也不留锚点
    {"type": "header", "text": "检验报告", "page_idx": 0, "bbox": [0, 0, 50, 20]},
    {"type": "text", "text": "2", "page_idx": 4},
    {"type": "text", "text": "页码不对的一段文字", "page_idx": "7"},
]


def _html(doc_id=DOC_ID, md=_MD):
    return rewrite_img_srcs(md_to_html(md), doc_id)


class PageAnchorTests(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        override = self.settings(DATA_DIR=Path(directory.name))
        override.enable()
        self.addCleanup(override.disable)
        self.html = _html()

    def test_anchors_sit_at_the_start_of_their_block_in_reading_order(self):
        out = annotate(DOC_ID, self.html, _CONTENT_LIST)
        self.assertIn('<h2><span class="doc-pg" data-page="0" data-bbox="100,50,300,90" data-kind="text"></span>检验报告</h2>', out)
        self.assertIn('<p><span class="doc-pg" data-page="0" data-bbox="50,120,700,160" data-kind="text"></span>游乐设施', out)
        # 表格：第一行第一个单元格的开头
        self.assertIn('<tr><td><span class="doc-pg" data-page="1" data-bbox="40,200,900,600" data-kind="table"></span>收件数量</td>', out)
        self.assertIn('<li><span class="doc-pg" data-page="2" data-kind="text"></span>第一步检查</li>', out)
        self.assertIn('<p><span class="doc-pg" data-page="3" data-bbox="200,300,800,700" data-kind="image"></span><img', out)
        self.assertEqual(out.count('class="doc-pg"'), 5)
        # 其余正文原样保留
        self.assertIn('<strong>工作单号</strong> 7336768。', out)
        self.assertIn('<li>第二步</li>', out)
        offsets = [anchor["offset"] for anchor in page_anchors(DOC_ID, self.html, _CONTENT_LIST)]
        self.assertEqual(offsets, sorted(set(offsets)))

    def test_text_inside_scripts_is_never_matched(self):
        html = "<script>var note = '只出现在脚本里的唯一文字';</script>" + self.html
        content_list = [{"type": "text", "text": "只出现在脚本里的唯一文字", "page_idx": 9}] + _CONTENT_LIST
        self.assertNotIn('data-page="9"', annotate(DOC_ID, html, content_list))

    def test_separate_source_lines_in_one_paragraph_get_their_own_boxes(self):
        body = "<p>First line &amp; note &#65; second line</p>"
        layout = [
            {"type": "text", "text": "First line & note", "page_idx": 0, "bbox": [20, 10, 80, 25]},
            {"type": "text", "text": "A second line", "page_idx": 0, "bbox": [20, 40, 90, 55]},
        ]
        marked = annotate(DOC_ID, body, layout)
        self.assertIn('data-bbox="20,10,80,25" data-kind="text"></span>First line &amp; note ', marked)
        self.assertIn('data-bbox="20,40,90,55" data-kind="text"></span>&#65; second line', marked)

    def test_tables_are_anchored_at_their_first_cell(self):
        html = _html(md=(
            "<p>表1 检验数量</p>\n\n"
            "<table><tr><td>编号</td><td>甲</td></tr><tr><td>丙</td><td>丁</td></tr></table>\n\n"
            "<table><tr><td>戊</td><td>己</td></tr><tr><td>1</td><td>2</td></tr></table>"))
        out = annotate(DOC_ID, html, [
            # 表体整个对不上：拿表题找，锚点在表题那一段的开头
            {"type": "table", "page_idx": 3, "table_caption": ["表1 检验数量"],
             "table_body": "<table><tr><td>完全不同</td></tr></table>"},
            # 第一行对不上（清洗时被改写）：拿后面的行找，锚点仍落在第一个单元格
            {"type": "table", "page_idx": 4, "bbox": [40, 200, 900, 600],
             "table_body": "<table><tr><td>对不上的表头</td></tr><tr><td>丙</td><td>丁</td></tr></table>"},
            # 表体是 Markdown 表格也一样
            {"type": "table", "page_idx": 5, "table_body": "| 戊 | 己 |\n|---|---|\n| 1 | 2 |"},
        ])
        self.assertIn('<p><span class="doc-pg" data-page="3" data-kind="table"></span>表1 检验数量</p>', out)
        self.assertIn('<td><span class="doc-pg" data-page="4" data-bbox="40,200,900,600" data-kind="table"></span>编号</td>', out)
        self.assertIn('<td><span class="doc-pg" data-page="5" data-kind="table"></span>戊</td>', out)
        self.assertEqual(out.count('class="doc-pg"'), 3)

    def test_multiline_table_keeps_its_page_anchor_and_later_paragraph(self):
        table = '<table><tr><td colspan="2">收货单位\n某某公司</td></tr>\n<tr><td>件数</td><td>23</td></tr></table>'
        body = _html(md=table + '\n\n下一页的说明文字')
        out = annotate(DOC_ID, body, [
            {"type": "table", "page_idx": 0, "table_body": table},
            {"type": "text", "page_idx": 1, "text": "下一页的说明文字"},
        ])
        self.assertIn('<td colspan="2"><span class="doc-pg" data-page="0" data-kind="table"></span>收货单位', out)
        self.assertIn('某某公司</td>', out)
        self.assertIn('<p><span class="doc-pg" data-page="1" data-kind="text"></span>下一页的说明文字', out)

    def test_short_headings_only_match_right_after_the_previous_block(self):
        paragraph = "这一段说明文字写得很长很长很长很长。" * 12
        html = _html(md="## 第一章 总则\n\n" + paragraph + "\n\n## 目录\n\n后面的正文第一段。\n\n后面的正文第二段。")
        out = annotate(DOC_ID, html, [
            {"type": "text", "text": "第一章 总则", "page_idx": 0},
            {"type": "text", "text": paragraph, "page_idx": 0},
            {"type": "text", "text": "目录", "page_idx": 1},     # 只有三个字：紧跟在上一块后面才认
            {"type": "text", "text": "后面的正文第二段。", "page_idx": 3},
        ])
        self.assertIn('<h2><span class="doc-pg" data-page="1" data-kind="text"></span>目录</h2>', out)
        self.assertIn('<p><span class="doc-pg" data-page="3" data-kind="text"></span>后面的正文第二段。</p>', out)
        # 离上一块很远（中间的块在正文里找不到）、或者排在它前面的块之前：满篇同名的字太多，不认
        for blocks in (
            [{"type": "text", "text": "第一章 总则", "page_idx": 0},
             {"type": "text", "text": "正文里没有的一段话，所以下一块离得很远很远。", "page_idx": 2},
             {"type": "text", "text": "目录", "page_idx": 9}],
            [{"type": "text", "text": "目录", "page_idx": 9},
             {"type": "text", "text": "第一章 总则", "page_idx": 0}],
        ):
            self.assertNotIn('data-page="9"', annotate(DOC_ID, html, blocks))

    def test_formatting_lists_and_formulas_still_locate(self):
        html = _html(md="## 3.1 检查 **制动器** 间隙\n\n- 先目视检查\n- 再用塞尺测量\n\n$$\nF = \\mu N\n$$\n")
        out = annotate(DOC_ID, html, [
            {"type": "text", "text": "3.1 检查 制动器 间隙", "page_idx": 7},
            {"type": "list", "page_idx": 7, "list_items": [
                {"type": "list_item", "text": "目视检查"}, {"type": "list_item", "text": "再用塞尺测量"}]},
            {"type": "equation", "text": "F = \\mu N", "page_idx": 8},
        ])
        self.assertIn('<h2><span class="doc-pg" data-page="7" data-kind="text"></span>3.1 检查 <strong>制动器</strong> 间隙</h2>', out)
        self.assertIn('<li><span class="doc-pg" data-page="7" data-kind="text"></span>先目视检查</li>', out)
        self.assertIn('<p><span class="doc-pg" data-page="8" data-kind="text"></span>$$ F = \\mu N $$</p>', out)
        self.assertEqual(out.count('class="doc-pg"'), 3)

    def test_anchors_are_cached_until_the_html_or_the_layout_changes(self):
        first = annotate(DOC_ID, self.html, _CONTENT_LIST)
        # 同一份正文、同一版版面数据换了内容：仍用缓存的结果
        other = [{"type": "text", "text": "检验报告", "page_idx": 8}]
        self.assertEqual(annotate(DOC_ID, self.html, other), first)
        with patch("kb.doc_pages.page_anchors", side_effect=AssertionError("应命中缓存，不重算")):
            self.assertEqual(annotate(DOC_ID, self.html, _CONTENT_LIST), first)
        # 重新识别过（版面数据换了版本）→ 重算；正文变了 → 也重算
        self.assertIn('data-page="8"', annotate(DOC_ID, self.html, other, "v2"))
        changed = self.html.replace("检验报告", "检修报告")
        out = annotate(DOC_ID, changed, _CONTENT_LIST)
        self.assertNotIn('data-bbox="100,50,300,90"', out)
        self.assertIn('<p><span class="doc-pg" data-page="0" data-bbox="50,120,700,160" data-kind="text"></span>游乐设施', out)

    def test_documents_without_locatable_blocks_are_returned_unchanged(self):
        for content_list in (None, [], "not a list", [{"type": "image", "img_path": "images/zzz.jpg", "page_idx": 1}]):
            self.assertEqual(annotate(DOC_ID, self.html, content_list), self.html)
        with patch("kb.doc_pages.page_anchors", side_effect=RuntimeError("boom")):
            self.assertEqual(annotate(DOC_ID, self.html, _CONTENT_LIST), self.html)


class DocumentPageViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="pages-admin", password="pw", is_staff=True, is_superuser=True)
        self.outsider = get_user_model().objects.create_user(username="pages-outsider", password="pw")
        self.kb = KnowledgeBase.objects.create(name="对照库", slug="doc-pages-lib", department="机械")
        self.doc = Document.objects.create(
            kb=self.kb, original_name="对照.pdf", file_type="pdf", status="completed", md_content=_MD)
        self.doc.html_content = _html(self.doc.id)
        self.doc.save(update_fields=["html_content"])
        self.client = Client()
        self.client.force_login(self.user)

    def attach(self, pdf_bytes):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        override = override_settings(MEDIA_ROOT=Path(directory.name), DATA_DIR=Path(directory.name))
        override.enable()
        self.addCleanup(override.disable)
        self.doc.file.save("pages.pdf", ContentFile(pdf_bytes))
        self.doc.refresh_from_db()

    def test_pdf_document_gets_the_page_pane_and_page_anchors(self):
        from kb.tests.pdf_samples import build_pdf
        self.attach(build_pdf([{} for _ in range(6)]))
        persist_content_list(self.doc.id, _CONTENT_LIST)
        response = self.client.get(f"/kb/doc/{self.doc.id}/html/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-doc-pages')
        self.assertContains(response, f'data-page-url="/kb/doc/{self.doc.id}/page/"')
        self.assertContains(response, 'data-page-count="6"')
        self.assertContains(response, '<li><span class="doc-pg" data-page="2" data-kind="text"></span>第一步检查</li>')
        self.assertContains(response, "js/doc_pages.js")

    def test_documents_without_a_pdf_keep_the_plain_viewer(self):
        from kb.tests.pdf_samples import build_pdf
        persist_content_list(self.doc.id, _CONTENT_LIST)
        response = self.client.get(f"/kb/doc/{self.doc.id}/html/")
        self.assertContains(response, 'id="docViewer"')
        self.assertNotContains(response, "data-doc-pages")
        self.assertNotContains(response, "doc-pg")
        word = Document.objects.create(kb=self.kb, original_name="说明.docx", file_type="docx",
                                       status="completed", md_content="文字说明")
        word.file.save("notes.docx", ContentFile(b"PK"), save=True)
        response = self.client.get(f"/kb/doc/{word.id}/html/")
        self.assertNotContains(response, "data-doc-pages")

    def test_missing_batch_boxes_use_pdf_glyphs_and_preserve_existing_highlights(self):
        from kb.tests.pdf_samples import build_pdf
        self.attach(build_pdf([{"rotate": 90, "crop": (20, 30, 550, 800),
                                "text": [(110, 180, "Pressure +12.5", 14)]}]))
        self.doc.html_content = "<p>Pressure +12.5</p><p>Second passage</p>"
        self.doc.save(update_fields=["html_content"])
        persist_content_list(self.doc.id, [
            {"type":"text", "page_idx":0, "text":"Pressure +12.5"},
            {"type":"text", "page_idx":0, "text":"Second passage", "bbox":[1,2,30,40]}])
        with patch("kb.ocr_client.page_regions", side_effect=AssertionError("Opening the viewer must stay local")):
            response = self.client.get(f"/kb/doc/{self.doc.id}/html/")
        self.assertRegex(response.content.decode(), r'data-page="0" data-bbox="[0-9.,]+" data-kind="text"></span>Pressure')
        self.assertContains(response, 'data-bbox="1,2,30,40" data-kind="text"></span>Second')

    def test_scanned_page_positions_are_private_versioned_and_cached_without_reingestion(self):
        from kb.ocr_geometry import layout_revision
        from kb.tests.pdf_samples import build_pdf
        self.attach(build_pdf([{"image": [(32,60,200,100)]}]))
        self.doc.html_content = "<p>Scanned pressure range</p><p>Unverified wording</p>"
        self.doc.save(update_fields=["html_content"])
        layout = [{"type":"text", "page_idx":0, "text":"Scanned pressure range"},
                  {"type":"text", "page_idx":0, "text":"Unverified wording"}]
        persist_content_list(self.doc.id, layout)
        url = f"/kb/doc/{self.doc.id}/page/0/boxes/"
        view = f"/kb/doc/{self.doc.id}/html/"
        revision = layout_revision(self.doc.id, self.doc.file.path)
        headers = {"HTTP_X_LAYOUT_REVISION":revision}
        regions = [{"category":"text", "content":"Scanned pressure range", "bbox":[50,60,500,100]}]
        outsider = Client()
        outsider.force_login(self.outsider)
        with patch("kb.ocr_client.page_regions", return_value=regions) as ocr:
            self.assertContains(self.client.get(view), 'data-layout-block="0"')
            self.assertEqual(self.client.get(url).status_code, 405)
            self.assertEqual(Client().post(url, **headers).status_code, 302)
            self.assertEqual(outsider.post(url, **headers).status_code, 404)
            self.assertEqual(self.client.post(url.replace("/0/", "/2/"), **headers).status_code, 404)
            self.assertEqual(self.client.post(url, HTTP_X_LAYOUT_REVISION="stale").status_code, 409)
            ocr.assert_not_called()
            for _ in range(2):
                response = self.client.post(url, **headers)
                self.assertEqual(response.json(), {"revision":revision,"boxes":{"0":[50,60,500,100]}})
            ocr.assert_called_once()
            self.assertContains(self.client.get(view), 'data-bbox="50,60,500,100" data-kind="text"></span>Scanned')
            persist_content_list(self.doc.id, layout + [{"type":"text","page_idx":0,"text":"New text"}])
            self.assertEqual(self.client.post(url, **headers).status_code, 409)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.html_content, "<p>Scanned pressure range</p><p>Unverified wording</p>")

    def test_unreadable_pdf_keeps_the_page_and_hides_the_pane(self):
        self.attach(b"this is not a pdf")
        response = self.client.get(f"/kb/doc/{self.doc.id}/html/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "data-doc-pages")

    def test_page_image_follows_document_access_and_real_page_numbers(self):
        from kb.tests.pdf_samples import build_pdf
        self.attach(build_pdf([{} for _ in range(6)]))
        url = f"/kb/doc/{self.doc.id}/page/"
        self.assertEqual(Client().get(url + "0.jpg").status_code, 302)
        outsider = Client()
        outsider.force_login(self.outsider)
        self.assertEqual(outsider.get(url + "0.jpg").status_code, 404)
        response = self.client.get(url + "5.jpg")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertTrue(response.content.startswith(b"\xff\xd8"))
        self.assertEqual(response["Cache-Control"], "private, max-age=86400")
        self.assertEqual(self.client.get(url + "6.jpg").status_code, 404)
        self.assertEqual(self.client.get(url + "-1.jpg").status_code, 404)

    def test_under_a_mount_prefix_images_and_page_urls_carry_the_prefix(self):
        from kb.tests.pdf_samples import build_pdf
        self.attach(build_pdf([{} for _ in range(2)]))
        url = f"/kb/doc/{self.doc.id}/html/"
        # 本地（没有挂载前缀）：照旧
        self.assertContains(self.client.get(url), f'src="/kb/doc/{self.doc.id}/img/abc123.jpg"')
        # 工作站把应用挂在 /uc12/ 下：不带前缀的地址浏览器会按站点根去请求，被网关挡掉
        with override_settings(FORCE_SCRIPT_NAME="/uc12"), patch.dict(os.environ, {"APP_BASE_PATH": "/uc12"}):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'data-page-url="/uc12/kb/doc/{self.doc.id}/page/"')
        self.assertContains(response, f'src="/uc12/kb/doc/{self.doc.id}/img/abc123.jpg"')
        self.assertNotContains(response, 'src="/kb/doc/')
        self.assertNotContains(response, "/uc12/uc12/")

    def test_a_page_that_does_not_render_is_reported_with_its_cause(self):
        from kb.pdf_pages import PdfError
        from kb.tests.pdf_samples import build_pdf
        self.attach(build_pdf([{} for _ in range(3)]))
        url = f"/kb/doc/{self.doc.id}/page/"
        failure = PdfError("Failed to load page.")
        with patch("kb.pdf_pages.render_page_jpeg", side_effect=failure), \
                self.assertLogs("kb.views", level="WARNING") as logs:
            response = self.client.get(url + "2.jpg")
        self.assertEqual(response.status_code, 500)
        # 原因写在第一行里（只看第一行也知道为什么），堆栈跟在后面
        self.assertEqual(logs.output[0].splitlines()[0],
                         f"WARNING:kb.views:原文页渲染失败 doc={self.doc.id} page=2: PdfError: Failed to load page.")
        self.assertIs(logs.records[0].exc_info[1], failure)
        with patch("kb.pdf_pages.render_page_jpeg", side_effect=OSError("disk\ngone")), \
                self.assertLogs("kb.views", level="WARNING") as logs:
            self.client.get(url + "0.jpg")
        self.assertEqual(logs.output[0].splitlines()[0],
                         f"WARNING:kb.views:原文页渲染失败 doc={self.doc.id} page=0: OSError: disk gone")
        # 原文打不开：查看页不出原文栏，日志里也说一声
        broken = PdfError("Failed to load document (PDFium: Data format error).")
        with patch("kb.pdf_pages.PdfPages", side_effect=broken), \
                self.assertLogs("kb.views", level="WARNING") as logs:
            response = self.client.get(f"/kb/doc/{self.doc.id}/html/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "data-doc-pages")
        self.assertEqual(logs.output[0].splitlines()[0],
                         f"WARNING:kb.views:读原文页数失败 doc={self.doc.id}: PdfError: {broken}")
