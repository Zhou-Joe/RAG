"""Offline compatibility checks. Run alongside gateway.py with the two Python dependencies."""
import asyncio
import json
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import gateway
import verify


def fixture(n):
    return {"errorCode": 0, "result": {
        "dataInfo": {"width": 1000, "height": 700, "type": "image"},
        "layoutParsingResults": [{"prunedResult": {"parsing_res_list": [
            {"block_label": "doc_title", "block_content": f"REF {710001+n}", "block_bbox": [50, 35, 800, 105]},
            {"block_label": "table", "block_content": "<table>\n<tr><td>Bolt</td></tr>\n</table>",
             "block_bbox": [60, 175, 910, 560]},
            {"block_label": "figure", "block_bbox": [100, 560, 800, 665]},
        ]}}]}}


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.samples = [verify.sample(i) for i in range(2)]
        self.started = asyncio.Event()
        self.requests = 0
        self.failure = 0

        async def layout(request):
            self.requests += 1
            body = await request.json()
            if self.failure:
                return web.Response(status=self.failure)
            self.assertTrue(body["useLayoutDetection"])
            self.assertFalse(body["useDocUnwarping"])
            self.assertFalse(body["returnMarkdownImages"])
            self.assertEqual(body["fileType"], 1)
            index = self.samples.index({"image_base64": body["file"]})
            if index == 0:
                await asyncio.wait_for(self.started.wait(), timeout=2)
                await asyncio.sleep(0.01)
            else:
                self.started.set()
            return web.json_response(fixture(index))

        upstream = web.Application()
        upstream.router.add_post("/layout-parsing", layout)
        server = TestServer(upstream)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.client = TestClient(TestServer(gateway.create_app(str(server.make_url("/")), "fixture")))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {"Authorization": "Bearer fixture"}

    async def post(self, items):
        return await self.client.post("/v1/ocr/batch", headers=self.headers, json={
            "items": items, "prompt_name": gateway.TASK, "max_tokens": 16384})

    async def test_discovery_and_auth(self):
        path = "/v1/ocr/prompts"
        self.assertEqual((await self.client.get(path)).status, 401)
        self.assertEqual((await self.client.post("/v1/ocr/batch")).status, 401)
        result = await (await self.client.get(path, headers=self.headers)).json()
        self.assertEqual(result["prompts"], [gateway.TASK])
        self.assertEqual(result["max_batch_pages"], 2)
        self.assertEqual((await self.post(self.samples * 2)).status, 400)
        self.assertEqual(self.requests, 0)

    async def test_parallel_requests_reassemble_in_input_order(self):
        response = await self.post(self.samples)
        self.assertEqual(response.status, 200)
        result = await response.json()
        for n, item in enumerate(result["results"]):
            verify.check(item, n, n)
            table, image = json.loads(item["markdown"])[1:]
            self.assertEqual(table["bbox"], [60, 250, 910, 800])
            self.assertEqual(image["category"], "image")
            self.assertEqual(image["bbox"], [100, 800, 800, 950])

    async def test_bad_input_isolated_and_upstream_failure_not_a_blank_page(self):
        response = await self.post([{"image_base64": "https://example.invalid/file"}, self.samples[1]])
        items = (await response.json())["results"]
        self.assertEqual([x["status"] for x in items], ["error", "ok"])
        self.assertEqual(self.requests, 1)
        for status, expected in [(429, 429), (503, 502)]:
            self.failure = status
            self.assertEqual((await self.post(self.samples)).status, expected)

    def test_wrong_dimensions_and_malformed_layout_rejected(self):
        with self.assertRaises(ValueError):
            gateway.regions(fixture(0), (700, 1000))
        data = fixture(0)
        page = data["result"]["layoutParsingResults"][0]
        page["prunedResult"]["parsing_res_list"][0]["block_bbox"] = [999, 5, 2, 40]
        with self.assertRaises(ValueError):
            gateway.regions(data, (1000, 700))
        page["prunedResult"]["parsing_res_list"] = []
        self.assertEqual(gateway.regions(data, (1000, 700)), [])
        page["markdown"] = {"text": "missing layout"}
        with self.assertRaises(ValueError):
            gateway.regions(data, (1000, 700))


if __name__ == "__main__":
    unittest.main()
