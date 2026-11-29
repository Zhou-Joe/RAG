"""API-only OvisOCR3 integration with real PDF rendering and fixture model responses."""
import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import pypdfium2 as pdfium
from PIL import Image

from kb import ocr_client
from kb.ovisocr import ParseError, page_content, structured_blocks


def pdf_bytes(pages=2, *, rotate_last=False):
    document = pdfium.PdfDocument.new()
    try:
        for index in range(pages):
            page = document.new_page(200, 300)
            if rotate_last and index == pages - 1:
                page.set_rotation(90)
            page.close()
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()
    finally:
        document.close()


def regions():
    return [
        {"category": "doc_title", "bbox": [50, 20, 950, 100], "content": "维护手册"},
        {"category": "table", "bbox": [50, 150, 950, 400],
         "content": "<table><tr><th>部件</th><th>扭矩</th></tr><tr><td>A-01</td><td>25 Nm</td></tr></table>"},
        {"category": "image", "bbox": [100, 500, 800, 800],
         "content": '<img src="images/bbox_100_500_800_800.jpg" />'},
        {"category": "footnote", "bbox": [50, 900, 950, 950], "content": "更换后重新检查。"},
    ]


def completion(content=None, finish_reason="stop"):
    return {"choices": [{"finish_reason": finish_reason,
                         "message": {"content": json.dumps(regions(), ensure_ascii=False) if content is None else content}}]}


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.config = {"api_base": "http://ocr.test/v1", "api_key": "api-test-key", "model": "company-ovisocr3"}
        self.settings_patch = patch.object(ocr_client, "_settings", return_value=self.config)
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)

    def parse(self, handler, source=None):
        with tempfile.TemporaryDirectory() as root, patch.object(
                ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
            path = Path(root) / "维护手册.pdf"
            path.write_bytes(pdf_bytes() if source is None else source)
            progress = []
            result = ocr_client.parse_pdf(path, progress.append)
            return result, progress

    def test_pdf_pages_use_configured_api_key_model_and_standard_chat_endpoint(self):
        sizes = []

        def handler(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(request.headers.get("authorization"), "Bearer api-test-key")
            body = json.loads(request.content)
            self.assertEqual(body["model"], "company-ovisocr3")
            messages = body["messages"][0]["content"]
            self.assertIn("JSON array", messages[1]["text"])
            data = messages[0]["image_url"]["url"]
            self.assertTrue(data.startswith("data:image/png;base64,"))
            with Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1]))) as image:
                sizes.append(image.size)
            return httpx.Response(200, json=completion())

        (md, images, blocks), progress = self.parse(handler, pdf_bytes(3, rotate_last=True))
        self.assertEqual(len(sizes), 3)
        self.assertLess(sizes[0][0], sizes[0][1])
        self.assertGreater(sizes[-1][0], sizes[-1][1])
        self.assertIn("# 维护手册", md)
        self.assertEqual(md.count("更换后重新检查。"), 3)
        self.assertIn("25 Nm", blocks[1]["table_body"])
        self.assertEqual([block["page_idx"] for block in blocks], [0] * 4 + [1] * 4 + [2] * 4)
        self.assertEqual(blocks[2]["bbox"], [100, 500, 800, 800])
        self.assertEqual(len(images), 2)  # Identical unrotated figures share a content hash.
        for block in blocks:
            if "img_path" in block:
                name = block["img_path"].split("/")[1]
                with Image.open(io.BytesIO(base64.b64decode(images[name].split(",", 1)[1]))) as image:
                    self.assertGreater(image.width, 0)
        self.assertIn("3/3", progress[-1])

    def test_truncated_second_page_fails_the_whole_document(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=completion(finish_reason="stop" if len(calls) == 1 else "length"))

        with self.assertRaisesRegex(ParseError, "Page 2/2.*truncation"):
            self.parse(handler)

    def test_native_task_service_probes_and_returns_page_regions_without_chat_metadata(self):
        requests = []

        def handler(request):
            requests.append(request.url.path)
            self.assertEqual(request.headers["authorization"], "Bearer task-key")
            if request.url.path == "/tasks":
                return httpx.Response(200, json={"tasks": ["plain_ocr", "document_structured"]})
            self.assertEqual(request.url.path, "/ocr")
            body = json.loads(request.content)
            self.assertEqual(body["task"], "document_structured")
            self.assertNotIn("model", body)
            self.assertTrue(base64.b64decode(body["images"][0]["b64"], validate=True).startswith(b"\x89PNG"))
            return httpx.Response(200, json={"text": json.dumps(regions()), "images": 1, "elapsed_ms": 250})

        cfg = {"api_base": "http://ocr.test:8889", "api_key": "task-key", "model": "ATH-MaaS/OvisOCR3"}
        with patch.object(ocr_client, "_settings", return_value=cfg):
            with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
                self.assertTrue(ocr_client.probe()["ok"])
            (_, _, blocks), _ = self.parse(handler)
        self.assertEqual(requests, ["/tasks", "/tasks", "/ocr", "/ocr"])
        self.assertEqual({b["page_idx"] for b in blocks}, {0, 1})

    def test_on_demand_coordinates_request_just_the_clicked_page(self):
        self.config["api_base"] = "http://ocr.test"
        with Image.new("RGB", (40, 25)) as image, io.BytesIO() as buffer:
            image.save(buffer, "PNG")
            png = buffer.getvalue()
        paths = []

        def handler(request):
            paths.append(request.url.path)
            if request.url.path == "/tasks":
                return httpx.Response(200, json={"tasks": ["document_structured", "document_markdown"]})
            body = json.loads(request.content)
            self.assertEqual(body["task"], "document_structured")
            self.assertEqual(body["pages"], [{"b64": base64.b64encode(png).decode("ascii")}])
            return httpx.Response(200, json={"texts": [json.dumps(regions())]})

        with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
            self.assertEqual(ocr_client.page_regions(png)[0]["bbox"], regions()[0]["bbox"])
        self.assertEqual(paths, ["/tasks", "/ocr_batch"])

    def test_markdown_batches_keep_page_order_tables_and_figure_coordinates(self):
        self.config["api_base"] = "http://ocr.test"
        sizes = []
        def handler(request):
            if request.url.path == "/tasks":
                return httpx.Response(200, json={"tasks": ["document_markdown", "document_structured"]})
            self.assertEqual(request.url.path, "/ocr_batch")
            self.assertEqual(request.headers["authorization"], "Bearer api-test-key")
            body = json.loads(request.content)
            self.assertEqual(body["task"], "document_markdown")
            self.assertEqual(body["batch_size"], 8)
            start = sum(sizes)
            sizes.append(len(body["pages"]))
            texts = []
            for i, page in enumerate(body["pages"], start):
                with Image.open(io.BytesIO(base64.b64decode(page["b64"], validate=True))) as image:
                    self.assertEqual(image.width > image.height, i == 17)
                texts.append(f"# Report page {i + 1}\n\nPage-specific evidence number {i + 1}.")
            if start == 0:
                texts[0] += '\n<table>\n<tr><td>Part 35</td></tr>\n</table>\n![](images/bbox_10_20_800_900.jpg)'
                texts[5] = ""  # A blank page still occupies its place in the batch.
            return httpx.Response(200, json={"task": "document_markdown", "pages": len(texts), "texts": texts})
        (md, images, blocks), progress = self.parse(handler, pdf_bytes(18, rotate_last=True))
        self.assertEqual(sizes, [8, 8, 2])
        self.assertIn("批量解析第 9–16/18 页", " ".join(progress))
        self.assertIn("18/18", progress[-1])
        self.assertEqual(sorted({b["page_idx"] for b in blocks}), list(range(18)))
        self.assertEqual([b["text"] for b in blocks if b.get("text", "").startswith("#")],
                         [f"# Report page {n}" for n in range(1, 19) if n != 6])
        table = next(b for b in blocks if b["type"] == "table")
        self.assertIn(table["table_body"], md)
        self.assertNotIn("\n", table["table_body"])
        self.assertTrue(all("bbox" not in b for b in blocks if b["type"] != "image"))
        figure = next(b for b in blocks if b["type"] == "image")
        self.assertEqual((figure["page_idx"], figure["bbox"]), (0, [10, 20, 800, 900]))
        self.assertIn(f"![]({figure['img_path']})", md)
        self.assertIn(figure["img_path"].split("/")[-1], images)

    def test_missing_batch_route_falls_back_once_per_document(self):
        self.config["api_base"] = "http://ocr.test"
        for status in (404, 405):
            calls = []
            def handler(request):
                calls.append(request.url.path)
                if request.url.path == "/tasks":
                    return httpx.Response(200, json={"tasks": ["document_structured", "document_markdown"]})
                if request.url.path == "/ocr_batch":
                    return httpx.Response(status)
                self.assertEqual(request.url.path, "/ocr")
                return httpx.Response(200, json={"text": json.dumps(regions())})
            with self.subTest(status=status):
                (_, _, blocks), _ = self.parse(handler, pdf_bytes(9))
                self.assertEqual(calls, ["/tasks", "/ocr_batch"] + ["/ocr"] * 9)
                self.assertEqual(blocks[-1]["page_idx"], 8)

    def test_invalid_or_failed_batch_never_indexes_partial_pages_or_retries_individually(self):
        self.config["api_base"] = "http://ocr.test"
        for status, reply in ((200, {"texts": ["partial"]}), (200, {"texts": ["a", None]}),
                              (200, {"texts": ["a", "b"], "finish_reasons": ["stop", "length"]}),
                              (401, {}), (500, {})):
            def handler(request):
                if request.url.path == "/tasks":
                    return httpx.Response(200, json={"tasks": ["document_structured", "document_markdown"]})
                self.assertEqual(request.url.path, "/ocr_batch")
                return httpx.Response(status, json=reply)
            with self.subTest(status=status, reply=reply), self.assertRaisesRegex(ParseError, "Pages 1-2/2"):
                self.parse(handler)

    def test_http_errors_report_status(self):
        for status in (401, 404, 429, 500):
            with self.subTest(status=status), self.assertRaisesRegex(ParseError, f"HTTP {status}"):
                self.parse(lambda request: httpx.Response(status, json={"error": "failure"}))

    def test_network_failure_is_actionable(self):
        def handler(request):
            raise httpx.ConnectError("connection refused", request=request)
        with self.assertRaisesRegex(ParseError, "Cannot connect"):
            self.parse(handler)

    def test_malformed_response_is_not_accepted_as_empty_ocr(self):
        for response in ({}, {"choices": []}, completion("{}"), completion("not json")):
            with self.subTest(response=response), self.assertRaises(ParseError):
                self.parse(lambda request: httpx.Response(200, json=response))

    def test_bad_pdf_is_rejected_before_an_api_call(self):
        def handler(request):
            self.fail("Damaged PDF must not reach the inference API")
        with self.assertRaisesRegex(ParseError, "Cannot open PDF"):
            self.parse(handler, b"not a PDF")

    def test_probe_checks_the_configured_model_id(self):
        for models, expected in ((["company-ovisocr3"], True), (["different-model"], False), ([], False)):
            def handler(request):
                self.assertEqual(request.url.path, "/v1/models")
                self.assertEqual(request.headers["authorization"], "Bearer api-test-key")
                return httpx.Response(200, json={"data": [{"id": model} for model in models]})
            with self.subTest(models=models), patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
                result = ocr_client.probe()
                self.assertEqual(result["ok"], expected)
                self.assertEqual(result["model"], "company-ovisocr3")

    def test_probe_rejects_auth_errors_and_invalid_model_lists(self):
        for status, data in ((401, {}), (503, {}), (200, {"data": None}), (200, [])):
            with self.subTest(status=status, data=data), patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(
                    lambda request: httpx.Response(status, json=data))):
                self.assertFalse(ocr_client.probe()["ok"])


class StructuredOutputTests(unittest.TestCase):
    def test_strict_output_rejects_missing_boxes_bad_json_and_unknown_categories(self):
        for raw in ('{}', '[{"category":"text","content":"x"}]', 'not json',
                    '[{"category":"text","content":"x","bbox":[900,0,100,200]}]',
                    '[{"category":"invented","content":"x","bbox":[0,0,100,100]}]'):
            with self.subTest(raw=raw), self.assertRaises(ParseError):
                structured_blocks(raw)
        self.assertEqual(structured_blocks("```json\n[]\n```"), [])

    def test_table_embedded_figure_is_cropped_and_reference_rewritten(self):
        image = Image.new("RGB", (200, 300), "white")
        try:
            blocks = [{"category": "table", "bbox": [0, 0, 1000, 1000],
                       "content": '<table><tr><td><img src="images/bbox_100_200_400_500.jpg"></td></tr></table>'}]
            assets = {}
            md, content = page_content(blocks, image, 0, assets)
            self.assertEqual(len(assets), 1)
            self.assertIn(f"images/{next(iter(assets))}", md)
            self.assertEqual(md, content[0]["table_body"])
            self.assertNotIn("bbox_", md)
        finally:
            image.close()


if __name__ == "__main__":
    unittest.main()
