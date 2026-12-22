"""Hosted PaddleOCR uses the existing batch contract, never Ovis-specific prompts."""
import base64
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx
from PIL import Image

from kb import ocr_client
from kb.ocr_models import PADDLE
from kb.ocr_queue import OUTAGE_MARKERS
from kb.ovisocr import ParseError, ServiceUnavailable
from kb.tests.test_ocr_client import pdf_bytes, regions


def batch(*texts):
    return httpx.Response(200, json={"results": [{"status": "ok", "markdown": text} for text in texts]})


class PaddleBatchTests(TestCase):
    def setUp(self):
        self.cfg = {"api_base": "http://ocr.test/paddle/v1", "model": PADDLE,
                    "api_key": "paddle-test", "concurrency": 1}
        self.enterContext(patch.object(ocr_client, "_settings", return_value=self.cfg))
        self.enterContext(patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(self.handle)))
        self.paths = []
        self.prompts = ["document_markdown", "document_structured"]
        self.responses = []
        self.headers = []
        self.requests = []
        self.model_list = None

    def handle(self, request):
        self.paths.append(request.url.path)
        self.headers.append(request.headers.get("authorization"))
        if request.url.path == "/paddle/v1/ocr/prompts":
            if self.prompts is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"prompts": self.prompts, "max_batch_pages": 3})
        if request.url.path == "/paddle/v1/models":
            if self.model_list is None:
                return httpx.Response(405)
            return httpx.Response(200, json={"data": [{"id": name} for name in self.model_list]})
        self.assertEqual((request.method, request.url.path), ("POST", "/paddle/v1/ocr/batch"))
        body = json.loads(request.content)
        self.assertEqual(set(body), {"items", "prompt_name", "max_tokens"})
        self.assertEqual(body["max_tokens"], 16384)
        for item in body["items"]:
            self.assertEqual(set(item), {"image_base64"})
            with Image.open(io.BytesIO(base64.b64decode(item["image_base64"], validate=True))) as image:
                self.assertEqual(image.format, "PNG")
        self.requests.append((body["prompt_name"], len(body["items"])))
        return self.responses.pop(0)

    def parse(self, pages):
        path = Path(self.enterContext(TemporaryDirectory())) / "manual.pdf"
        path.write_bytes(pdf_bytes(pages, rotate_last=True))
        self.progress = []
        return ocr_client.parse_pdf(path, self.progress.append)

    def test_structured_pages_and_click_time_boxes_use_same_service(self):
        self.cfg["api_base"] += "/ocr/batch/"
        self.cfg["model"] = "PaddlePaddle/PaddleOCR-VL-1.8-0.9B"
        page = json.dumps(regions())
        self.responses = [batch(page), batch(page, page, page), batch(page)]
        md, images, blocks = self.parse(4)
        self.assertEqual(md.count("25 Nm"), 4)
        self.assertTrue(images)
        self.assertEqual([b["page_idx"] for b in blocks], [n // 4 for n in range(16)])
        self.assertEqual(blocks[6]["bbox"], [100, 500, 800, 800])
        self.assertTrue(all(line.startswith(PADDLE) for line in self.progress))
        with Image.new("RGB", (80, 80)) as image:
            png = io.BytesIO()
            image.save(png, "PNG")
        self.assertEqual(ocr_client.page_regions(png.getvalue()), regions())
        self.assertEqual(self.requests, [("document_structured", n) for n in (1, 3, 1)])
        self.assertEqual(set(self.headers), {"Bearer paddle-test"})

    def test_wrong_page_order_or_prompt_is_rejected_before_indexing(self):
        for payload in ({"results": [{"index": 1}, {"index": 0}]},
                        {"prompt_name": "document_markdown", "results": [{}, {}]}):
            self.responses = [batch(json.dumps(regions())), httpx.Response(200, json=payload)]
            with self.assertRaisesRegex(ParseError, "page order|wrong task"):
                self.parse(3)

    def test_batch_only_service_accepts_a_synthetic_test_page_without_discovery(self):
        self.cfg.update(model="PaddleOCR 1.8", api_base="http://ocr.test/paddle")
        self.prompts = None
        self.responses = [batch(json.dumps(regions()))]
        result = ocr_client.probe()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.paths, ["/paddle/v1/ocr/prompts", "/paddle/v1/models", "/paddle/v1/ocr/batch"])
        self.assertEqual(self.requests, [("document_structured", 1)])
        self.assertIn("document_structured", result["detail"])

    def test_discovery_can_wait_30_seconds_without_changing_batch_timeouts(self):
        timeouts = []

        def capture(request):
            timeout = request.extensions["timeout"]
            timeouts.append((request.url.path.rsplit("/", 1)[-1], timeout["read"], timeout["connect"]))
            return self.handle(request)

        self.prompts = None
        self.model_list = [PADDLE]
        self.responses = [batch(json.dumps(regions())), batch(json.dumps(regions()))]
        with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(capture)):
            self.assertTrue(ocr_client.probe()["ok"])
            self.parse(1)
        discovery = [("prompts", 30, 10), ("models", 30, 10)]
        self.assertEqual(timeouts, discovery + [("batch", 45, 45)] + discovery + [("batch", 600, 600)])

    def test_ovis_only_model_list_blocks_a_misdirected_paddle_request(self):
        self.prompts = None
        self.model_list = ["OvisOCR3"]
        self.assertFalse(ocr_client.probe()["ok"])
        with self.assertRaisesRegex(ParseError, "not listed"):
            self.parse(1)
        self.assertFalse(self.requests)

    def test_markdown_only_host_honors_batch_size_and_declines_box_requests(self):
        self.prompts = ["document_markdown"]
        self.responses = [batch("First"), batch("Second", "Third", "Fourth")]
        _, _, blocks = self.parse(4)
        self.assertEqual([b["page_idx"] for b in blocks], list(range(4)))
        self.assertEqual(self.requests, [("document_markdown", 1), ("document_markdown", 3)])
        self.assertEqual(ocr_client.page_regions(b"unused"), [])

    def test_probe_detects_malformed_or_empty_regions_and_batch_auth_failure(self):
        for text in ("[]", "not json", '[{"category":"text","content":"X","bbox":[1,2,3000,4]}]'):
            self.responses = [batch(text)]
            self.assertFalse(ocr_client.probe()["ok"])
        self.responses = [httpx.Response(401)]
        result = ocr_client.probe()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 401)
        self.assertIn(PADDLE, result["detail"])

    def test_endpoint_change_does_not_forward_the_ovis_key(self):
        self.cfg.update(model="OvisOCR3", api_base="http://ocr.test/ovis/v1", api_key="ovis-only")
        self.responses = [batch(json.dumps(regions()))]
        self.assertTrue(ocr_client.probe("http://ocr.test/paddle/v1", "", PADDLE)["ok"])
        self.assertEqual(self.headers, [None, None])

    def test_overload_uses_queue_and_page_errors_retry_only_that_page(self):
        for status in (429, 503):
            self.responses = [httpx.Response(status)]
            with self.assertRaises(ServiceUnavailable) as caught:
                self.parse(1)
            self.assertTrue(any(marker in str(caught.exception) for marker in OUTAGE_MARKERS))
            self.assertIn(PADDLE, str(caught.exception))
        self.responses = [batch(json.dumps(regions())), batch("bad"), batch(json.dumps(regions()))]
        md, _, _ = self.parse(2)
        self.assertEqual(md.count("25 Nm"), 2)
        self.assertEqual(sum("单独重试" in line for line in self.progress), 1)
