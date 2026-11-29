import base64
import io
import json
import unittest
import importlib.util

if importlib.util.find_spec('fastapi') is None:
    raise unittest.SkipTest('Optional service tests run in .venv-ovisocr, which includes FastAPI')

from fastapi.testclient import TestClient
from PIL import Image

from services.ovisocr.runtime import MODEL_ID, task_prompt
from services.ovisocr.server import build_app


class FakeEngine:
    device = "cpu"
    prompts = {"document_structured": "Return JSON with bbox_{x_min}",
               "plain_ocr": "Read text", "kie_fields": "Keys: {keys_json}"}
    finish_reason = "stop"

    def generate(self, images, prompt, max_tokens):
        self.last = (images[0].size, prompt, max_tokens)
        return {"text": '[{"category":"text","bbox":[0,0,999,999],"content":"TEST 123"}]',
                "finish_reason": self.finish_reason, "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                "elapsed_seconds": 0.1}


class APITests(unittest.TestCase):
    def setUp(self):
        self.engine = FakeEngine()
        self.client = TestClient(build_app(self.engine, "test-key"))
        self.client.headers["Authorization"] = "Bearer test-key"
        buffer = io.BytesIO()
        Image.new("RGB", (400, 200), "white").save(buffer, format="PNG")
        self.b64 = base64.b64encode(buffer.getvalue()).decode()

    def test_tasks_models_auth_and_method(self):
        self.assertEqual(self.client.get("/health").json()["device"], "cpu")
        self.assertEqual(self.client.get("/tasks").json()["count"], 3)
        self.assertEqual(self.client.get("/v1/models").json()["data"][0]["id"], MODEL_ID)
        self.assertEqual(self.client.get("/ocr").status_code, 405)
        self.client.headers.pop("Authorization")
        self.assertEqual(self.client.get("/v1/models").status_code, 401)

    def test_ocr_and_chat_match_the_application_contract(self):
        task = self.client.post("/ocr", json={"task": "document_structured", "images": [{"b64": self.b64}]}).json()
        self.assertEqual(json.loads(task["text"])[0]["content"], "TEST 123")
        self.assertIn("bbox_{x_min}", self.engine.last[1])
        request = {"model": MODEL_ID, "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + self.b64}},
            {"type": "text", "text": "Return structured JSON"}]}], "max_tokens": 123,
            "chat_template_kwargs": {"enable_thinking": False}, "mm_processor_kwargs": {}}
        response = self.client.post("/v1/chat/completions", json=request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], task["text"])
        self.assertEqual(self.engine.last, ((400, 200), "Return structured JSON", 123))
        self.engine.finish_reason = "length"
        self.assertEqual(self.client.post("/v1/chat/completions", json=request).json()["choices"][0]["finish_reason"], "length")
        request["model"] = "wrong-model"
        self.assertEqual(self.client.post("/v1/chat/completions", json=request).status_code, 404)
        request["model"] = MODEL_ID
        request["messages"][0]["content"][0]["image_url"]["url"] = "http://internal.test/image.png"
        self.assertEqual(self.client.post("/v1/chat/completions", json=request).status_code, 422)

    def test_invalid_images_and_task_parameters(self):
        for body in ({"images": []}, {"images": [{"b64": "invalid!"}]},
                     {"images": [{"b64": self.b64}], "task": "unknown"},
                     {"images": [{"b64": self.b64}], "task": "kie_fields"}):
            self.assertEqual(self.client.post("/ocr", json=body).status_code, 422)
        response = self.client.post("/ocr", json={"images": [{"b64": self.b64}], "task": "kie_fields",
                                                  "params": {"keys_json": ["part", "torque"]}})
        self.assertEqual(response.status_code, 200)
        self.assertIn('["part", "torque"]', self.engine.last[1])

    def test_replacement_is_literal_and_crosspage_requires_context(self):
        prompt = task_prompt({"kie_fields": "Keys: {keys_json}; example: {x_min}"},
                             "kie_fields", {"keys_json": "{keys_json}"}, 1)
        self.assertEqual(prompt, "Keys: {keys_json}; example: {x_min}")
        with self.assertRaises(ValueError):
            task_prompt({"crosspage_table": "Merge tables"}, "crosspage_table", {}, 2)
        merged = task_prompt({"crosspage_table": "Merge tables"}, "crosspage_table",
                             {"page_markdowns": ["First table", "Second table"]}, 2)
        self.assertIn("Page 2 Markdown:\nSecond table", merged)


if __name__ == "__main__":
    unittest.main()
