"""队列体检的单页识别对比（&ocrpage=）：同一页用 Markdown 任务和版面任务各识别一遍。"""
import io
import json
import tempfile
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from kb import ovisocr
from kb.models import Document, KnowledgeBase

MARKDOWN = "Scope\n\n![](images/bbox_100_100_500_600.jpg)\n\n<table><tr><td>1</td></tr></table>"
LAYOUT = json.dumps([
    {"category": "image", "bbox": [100, 100, 500, 600], "content": ""},
    {"category": "chart", "bbox": [520, 100, 900, 600], "content": ""},
    {"category": "text", "bbox": [100, 700, 900, 900], "content": "Scope"}])


def _png() -> bytes:
    from PIL import Image
    buffer = io.BytesIO()
    with Image.new("RGB", (64, 96), (240, 240, 240)) as canvas:
        canvas.save(buffer, format="PNG")
    return buffer.getvalue()


class OcrPageProbeTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("ocr-operator", is_staff=True))
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(tempfile.TemporaryDirectory())))
        folder = KnowledgeBase.objects.create(name="Disney Standard (FOS)", slug="disney-standard-fos", is_folder=True)
        child = KnowledgeBase.objects.create(name="spfile-a", slug="spfile-a", parent=folder)
        Document.objects.create(kb=child, original_name="193142.pdf", file_type="pdf", status="completed",
                                file="standards/193142.pdf")
        pdf = MagicMock()
        pdf.__len__.return_value = 7
        self.backend = MagicMock()
        self.backend.tasks = (ovisocr.MARKDOWN_TASK, ovisocr.STRUCTURED_TASK)
        self.backend.batch_pages.side_effect = lambda pages, task: [MARKDOWN if task == ovisocr.MARKDOWN_TASK else LAYOUT]
        self.enterContext(patch("kb.pdf_pages.PdfPages", MagicMock(return_value=pdf)))
        self.enterContext(patch("kb.ovisocr.OvisBackend", MagicMock(return_value=self.backend)))
        self.enterContext(patch("kb.ovisocr._render_page", MagicMock(return_value=_png())))

    def get(self, query):
        return self.client.get("/health/queue/?ocrpage=" + query).json()["ocr_page"]

    def test_one_page_is_recognized_by_both_tasks_and_compared(self):
        info = self.get("disney-standard-fos&name=193142.pdf&page=9")
        self.assertEqual((info["ok"], info["doc"], info["page"], info["of"]), (True, "193142.pdf", 7, 7))
        markdown, layout = info["document_markdown"], info["document_structured"]
        self.assertEqual((markdown["figures"], markdown["tables"], markdown["preview"][:5]), (1, 1, "Scope"))
        self.assertEqual((layout["figures"], layout["categories"]), (2, {"image": 1, "chart": 1, "text": 1}))
        self.assertEqual(self.backend.batch_pages.call_count, 2)

    def test_a_task_the_service_lacks_is_reported_and_other_requests_explain_themselves(self):
        self.backend.tasks = (ovisocr.MARKDOWN_TASK,)
        info = self.get("disney-standard-fos&name=193142.pdf&page=oops")
        self.assertEqual((info["document_structured"]["offered"], info["document_markdown"]["figures"], info["page"]),
                         (False, 1, 1))
        self.assertEqual(self.get("disney-standard-fos&name=nope.pdf")["ok"], False)
        self.assertEqual(self.get("no-such-library"), {"ok": False, "error": "没有该知识库"})
        self.assertNotIn("ocr_page", self.client.get("/health/queue/").json())
