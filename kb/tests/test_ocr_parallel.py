"""Exercise actual OCR scheduling and page assembly with an out-of-order API."""
import base64
import io
import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx
from PIL import Image

from kb import ocr_client
from kb.ocr_models import OVIS, PADDLE
from kb.ovisocr import ServiceUnavailable
from kb.tests.test_ocr_client import completion, pdf_bytes


def page_png(document, index, saved, max_side):
    with Image.new("RGB", (100 + index, 100), (index * 10, 0, 0)) as image:
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()


def page_ids(request):
    body = json.loads(request.content)
    if "items" in body:
        images = [item["image_base64"] for item in body["items"]]
    elif "images" in body:
        images = [body["images"][0]["b64"]]
    else:
        images = [body["messages"][0]["content"][0]["image_url"]["url"].split(",")[1]]
    ids = []
    for encoded in images:
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
            ids.append(image.width - 100)
    return ids


def layout(i):
    return json.dumps([
        {"category": "text", "bbox": [i, 100, 930, 210], "content": f"Reference {i}"},
        {"category": "image", "bbox": [0, 300, 900, 900], "content": ""},
    ])


class ParallelOcrTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cfg = {"api_base": "http://parallel.test/v1", "model": OVIS, "api_key": "", "concurrency": 2}
        self.enterContext(patch.object(ocr_client, "_settings", return_value=self.cfg))
        self.enterContext(patch("kb.ovisocr._render_page", side_effect=page_png))
        self.enterContext(patch.object(ocr_client, "_TRANSPORT", httpx.MockTransport(self.handle)))
        self.protocol = "chat"
        self.lock = threading.Lock()
        self.active = self.peak = 0
        self.calls = []

    def handle(self, request):
        if request.url.path == "/tasks":
            return httpx.Response(200, json={"tasks": ["document_structured"]})
        if request.url.path == "/v1/ocr/prompts":
            if self.protocol == "chat":
                return httpx.Response(404)
            return httpx.Response(200, json={"prompts": ["document_structured"], "max_batch_pages": 3})
        ids = page_ids(request)
        with self.lock:
            self.calls.append(ids)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            response = self.before_reply(ids)
            if response is not None:
                return response
            if self.protocol == "chat":
                return httpx.Response(200, json=completion(layout(ids[0])))
            if self.protocol == "native":
                return httpx.Response(200, json={"text": layout(ids[0])})
            return httpx.Response(200, json={"results": [
                {"index": n, "status": "ok", "markdown": layout(i)} for n, i in enumerate(ids)]})
        finally:
            with self.lock:
                self.active -= 1

    def parse(self, pages=5, filename="manual.pdf"):
        source = self.root / filename
        source.write_bytes(pdf_bytes(pages))
        owner = threading.get_ident()
        def progress(message):
            self.assertEqual(threading.get_ident(), owner)
        md, images, blocks = ocr_client.parse_pdf(source, progress)
        self.assertEqual([b["page_idx"] for b in blocks], [i // 2 for i in range(2 * pages)])
        self.assertEqual([b["bbox"][0] for b in blocks[::2]], list(range(pages)))
        self.assertEqual([s for s in md.splitlines() if s.startswith("Reference")],
                         [f"Reference {i}" for i in range(pages)])
        for i, entry in enumerate(blocks[1::2]):
            raw = images[entry["img_path"].split("/")[-1]].split(",", 1)[1]
            with Image.open(io.BytesIO(base64.b64decode(raw))) as crop:
                self.assertAlmostEqual(crop.getpixel((0, 0))[0], i * 10, delta=3)

    def test_busy_first_page_does_not_hold_up_following_pages_or_mix_up_citations(self):
        for self.protocol, model in (("chat", OVIS), ("native", OVIS), ("hosted", OVIS), ("hosted", PADDLE)):
            with self.subTest(protocol=self.protocol, model=model):
                self.cfg.update(model=model, api_base="http://parallel.test" + ("" if self.protocol == "native" else "/v1"))
                self.calls.clear()
                self.peak = 0
                third = threading.Event()
                def reply(ids):
                    if 0 in ids:
                        self.assertTrue(third.wait(5), "A free worker must request page 3 while page 1 is busy")
                    elif 2 in ids:
                        third.set()
                self.before_reply = reply
                self.parse(10)
                self.assertEqual(self.peak, 2)
                self.assertEqual(sorted(i for ids in self.calls for i in ids), list(range(10)))
                self.assertEqual(max(map(len, self.calls)), 3 if model == PADDLE else 1)

    def test_documents_share_the_endpoint_limit(self):
        source = self.root / "shared.pdf"
        source.write_bytes(pdf_bytes(4))
        pair = threading.Barrier(2, timeout=5)
        def reply(ids):
            pair.wait()
        self.before_reply = reply
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(ocr_client.parse_pdf, source) for _ in range(2)]
            for task in tasks:
                self.assertEqual(len(task.result()[2]), 8)
        self.assertEqual(self.peak, 2)

    def test_throttle_retries_only_rejected_pages_and_finishes_in_serial(self):
        pair = threading.Barrier(2, timeout=5)
        attempts = Counter()
        def reply(ids):
            i = ids[0]
            attempts[i] += 1
            if i in (0, 1) and attempts[i] == 1:
                pair.wait()
                if i == 1:
                    return httpx.Response(429)
        self.before_reply = reply
        self.parse()
        self.assertEqual(attempts, Counter([0, 1, 1, 2, 3, 4]))

    def test_persistent_throttling_is_returned_to_the_queue(self):
        def reply(ids):
            return httpx.Response(429, headers={"Retry-After": "30"})
        self.before_reply = reply
        with self.assertRaisesRegex(ServiceUnavailable, "429"):
            self.parse()
        self.assertLessEqual(len(self.calls), 2)
        self.assertEqual(self.active, 0)

    def test_page_retry_does_not_replay_successful_neighbors(self):
        attempts = Counter()
        def reply(ids):
            i = ids[0]
            attempts[i] += 1
            if i == 1 and attempts[i] == 1:
                return httpx.Response(200, json=completion(finish_reason="length"))
        self.before_reply = reply
        self.parse()
        self.assertEqual(attempts, Counter([0, 1, 1, 2, 3, 4]))
