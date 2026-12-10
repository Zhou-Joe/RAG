"""队列体检的识别结果对照（&ocr=）：文档识别出了多少插图、走的哪条识别路线。"""
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from kb import provenance
from kb.models import Document, KnowledgeBase

FIGURE = "images/" + "a1" * 32 + ".jpg"


class OcrDocumentProbeTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root))
        owner = get_user_model().objects.create_user("probe-owner", is_staff=True)
        self.client.force_login(owner)
        old = KnowledgeBase.objects.create(name="Maintenance manual", slug="maintenance-manual", created_by=owner)
        folder = KnowledgeBase.objects.create(name="Disney Standard (FOS)", slug="disney-standard-fos",
                                              is_folder=True, created_by=owner)
        child = KnowledgeBase.objects.create(name="spfile-a", slug="spfile-a", parent=folder, created_by=owner)
        # 旧文档：版面任务给出的条目（有标题层级、页码），OCR 文本里 2 张插图，盘上有图片文件。
        Document.objects.create(kb=old, original_name="manual.pdf", file_type="pdf", status="completed",
                                md_content="intro\n\n![](" + FIGURE + ")\n\ntail " + FIGURE)
        old_doc = Document.objects.get(kb=old)
        provenance.persist_content_list(old_doc.id, [
            {"type": "text", "page_idx": 0, "text": "intro", "text_level": 1},
            {"type": "image", "page_idx": 0, "img_path": FIGURE},
            {"type": "page_number", "page_idx": 1, "text": "2"}])
        (root / "doc_images" / str(old_doc.id)).mkdir(parents=True)
        (root / "doc_images" / str(old_doc.id) / ("a1" * 32 + ".jpg")).write_bytes(b"jpeg")
        # 新文档：Markdown 任务给出的条目（只有文字和表格），没有插图，其中一页没识别完。
        Document.objects.create(kb=child, original_name="standard.pdf", file_type="pdf", status="completed",
                                md_content="scope\n\n<table><tr><td>a</td></tr></table>")
        provenance.persist_content_list(Document.objects.get(kb=child).id, [
            {"type": "text", "page_idx": 0, "text": "scope"},
            {"type": "table", "page_idx": 0, "table_body": "<table></table>"},
            {"type": "text", "page_idx": 2, "text": "x", "ocr_failed": True}])

    def test_libraries_are_found_by_name_or_slug_and_compared(self):
        row = self.client.get("/health/queue/?ocr=manual&limit=3").json()["ocr_documents"]["libraries"][0]
        self.assertEqual((row["slug"], row["count"]), ("maintenance-manual", 1))
        self.assertEqual({key: row[key] for key in ("pages", "text_figures", "docs_with_figures", "image_files",
                                                    "docs_with_files", "unfinished_pages", "routes")},
                         {"pages": 2, "text_figures": 2, "docs_with_figures": 1, "image_files": 1,
                          "docs_with_files": 1, "unfinished_pages": 0, "routes": {"layout": 1}})
        self.assertEqual((row["documents"][0]["route"], row["documents"][0]["text_figures"]), ("layout", 2))
        row = self.client.get("/health/queue/?ocr=disney-standard-fos&limit=abc").json()["ocr_documents"]["libraries"][0]
        self.assertEqual((row["count"], row["text_figures"], row["routes"], row["unfinished_pages"], row["blocks"]),
                         (1, 0, {"markdown": 1}, 1, {"text": 2, "table": 1}))   # 文件夹库连同子库
        self.assertNotIn("pdf_pages", row["documents"][0])                           # 没有源文件时不读 PDF

    def test_nothing_requested_or_nothing_matched(self):
        self.assertNotIn("ocr_documents", self.client.get("/health/queue/").json())
        body = self.client.get("/health/queue/?ocr=no-such-library").json()["ocr_documents"]
        self.assertEqual((body["ok"], body["libraries"]), (True, []))
