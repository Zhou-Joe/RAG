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
from kb.ovisocr import ParseError, ServiceUnavailable, page_content, structured_blocks


def pdf_bytes(pages=2, *, rotate_last=False, size=(200, 300)):
    document = pdfium.PdfDocument.new()
    try:
        for index in range(pages):
            page = document.new_page(*size)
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
        # These protocol fixtures assert sequential adaptive batch sizes and call order.
        # Parallel requests and out-of-order replies are exercised in test_ocr_parallel.
        self.config = {"api_base": "http://ocr.test/v1", "api_key": "api-test-key",
                       "model": "company-ovisocr3", "concurrency": 1}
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
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(404)  # 不是平台托管服务：照旧按 OpenAI 兼容接口走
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

    def chat_sizes(self, finish_reasons):
        """A 600×900 pt page renders 1600×2400 (DPI cap), so a half-size retry is visible."""
        sizes = []
        def handler(request):
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(404)
            data = json.loads(request.content)["messages"][0]["content"][0]["image_url"]["url"]
            with Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1]))) as image:
                sizes.append(image.size)
            return httpx.Response(200, json=completion(finish_reason=finish_reasons[min(len(sizes), len(finish_reasons)) - 1]))
        return *self.parse(handler, pdf_bytes(2, size=(600, 900))), sizes

    def test_truncated_page_is_retried_alone_at_half_size_and_both_pages_are_indexed(self):
        (md, images, blocks), progress, sizes = self.chat_sizes(["stop", "length", "stop"])
        self.assertEqual(sizes, [(1600, 2400), (1600, 2400), (800, 1200)])  # 第 1 页、第 2 页、第 2 页单独重试
        self.assertEqual(md.count("更换后重新检查。"), 2)
        self.assertNotIn("OCR 未完成", md)
        self.assertEqual([b["page_idx"] for b in blocks], [0] * 4 + [1] * 4)
        self.assertIn("第 2 页未完成，单独重试", " ".join(progress))
        self.assertIn("2/2", progress[-1])
        self.assertNotIn("已标注", progress[-1])

    def test_page_still_unusable_after_the_retry_is_marked_and_the_other_pages_are_indexed(self):
        (md, images, blocks), progress, sizes = self.chat_sizes(["stop", "length", "length"])
        self.assertEqual(len(sizes), 3)
        self.assertIn("# 维护手册", md)
        self.assertIn("更换后重新检查。", md)
        marked = next(b for b in blocks if b.get("ocr_failed"))
        self.assertEqual(marked["page_idx"], 1)
        self.assertTrue(marked["text"].startswith("**本页 OCR 未完成"))
        self.assertIn("output truncated", marked["ocr_error"])
        self.assertEqual(marked["text"], md.split("\n\n")[-1])
        self.assertIn("See page 2 of the original", md)
        self.assertIn("1/2", progress[-1])
        self.assertIn("第 2 页未完成，已标注", progress[-1])
        self.assertEqual(len(images), 1)  # only the complete page has a figure

    def test_document_whose_every_page_is_unusable_fails(self):
        with self.assertRaisesRegex(ParseError, "None of the 2 pages could be parsed.*truncated"):
            self.chat_sizes(["length"])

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
            self.assertEqual(request.url.path, "/ocr")
            body = json.loads(request.content)
            self.assertEqual(body["task"], "document_structured")
            self.assertEqual(base64.b64decode(body["images"][0]["b64"]), png)
            return httpx.Response(200, json={"text": json.dumps(regions())})

        with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
            self.assertEqual(ocr_client.page_regions(png)[0]["bbox"], regions()[0]["bbox"])
        self.assertEqual(paths, ["/tasks", "/ocr"])

    def test_layout_task_is_chosen_page_by_page_when_the_service_offers_both(self):
        """两种任务都有时用版面任务：只有它给出每个版面块的位置和类型，插图才会被截出来嵌进正文。"""
        self.config["api_base"] = "http://ocr.test"
        calls = []
        def handler(request):
            calls.append(request.url.path)
            if request.url.path == "/tasks":
                return httpx.Response(200, json={"tasks": ["document_structured", "document_markdown"]})
            self.assertEqual(request.url.path, "/ocr")
            body = json.loads(request.content)
            self.assertEqual((body["task"], len(body["images"])), ("document_structured", 1))
            return httpx.Response(200, json={"text": json.dumps(regions())})
        (md, images, blocks), progress = self.parse(handler, pdf_bytes(3))
        self.assertEqual(calls, ["/tasks"] + ["/ocr"] * 3)
        self.assertIn("正在解析第 1/3 页", " ".join(progress))
        self.assertNotIn("批量解析", " ".join(progress))
        self.assertIn("# 维护手册", md)
        self.assertIn("25 Nm", blocks[1]["table_body"])
        self.assertEqual(blocks[2]["bbox"], [100, 500, 800, 800])
        self.assertIn(blocks[2]["img_path"].split("/")[1], images)

    def test_markdown_batches_keep_page_order_tables_and_figure_coordinates(self):
        """服务没有版面任务时照旧走 Markdown 任务，按 8 页一批。"""
        self.config["api_base"] = "http://ocr.test"
        sizes = []
        def handler(request):
            if request.url.path == "/tasks":
                return httpx.Response(200, json={"tasks": ["document_markdown"]})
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

    def test_service_faults_fail_the_document_without_retrying_pages(self):
        """应答对不上页数、任务不符、鉴权或服务端错误：说不清哪一页有问题，整份失败，也不拆成单页重试。"""
        self.config["api_base"] = "http://ocr.test"
        for status, reply in ((200, {"texts": ["partial"]}), (401, {}), (500, {}),
                              (200, {"texts": ["a", "b"], "task": "document_structured"})):
            calls = []
            def handler(request):
                if request.url.path == "/tasks":
                    return httpx.Response(200, json={"tasks": ["document_markdown"]})
                calls.append(request.url.path)
                return httpx.Response(status, json=reply)
            with self.subTest(status=status, reply=reply), self.assertRaisesRegex(ParseError, "Pages 1-2/2"):
                self.parse(handler)
            self.assertEqual(calls, ["/ocr_batch"])

    def test_native_page_without_a_finished_result_is_retried_alone(self):
        self.config["api_base"] = "http://ocr.test"
        # A cut-off page and a page without any text both count as not finished: both are re-rendered at half size.
        for reply in ({"texts": ["First page", "Cut off"], "finish_reasons": ["stop", "length"]},
                      {"texts": ["First page", None]}):
            batches, sizes = [], []
            def handler(request):
                if request.url.path == "/tasks":
                    return httpx.Response(200, json={"tasks": ["document_markdown"]})
                self.assertEqual(request.url.path, "/ocr_batch")
                pages = json.loads(request.content)["pages"]
                batches.append(len(pages))
                for page in pages:
                    with Image.open(io.BytesIO(base64.b64decode(page["b64"], validate=True))) as image:
                        sizes.append(image.size)
                if len(pages) == 2:
                    return httpx.Response(200, json=reply)
                return httpx.Response(200, json={"texts": ["# Second page\n\nRecovered alone."]})
            with self.subTest(reply=reply):
                (md, _, _), progress = self.parse(handler, pdf_bytes(2, size=(600, 900)))
            self.assertEqual(batches, [2, 1])
            self.assertEqual(sizes, [(1600, 2400), (1600, 2400), (800, 1200)])
            self.assertIn("First page", md)
            self.assertIn("Recovered alone", md)
            self.assertNotIn("OCR 未完成", md)
            self.assertIn("2/2", progress[-1])

    def test_http_errors_report_status(self):
        for status in (401, 404, 429, 500):
            with self.subTest(status=status), self.assertRaisesRegex(ParseError, f"HTTP {status}"):
                self.parse(lambda request: httpx.Response(status, json={"error": "failure"}))

    def test_service_faults_are_told_apart_from_bad_requests(self):
        """服务端的故障（5xx、限流、断连）是服务的问题：类型单独标出，文件留在队列里等服务恢复。
        4xx 是请求或配置的问题，照旧让文档失败。"""
        for status in (429, 500, 502, 503):
            with self.subTest(status=status), self.assertRaises(ServiceUnavailable):
                self.parse(lambda request: httpx.Response(status, json={"error": "failure"}))
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status), self.assertRaises(ParseError) as caught:
                self.parse(lambda request: httpx.Response(status, json={"error": "failure"}))
            self.assertNotIsInstance(caught.exception, ServiceUnavailable)

    def test_network_failure_is_actionable(self):
        def handler(request):
            raise httpx.ConnectError("connection refused", request=request)
        with self.assertRaises(ServiceUnavailable) as caught:   # the page prefix must not hide the type
            self.parse(handler)
        self.assertRegex(str(caught.exception), r"^Page 1/2: Cannot connect")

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
                if request.url.path == "/v1/ocr/prompts":
                    return httpx.Response(404)
                if request.url.path == "/v1/chat/completions":  # 路由在，只是不接受 GET
                    return httpx.Response(405)
                self.assertEqual(request.url.path, "/v1/models")
                self.assertEqual(request.headers["authorization"], "Bearer api-test-key")
                return httpx.Response(200, json={"data": [{"id": model} for model in models]})
            with self.subTest(models=models), patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
                result = ocr_client.probe()
                self.assertEqual(result["ok"], expected)
                self.assertEqual(result["model"], "company-ovisocr3")

    def test_probe_does_not_call_a_models_only_server_ready(self):
        """/v1/models 有响应不等于能解析：没有 chat/completions 时每份 PDF 都在第 1 页 404，
        这正是平台托管服务接入时「测试 OK、上传全失败」的原因，测试要如实报「待确认」。"""
        def handler(request):
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "company-ovisocr3"}]})
            return httpx.Response(404)
        with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
            result = ocr_client.probe()
        self.assertIsNone(result["ok"])
        self.assertIn("chat/completions", result["detail"])

    def test_hosted_service_is_detected_by_its_prompt_list_not_by_models(self):
        prompts = ["plain_ocr", "document_markdown", "document_structured"]
        for base, expected_paths in (("http://ocr.test/v1", ["/v1/ocr/prompts"]),
                                     ("http://ocr.test:8000", ["/tasks", "/v1/ocr/prompts"])):
            paths = []
            def handler(request):
                paths.append(request.url.path)
                self.assertEqual(request.extensions["timeout"]["read"], 30)
                if request.url.path == "/tasks":
                    return httpx.Response(404)
                self.assertEqual(request.url.path, "/v1/ocr/prompts")
                return httpx.Response(200, json={"prompts": prompts, "default": "document_markdown",
                                                 "max_batch_pages": 5})
            self.config["api_base"] = base
            with self.subTest(base=base), patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
                result = ocr_client.probe()
            self.assertEqual(result["ok"], True, result)
            self.assertIn("每次最多 5 页", result["detail"])
            self.assertEqual(paths, expected_paths)

    def test_hosted_batch_api_limits_batches_to_the_service_maximum(self):
        """托管服务只有 Markdown 任务时照旧成批；有版面任务时见下一条。"""
        self.config["api_base"] = "http://ocr.test:8000/v1"
        batches = []
        def handler(request):
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(200, json={"prompts": ["document_markdown"], "max_batch_pages": 5})
            self.assertEqual(request.url.path, "/v1/ocr/batch")
            self.assertEqual(request.headers["authorization"], "Bearer api-test-key")
            body = json.loads(request.content)
            self.assertEqual((body["prompt_name"], body["max_tokens"]), ("document_markdown", 16384))
            self.assertNotIn("model", body)  # 这种服务按任务名工作，不认模型名
            decoded = []
            for item in body["items"]:
                self.assertEqual(list(item), ["image_base64"])
                decoded.append(base64.b64decode(item["image_base64"], validate=True))
            start = sum(len(batch) for batch in batches)
            batches.append(decoded)
            results = []
            for index, png in enumerate(decoded, start):
                with Image.open(io.BytesIO(png)) as image:
                    self.assertGreater(image.width, 0)
                results.append({"index": index, "source": f"item{index - start}", "status": "ok",
                                "markdown": f"# Hosted page {index + 1}\n\nEvidence {index + 1}.", "truncated": False})
            return httpx.Response(200, json={"pages_total": len(results), "pages_ok": len(results),
                                             "prompt_name": "document_markdown", "results": results})
        (md, _, blocks), progress = self.parse(handler, pdf_bytes(12, rotate_last=True))
        self.assertEqual([len(batch) for batch in batches], [1, 5, 5, 1])  # 先发一页量速度，再按服务上限
        self.assertIn("正在解析第 1/12 页", " ".join(progress))
        self.assertIn("批量解析第 7–11/12 页", " ".join(progress))
        self.assertEqual(md.count("Evidence"), 12)
        self.assertEqual([b["page_idx"] for b in blocks], [n // 2 for n in range(24)])
        self.assertEqual([b["text"] for b in blocks if b["text"].startswith("#")],
                         [f"# Hosted page {n}" for n in range(1, 13)])

    def test_hosted_batches_shrink_to_the_time_budget_on_dense_documents(self):
        """一页密集内容要跑一分多钟，页在批次里是串行识别的：按服务上限 5 页一批会顶到 600 s 读取
        超时，整份文档以「无法连接」失败且重试也一样。先发一页量速度，再按 240 s 预算定量。"""
        self.config["api_base"] = "http://ocr.test/v1"
        clock = [0.0]
        batches = []
        def handler(request):
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(200, json={"prompts": ["document_markdown"], "max_batch_pages": 5})
            items = json.loads(request.content)["items"]
            batches.append((len(items), clock[0]))
            clock[0] += 70 * len(items)
            return httpx.Response(200, json={"results": [
                {"status": "ok", "markdown": f"Page {i}", "truncated": False} for i, _ in enumerate(items)]})
        with patch("kb.ovisocr.monotonic", side_effect=lambda: clock[0]):
            (md, _, _), _ = self.parse(handler, pdf_bytes(8))
        self.assertEqual(md.count("Page"), 8)
        self.assertEqual([size for size, _ in batches], [1, 3, 3, 1])
        self.assertTrue(all(batches[n + 1][1] - batches[n][1] <= 240 for n in range(len(batches) - 1)))

    def test_hosted_batch_without_a_stated_maximum_sends_one_page_at_a_time(self):
        self.config["api_base"] = "http://ocr.test/v1"
        sizes = []
        def handler(request):
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(200, json={"prompts": ["document_markdown"]})
            body = json.loads(request.content)
            sizes.append(len(body["items"]))
            return httpx.Response(200, json={"results": [
                {"status": "ok", "markdown": f"Page {i}", "truncated": False} for i, _ in enumerate(body["items"])]})
        self.parse(handler, pdf_bytes(3))
        self.assertEqual(sizes, [1, 1, 1])

    def test_hosted_reply_that_does_not_account_for_every_page_fails_the_document(self):
        self.config["api_base"] = "http://ocr.test/v1"
        good = {"status": "ok", "markdown": "text", "truncated": False}
        for results in ([good] * 4, "not a list", [good, "not a page"]):
            calls = []
            def handler(request):
                if request.url.path == "/v1/ocr/prompts":
                    return httpx.Response(200, json={"prompts": ["document_markdown"], "max_batch_pages": 5})
                calls.append(request)
                return httpx.Response(200, json={"results": results})
            with self.subTest(results=results), self.assertRaisesRegex(ParseError, "Page 1/2"):
                self.parse(handler)
            self.assertEqual(len(calls), 1)  # 服务级错误：不拆成单页重试

    def test_hosted_unusable_page_is_retried_alone_and_marked_when_it_stays_unusable(self):
        """托管服务自己标出截断（单页输出上限）或失败的页：这一页单独重试，截断的页用一半分辨率；
        还不行就在正文里标注，其余页照常入库。4 页的批次是 1 + 3，第 3 页有问题。"""
        self.config["api_base"] = "http://ocr.test/v1"
        page = lambda text, **flags: {"status": "ok", "markdown": text, "truncated": False, **flags}
        failed = {"status": "error", "markdown": None, "truncated": False, "error": "CUDA out of memory"}
        for first, retry, retry_size, reason in (
                (page("text", truncated=True), page("Recovered"), (800, 1200), None),
                (page("text", truncated=True), page("text", truncated=True), (800, 1200), "truncated"),
                (failed, failed, (1600, 2400), "CUDA out of memory"),
                (page(7), page("Recovered"), (1600, 2400), None)):
            batches, sizes, singles = [], [], []
            def handler(request):
                if request.url.path == "/v1/ocr/prompts":
                    return httpx.Response(200, json={"prompts": ["document_markdown"], "max_batch_pages": 5})
                items = json.loads(request.content)["items"]
                batches.append(len(items))
                for item in items:
                    with Image.open(io.BytesIO(base64.b64decode(item["image_base64"], validate=True))) as image:
                        sizes.append(image.size)
                if len(items) == 3:
                    return httpx.Response(200, json={"results": [page("Page 2"), first, page("Page 4")]})
                singles.append(1)  # 先是第 1 页，然后是第 3 页的重试
                return httpx.Response(200, json={"results": [page("Page 1")] if len(singles) == 1 else [retry]})
            with self.subTest(first=first):
                (md, _, blocks), progress = self.parse(handler, pdf_bytes(4, size=(600, 900)))
            self.assertEqual(batches, [1, 3, 1])
            self.assertEqual(sizes, [(1600, 2400)] * 4 + [retry_size])
            for text in ("Page 1", "Page 2", "Page 4"):
                self.assertIn(text, md)
            if reason is None:
                self.assertIn("Recovered", md)
                self.assertNotIn("OCR 未完成", md)
                self.assertFalse(any(b.get("ocr_failed") for b in blocks))
                self.assertEqual(progress[-1], "OvisOCR3：已解析 4/4 页")
            else:
                self.assertNotIn("Recovered", md)
                marked = [b for b in blocks if b.get("ocr_failed")]
                self.assertEqual([(b["page_idx"], b["type"]) for b in marked], [(2, "text")])
                self.assertIn(reason, marked[0]["ocr_error"])
                self.assertIn("本页 OCR 未完成", md)
                self.assertIn("第 3 页", md)
                self.assertIn("3/4", progress[-1])
                self.assertIn("第 3 页未完成，已标注", progress[-1])

    def test_hosted_service_with_both_tasks_recognizes_each_page_with_the_layout_task(self):
        """线上托管服务两种任务都有：每份 PDF 改用版面任务，一页一请求（成批并不更快，单页还能用满超时）。
        插图来自版面块，不再指望模型自己写裁剪框。"""
        self.config["api_base"] = "http://ocr.test:8000/v1"
        requests = []
        def handler(request):
            if request.url.path == "/tasks":
                return httpx.Response(404)
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(200, json={"prompts": ["document_markdown", "document_structured"],
                                                 "max_batch_pages": 5})
            self.assertEqual(request.url.path, "/v1/ocr/batch")
            body = json.loads(request.content)
            requests.append((body["prompt_name"], len(body["items"])))
            return httpx.Response(200, json={"results": [
                {"status": "ok", "markdown": json.dumps(regions()), "truncated": False}]})
        (md, images, blocks), progress = self.parse(handler, pdf_bytes(3))
        self.assertEqual(requests, [("document_structured", 1)] * 3)
        self.assertIn("正在解析第 2/3 页", " ".join(progress))
        self.assertNotIn("批量解析", " ".join(progress))
        self.assertIn("# 维护手册", md)
        self.assertEqual(md.count("更换后重新检查。"), 3)
        self.assertEqual([b["page_idx"] for b in blocks], [0] * 4 + [1] * 4 + [2] * 4)
        self.assertEqual(blocks[2]["bbox"], [100, 500, 800, 800])
        self.assertEqual(len(images), 1)  # Identical figures share a content hash.
        self.assertIn(blocks[2]["img_path"].split("/")[1], images)

    def test_hosted_structured_only_service_parses_each_page_through_the_batch_route(self):
        self.config["api_base"] = "http://ocr.test/v1"
        paths = []
        def handler(request):
            paths.append(request.url.path)
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(200, json={"prompts": ["document_structured"]})
            body = json.loads(request.content)
            self.assertEqual((body["prompt_name"], len(body["items"])), ("document_structured", 1))
            return httpx.Response(200, json={"results": [
                {"status": "ok", "markdown": json.dumps(regions()), "truncated": False}]})
        (_, images, blocks), _ = self.parse(handler)
        self.assertEqual(paths, ["/v1/ocr/prompts", "/v1/ocr/batch", "/v1/ocr/batch"])
        self.assertEqual(blocks[2]["bbox"], [100, 500, 800, 800])
        self.assertIn(blocks[2]["img_path"].split("/")[1], images)

    def test_hosted_click_time_coordinates_use_the_structured_prompt(self):
        self.config["api_base"] = "http://ocr.test/v1"
        def handler(request):
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(200, json={"prompts": ["document_markdown", "document_structured"],
                                                 "max_batch_pages": 5})
            self.assertEqual(json.loads(request.content)["prompt_name"], "document_structured")
            return httpx.Response(200, json={"results": [
                {"status": "ok", "markdown": json.dumps(regions()), "truncated": False}]})
        with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
            self.assertEqual(ocr_client.page_regions(b"png")[0]["category"], "doc_title")

    def test_service_without_the_structured_prompt_declines_click_time_coordinates(self):
        self.config["api_base"] = "http://ocr.test/v1"
        def handler(request):
            if request.url.path == "/v1/ocr/prompts":
                return httpx.Response(200, json={"prompts": ["document_markdown"], "max_batch_pages": 5})
            self.fail("The service cannot answer a document_structured request")
        with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
            self.assertEqual(ocr_client.page_regions(b"png"), [])

    def test_prompts_without_a_document_task_are_reported_instead_of_falling_through_to_chat(self):
        """有 prompts 清单但没有文档任务：直接报错，别让它掉进 chat/completions 然后 404。"""
        self.config["api_base"] = "http://ocr.test/v1"
        def handler(request):
            self.assertEqual(request.url.path, "/v1/ocr/prompts")
            return httpx.Response(200, json={"prompts": ["plain_ocr"]})
        with patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(handler)):
            self.assertFalse(ocr_client.probe()["ok"])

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
