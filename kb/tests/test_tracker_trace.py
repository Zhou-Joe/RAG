"""The monitor: every tracker extraction keeps its model calls, its tool calls and how it ended, for the page and the queue check."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from kb import trace
from kb.document_search import index_if_missing
from kb.models import Document, KbTracker, KnowledgeBase, SiteConfig, TrackerItem, TrackerRow
from kb.tests.test_personal_services import inference_server
from kb.tracker import run_extraction
from kb.tracker_record_research import returned


class TrackerTraceTests(TestCase):
    def setUp(self):
        trace.clear()
        self.enterContext(override_settings(DATA_DIR=Path(self.enterContext(TemporaryDirectory())), MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.owner = get_user_model().objects.create_user("trace-owner", is_staff=True)
        self.reader = get_user_model().objects.create_user("trace-reader")
        self.kb = KnowledgeBase.objects.create(name="定检库", slug="trace-lib", visibility="individual", created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "设备编号"}])
        self.client.force_login(self.owner)
        self.url = reverse("kb:tracker_trace", args=[self.kb.slug])

    def tearDown(self):
        trace.clear()

    def doc(self, name, body, **kwargs):
        document = Document.objects.create(kb=self.kb, original_name=name, md_content=body, status="completed",
                                           file_type=kwargs.pop("file_type", "pdf"), **kwargs)
        index_if_missing(document.pk, "default")
        return document

    def test_model_call_keeps_the_reply_and_the_run_keeps_the_error(self):
        reply = '{"设备编号":"SDLSPDRTP0003"}'
        with inference_server(reply) as endpoint:
            SiteConfig.objects.create(llm_base_url=endpoint.base + "/v1", llm_model="trace-test")
            self.assertTrue(run_extraction(self.doc("定检报告.pdf", "设备 SDLSPDRTP0003 合格").pk))
        done = self.client.get(self.url).json()["runs"][0]
        self.assertEqual((done["name"], done["error"], done["model_calls"], done["tool_calls"]), ("定检报告.pdf", "", 1, 0))
        self.assertIsNotNone(done["finished"])
        step = done["events"][0]
        self.assertEqual((step["kind"], step["label"], step["finish"], step["reply"]["head"]), ("model", "抽取字段", "stop", reply))
        self.assertEqual(step["tokens"], {})   # the test service reports no usage

        with patch("kb.tracker._llm_invoke", return_value="这句话里没有 JSON"):
            self.assertFalse(run_extraction(self.doc("焊接记录.pdf", "Code P27").pk))
        failed = self.client.get(self.url).json()["runs"][0]
        self.assertEqual((failed["name"], failed["error"], failed["model_calls"]), ("焊接记录.pdf", "输出中没有 JSON 对象", 0))
        self.assertGreaterEqual(failed["seconds"], 0)
        # The queue check behind the door shows the same runs; a reader of the library gets none.
        self.assertEqual(self.client.get("/health/queue/?trace=1").json()["trace"][0]["error"], "输出中没有 JSON 对象")
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_record_research_keeps_each_turn_and_each_tool_call(self):
        item = TrackerItem.objects.create(tracker=self.tracker, name="Pump A")
        self.doc("note.txt", "Code P27", file_type="txt", tracker_item=item)
        TrackerRow.objects.create(tracker=self.tracker, item=item)
        from kb.tracker_reference_config import save
        library = KnowledgeBase.objects.create(name="参考", slug="trace-reference", visibility="individual", created_by=self.owner)
        doc = Document.objects.create(kb=library, original_name="policy.txt", status="completed", md_content="Code P27")
        self.tracker = save(self.tracker, self.owner, {"documents":[str(doc.pk)]})

        def model(system, data, **kwargs):
            if not returned(data):
                return {"calls":[{"source":"D1", "tool":"search", "query":"P27"}]}
            self.assertIn("Code P27", returned(data)[0]["result"]["passages"][0]["text"])
            return {"done":True, "updates":[]}

        with patch("kb.tracker_record_research.invoke", side_effect=model):
            self.assertTrue(run_extraction(Document.objects.get(tracker_item=item).pk))
        steps = self.client.get(self.url).json()["runs"][0]["events"]
        self.assertEqual([s["kind"] for s in steps], ["turn", "tool", "turn", "tool"])
        self.assertEqual((steps[1]["tool"], steps[1]["source"], steps[1]["query"]), ("search", "D1", "P27"))
        self.assertEqual(steps[2]["reply"], [{"tool":"save_record", "updates":[]}])
        self.assertEqual((steps[3]["tool"], steps[3]["found"]), ("save_record", []))

    def test_rows_interrupted_by_a_restart_are_released_at_once(self):
        from datetime import timedelta
        from django.utils import timezone
        from kb.tracker import recover_interrupted_rows
        from kb.tracker_items import resume_ready_items
        item = TrackerItem.objects.create(tracker=self.tracker, name="Pump B")
        self.doc("note.txt", "Code P28", file_type="txt", tracker_item=item)
        grouped = TrackerRow.objects.create(tracker=self.tracker, item=item, status="running")
        single = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("单份.pdf", "x"), status="running")
        fresh = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("新.pdf", "y"), status="running")
        TrackerRow.objects.filter(pk__in=[grouped.pk, single.pk]).update(updated_at=timezone.now() - timedelta(minutes=5))
        with patch("kb.tracker.run_extraction_async") as run:
            recover_interrupted_rows()
            resume_ready_items()
        grouped.refresh_from_db()
        single.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual([grouped.status, single.status, single.error, fresh.status],
                         ["pending", "failed", "进程重启导致抽取中断，请重试", "running"])
        self.assertEqual([call.args[0] for call in run.call_args_list], [grouped.item.documents.first().pk])
        rows = {row["id"]: row["status"] for row in self.client.get("/health/queue/?trace=1").json()["trace_rows"]}
        self.assertEqual((rows[grouped.pk], rows[single.pk], rows[fresh.pk]), ("pending", "failed", "running"))

    def test_tracker_page_keeps_its_style_block_closed_and_its_scripts_loaded(self):
        """监控窗口的样式、对话框和脚本各在其位。样式块不闭合时，浏览器把它后面的脚本全当成样式文字，
        追踪表页面的重试、删除、全选都没了反应。"""
        import re
        import shutil
        import subprocess
        from html.parser import HTMLParser
        page = self.client.get(reverse("kb:tracker", args=[self.kb.slug])).content.decode()
        self.assertEqual(page.count("<style>"), page.count("</style>"))
        tags = []

        class Tags(HTMLParser):
            def handle_starttag(self, tag, attrs):
                tags.append((tag, dict(attrs)))

        Tags().feed(page)
        sources = [attrs.get("src", "") for tag, attrs in tags if tag == "script"]
        for name in ("tracker_record_editor.js", "tracker_live.js", "tracker_review.js"):
            self.assertTrue(any(name in src for src in sources), name)
        history_url = reverse("kb:tracker_history", args=[self.kb.slug])
        self.assertTrue(any(tag == "a" and attrs.get("id") == "trkMonitorBtn" and attrs.get("href") == history_url
                            for tag, attrs in tags))
        history = self.client.get(history_url)
        self.assertContains(history, 'id="trkMonitorRuns"')
        self.assertContains(history, 'id="trkMonitorEvents"')
        self.assertContains(history, "tracker_history.js")
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(history_url).status_code, 403)
        node = shutil.which("node")
        if not node:
            self.skipTest("没有 node，页面脚本不做语法检查")
        with TemporaryDirectory() as folder:
            for number, block in enumerate(re.findall(r"<script>(.*?)</script>", page, flags=re.S)):
                script = Path(folder) / f"block{number}.js"
                script.write_text(block, encoding="utf-8")
                checked = subprocess.run([node, "--check", str(script)], capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_a_row_failed_by_the_model_service_or_the_budget_runs_again_at_startup(self):
        import httpx
        from openai import APIConnectionError
        from kb.tracker import SERVICE_ERROR, recover_interrupted_rows
        from kb.tracker_items import resume_ready_items
        with patch("kb.tracker._llm_invoke", side_effect=APIConnectionError(request=httpx.Request("POST", "http://model/v1"))):
            self.assertFalse(run_extraction(self.doc("单份.pdf", "x").pk))
        single = TrackerRow.objects.get(document__original_name="单份.pdf")
        self.assertTrue(single.error.startswith(SERVICE_ERROR))   # the service's doing, not the document's
        item = TrackerItem.objects.create(tracker=self.tracker, name="Pump C")
        self.doc("note.txt", "Code P29", file_type="txt", tracker_item=item)
        grouped = TrackerRow.objects.create(tracker=self.tracker, item=item, status="failed",
                                            error="Error code: 500 - device wait timed out")
        tight = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("太长.pdf", "z"), status="failed",
                                          error="登记请求超出本次上下文预算，未发送给模型。")
        other = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("另一份.pdf", "y"), status="failed",
                                          error="输出中没有 JSON 对象")
        with patch("kb.tracker.run_extraction_async") as run:
            recover_interrupted_rows()
            resume_ready_items()
        for row in (single, grouped, tight, other):
            row.refresh_from_db()
        self.assertEqual([row.status for row in (single, grouped, tight, other)], ["pending", "pending", "pending", "failed"])
        self.assertEqual((single.error, other.error), ("", "输出中没有 JSON 对象"))
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         [single.document_id, tight.document_id, grouped.item.documents.first().pk])
        self.assertEqual(run.call_args_list[0].args, (single.document_id, self.tracker.pk))

    def test_history_is_scoped_and_polls_only_new_events(self):
        trace.start("抽取字段","target",tracker=self.tracker.pk)
        trace.event("turn",reply=[])
        initial=self.client.get(self.url,{"view":"chat"}).json()
        run=initial["runs"][0]
        self.assertNotIn("events",run)
        query={"view":"chat","run":run["id"],"started":run["started"],"after":1}
        self.assertEqual(self.client.get(self.url,query).json()["events"],[])
        trace.event("tool",tool="list_files")
        trace.finish()
        for _ in range(22):
            trace.start("抽取字段","another library",tracker=self.tracker.pk+1)
            trace.finish()
        new=self.client.get(self.url,query).json()
        self.assertEqual([e["tool"] for e in new["events"]],["list_files"])
        self.assertEqual([r["name"] for r in new["runs"]],["target"])
        self.assertEqual(self.client.get(self.url).json()["runs"][0]["name"],"target")
        self.assertEqual(self.client.get(self.url,{**query,"started":0}).json()["offset"],0)

    def test_cache_usage_distinguishes_missing_from_reported_zero(self):
        from types import SimpleNamespace
        self.assertEqual(trace.token_usage(SimpleNamespace()),{})
        reported=SimpleNamespace(usage_metadata={"input_tokens":600,"input_token_details":{"cache_read":0}})
        self.assertEqual(trace.token_usage(reported),{"prompt_tokens":600,"cached_tokens":0})
        reported.response_metadata={"token_usage":{"prompt_tokens_details":{"cached_tokens":540}}}
        self.assertEqual(trace.token_usage(reported)["cached_tokens"],540)
