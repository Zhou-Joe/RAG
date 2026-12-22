"""Offline native SDK contract tests. No model downloads or CUDA required."""
import asyncio
import base64
import io
import json
import threading
import unittest
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import gateway
import verify
from native import NativeBatcher
from test_gateway import fixture


def sample(n):
    with Image.new("RGB", (1000, 700), (n, 17, 21)) as image:
        buf = io.BytesIO()
        image.save(buf, format="PNG")
    return {"image_base64": base64.b64encode(buf.getvalue()).decode()}


class FakePipeline:
    def __init__(self):
        self.groups = []
        self.owner = threading.get_ident()
        self.mode = ""
        self.closed = False

    def predict(self, *, input):
        assert threading.get_ident() == self.owner
        out = []
        group = []
        for image in input:
            assert image.shape == (700, 1000, 3)
            b, g, n = image[0, 0].tolist()
            assert (b, g) == (21, 17)
            group.append(n)
            data = fixture(n)["result"]["layoutParsingResults"][0]["prunedResult"]
            data.update(width=999 if self.mode == "size" else 1000, height=700)
            out.append(SimpleNamespace(json={"res": data}))
        self.groups.append(group)
        if self.mode == "missing":
            return out[:-1]
        if self.mode == "extra":
            return out + out[:1]
        if self.mode == "fail":
            raise RuntimeError("private backend message")
        return out

    def close(self):
        assert threading.get_ident() == self.owner
        self.closed = True


class NativeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.healthy = True

        async def health(request):
            self.assertNotIn("Authorization", request.headers)
            return web.Response(status=200 if self.healthy else 503)

        upstream = web.Application()
        upstream.router.add_get("/health", health)
        vlm = TestServer(upstream)
        await vlm.start_server()
        self.addAsyncCleanup(vlm.close)
        self.backend = NativeBatcher(FakePipeline, pages=4, wait_ms=25)
        app = gateway.create_app(str(vlm.make_url("/")), "fixture", native=self.backend)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {"Authorization": "Bearer fixture"}
        self.samples = [sample(i) for i in range(4)]

    async def post(self, items):
        return await self.client.post("/v1/ocr/batch", headers=self.headers, json={
            "items": items, "prompt_name": gateway.TASK, "max_tokens": 16384})

    async def test_pages_from_separate_requests_are_batched_and_routed(self):
        calls = [[2, 0], [3, 1]]
        responses = await asyncio.gather(*(self.post([self.samples[i] for i in ids]) for ids in calls))
        for ids, response in zip(calls, responses):
            self.assertEqual(response.status, 200)
            rows = (await response.json())["results"]
            self.assertEqual(len(rows), 2)
            for index, n in enumerate(ids):
                verify.check(rows[index], index, n)
                blocks = json.loads(rows[index]["markdown"])
                self.assertEqual(blocks[1]["bbox"], [60, 250, 910, 800])
                self.assertEqual(blocks[2]["category"], "image")
        self.assertEqual(len(self.backend.pipeline.groups), 1)
        self.assertCountEqual(self.backend.pipeline.groups[0], range(4))
        await self.client.close()
        self.assertTrue(self.backend.pipeline.closed)

    async def test_bad_png_does_not_shift_page_indices(self):
        malformed = base64.b64decode(self.samples[0]["image_base64"])[:45]
        response = await self.post([{"image_base64": base64.b64encode(malformed).decode()}, self.samples[2]])
        rows = (await response.json())["results"]
        self.assertEqual(rows[0]["status"], "error")
        verify.check(rows[1], 1, 2)
        self.assertEqual(self.backend.pipeline.groups, [[2]])

    async def test_mismatched_or_failed_batch_is_rejected_then_recovers(self):
        for mode in ("missing", "extra", "fail", "size"):
            self.backend.pipeline.mode = mode
            if mode == "size":
                response = await self.post(self.samples[:2])
            else:
                with self.assertLogs("paddle.native", level="ERROR"):
                    response = await self.post(self.samples[:2])
            self.assertEqual(response.status, 502)
            self.assertNotIn("private backend message", await response.text())
        self.backend.pipeline.mode = ""
        self.assertEqual((await self.post(self.samples[:1])).status, 200)

    async def test_readiness_and_auth(self):
        self.assertEqual((await self.client.get("/health/ready")).status, 401)
        for ok, status in ((True, 200), (False, 503)):
            self.healthy = ok
            response = await self.client.get("/health/ready", headers=self.headers)
            self.assertEqual(response.status, status)

    async def test_bounded_batches_and_cancellation(self):
        pngs = [base64.b64decode(s["image_base64"]) for s in self.samples] * 2
        jobs = [asyncio.create_task(self.backend.submit(png)) for png in pngs]
        await asyncio.sleep(0)
        jobs[1].cancel()
        results = await asyncio.gather(*jobs, return_exceptions=True)
        self.assertIsInstance(results[1], asyncio.CancelledError)
        self.assertEqual([len(group) for group in self.backend.pipeline.groups], [3, 4])
        self.assertEqual(results[2]["parsing_res_list"][0]["block_content"], "REF 710003")


if __name__ == "__main__":
    unittest.main()
