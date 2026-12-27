import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from kb import feed_extraction, tracker
from kb.models import (Document, FeedRecord, FeedReportDelivery, FeedReportPlan, FeedRowExtraction,
                       FeedRun, KbTracker, KnowledgeBase, KnowledgeFeed, TrackerDetail)


class FeedExtractionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("engine", is_staff=True)
        self.client.force_login(self.user)
        self.kb = KnowledgeBase.objects.create(name="设备", slug="engine", category="business", is_folder=True,
                                               created_by=self.user)
        self.feed = KnowledgeFeed.objects.create(kb=self.kb, name=self.kb.name, mode="push",
                                                report_fields=["标题", "数据", "隐藏"], created_by=self.user)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, instruction="提炼关键参数", fields=[
            {"label": "标题"}, {"label": "数据"}, {"label": "隐藏"}, {"label": "摘要"},
            {"label": "部件", "type": "subtable", "auto": True, "fields": []},
        ])
        self.kb.active_fields = ["标题", "数据", "摘要", "部件"]
        self.kb.save()
        self.plan = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.user, enabled=True,
                                                  spec={"digest": {"enabled": True}})
        self.url = reverse("kb:tracker", args=[self.kb.slug])
        self.data = reverse("kb:feed_kb_data", args=[self.kb.slug])

    def collect(self, title, **values):
        run = FeedRun.objects.create(feed=self.feed, status="completed", lease_token="test",
                                     finished_at=timezone.now(), counts={"write_mode": "append"})
        return self.tracker.rows.create(feed=self.feed, feed_run=run, external_id="same", status="done",
                                        values={"标题": title, "数据": 0, "隐藏": "private-field", **values})

    def post(self, action, **fields):
        return self.client.post(self.url, {"action": action, **fields}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def queue(self, action, **fields):
        with patch("kb.feed_extraction.run_async") as worker, self.captureOnCommitCallbacks(execute=True):
            response = self.post(action, **fields)
        self.assertTrue(response.json()["ok"], response.content)
        worker.assert_called_once()
        return worker.call_args.args

    def test_history_and_selection_use_their_own_snapshots_with_digest_still_available(self):
        old = self.collect("old batch", 摘要="旧摘要")
        current = self.collect("new batch")
        ids, stamp, missing = self.queue("backfill")
        self.assertEqual(ids, [old.pk, current.pk])
        self.assertTrue(missing)
        self.assertEqual(self.tracker.rows.filter(status="done").count(), 2)
        self.assertEqual(self.client.get(self.data, {"kind": "progress"}).json()["status_counts"]["processing"], 1)
        history = self.client.get(self.data, {"scope": "history", "status": "processing"}).json()
        self.assertEqual([r["status"] for r in history["rows"]], ["pending", "pending"])
        self.assertContains(self.client.get(self.url, {"manage": 1}), 'data-status="pending"', count=2)
        self.assertEqual(self.post("row_retry", row_id=old.pk).status_code, 409)
        saved = old.updated_at
        with patch("kb.tracker._llm_invoke", side_effect=[
            '{"标题":"伪造","摘要":"忽略","部件":[{"型号":"A"}]}',
            '{"数据":10,"摘要":"新摘要","部件":[{"型号":"B"}]}',
        ]) as llm:
            for pk in ids:
                feed_extraction.extract(pk, stamp, missing)
        self.assertEqual(llm.call_count, 2)
        for call, expected, absent in zip(llm.call_args_list, ["old batch", "new batch"], ["new batch", "old batch"]):
            prompt = call.args[0]
            self.assertIn(expected, prompt)
            self.assertIn("提炼关键参数", prompt)
            self.assertNotIn(absent, prompt)
            self.assertNotIn("private-field", prompt)
        old.refresh_from_db()
        current.refresh_from_db()
        self.assertEqual((old.values["标题"], old.values["摘要"], current.values["摘要"]), ("old batch", "旧摘要", "新摘要"))
        self.assertEqual((current.values["数据"], current.values["隐藏"], old.updated_at), (0, "private-field", saved))
        self.assertEqual(TrackerDetail.objects.filter(row__tracker=self.tracker).count(), 2)
        with patch("kb.feed_extraction.run_async") as worker, self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(self.post("backfill").json()["ok"])
        worker.assert_not_called()
        self.tracker.instruction = "根据新要求重抽"
        self.tracker.save()
        ids, stamp, missing = self.queue("rows_retry", row_ids=json.dumps([current.pk]))
        self.assertEqual(ids, [current.pk])
        self.assertFalse(missing)
        with patch("kb.tracker._llm_invoke", return_value='{"摘要":"修改后","部件":[{"型号":"C"}]}') as llm:
            feed_extraction.extract(current.pk, stamp, missing)
        self.assertIn(self.tracker.instruction, llm.call_args.args[0])
        current.refresh_from_db()
        self.assertEqual(current.values["摘要"], "修改后")
        self.assertEqual(json.loads(current.values["部件"]), [{"型号": "C"}])
        self.assertEqual(FeedRun.objects.count(), 2)
        self.assertFalse(FeedReportDelivery.objects.exists())

    def test_invalid_selection_duplicate_and_read_only_requests_do_not_start_work(self):
        row = self.collect("source")
        extra = self.tracker.rows.create(status="done", values={"标题": "unrelated"})
        for ids in ([row.pk, extra.pk], [row.pk, row.pk]):
            self.assertIn(self.post("rows_retry", row_ids=json.dumps(ids)).status_code, [400, 409])
        self.client.force_login(get_user_model().objects.create_user("reader"))
        self.assertNotContains(self.client.get(reverse("kb:manage_detail", args=[self.kb.slug])), "trkBackfill")
        self.assertEqual(self.post("row_retry", row_id=row.pk).status_code, 403)
        self.assertFalse(FeedRowExtraction.objects.exists())

    def test_only_source_fields_give_actionable_guidance(self):
        self.tracker.fields = self.tracker.fields[:3]
        self.tracker.save()
        row = self.collect("source")
        result = self.post("row_retry", row_id=row.pk)
        self.assertEqual(result.status_code, 409)
        self.assertIn("新增", result.json()["message"])
        self.assertFalse(FeedRowExtraction.objects.exists())

    def test_reference_lookup_is_anchored_to_visible_fields_and_only_selected_sources(self):
        from kb.tracker_record_research import returned
        from kb.tracker_reference_config import save

        reference = KnowledgeBase.objects.create(name="代码表", slug="codes", created_by=self.user)
        table = KbTracker.objects.create(kb=reference, fields=[{"label": "编号"}, {"label": "名称"}], enabled=True)
        table.rows.create(status="done", values={"编号": "P27", "名称": "电机"})
        row = self.collect("P27")
        self.collect("other-snapshot")
        save(self.tracker, self.user, {"trackers": [str(reference.pk)]})
        _, stamp, missing = self.queue("row_retry", row_id=row.pk)
        calls = []

        def model(system, data, **kwargs):
            calls.append(data)
            if len(calls) == 1:
                return {"calls": [{"tool": "query_tracker", "source": "T1", "columns": ["名称"],
                                   "filters": [{"field": "编号", "value": "P27"}]}]}
            return {"done": True, "updates": [{"field": "摘要", "value": "电机"}]}

        with patch("kb.tracker_record_research.invoke", side_effect=model):
            feed_extraction.extract(row.pk, stamp, missing)
        row.refresh_from_db()
        self.assertEqual(row.feed_extraction.status, "done", row.feed_extraction.error)
        self.assertEqual(row.values["摘要"], "电机")
        self.assertEqual(len(calls), 2)
        self.assertIn("P27", str(calls[0]))
        self.assertNotIn("other-snapshot", str(calls))
        self.assertNotIn("private-field", str(calls))
        self.assertIn("电机", str(returned(calls[1])))

    def test_new_upsert_invalidates_an_old_result_without_losing_the_new_source(self):
        from kb.feeds import claim, execute
        from kb.tests.test_feeds import batch

        self.feed.write_mode = "upsert"
        self.feed.save()
        self.kb.active_fields = None
        self.kb.save()
        def publish(content):
            run, _ = claim(self.feed.pk, trigger="push", payload=batch(content))
            return execute(run.pk)
        self.assertEqual(publish("original").status, "completed")
        row = self.tracker.rows.get()
        _, stamp, missing = self.queue("row_retry", row_id=row.pk)
        def overlap(prompt):
            publish("replacement")
            return '{"摘要":"outdated"}'
        with patch("kb.tracker._llm_invoke", side_effect=overlap):
            feed_extraction.extract(row.pk, stamp, missing)
        row.refresh_from_db()
        self.assertEqual(row.values["内容"], "replacement")
        self.assertNotIn("摘要", row.values)
        self.assertFalse(FeedRowExtraction.objects.exists())

    def test_instruction_changed_during_extraction_retries_on_same_feed_snapshot(self):
        row = self.collect("source")
        _, stamp, missing = self.queue("row_retry", row_id=row.pk)

        def respond(prompt):
            if "更新后的要求" in prompt:
                return '{"摘要":"current"}'
            KbTracker.objects.filter(pk=self.tracker.pk).update(instruction="更新后的要求")
            return '{"摘要":"obsolete"}'

        with patch("kb.tracker._llm_invoke", side_effect=respond) as llm:
            feed_extraction.extract(row.pk, stamp, missing)
        self.assertEqual(llm.call_count, 2)
        row.refresh_from_db()
        self.assertEqual(row.status, "done")
        self.assertEqual(row.values["摘要"], "current")
        self.assertEqual(row.values["标题"], "source")
        self.assertEqual(FeedRun.objects.count(), 1)

    def test_failed_and_stale_jobs_preserve_the_snapshot_and_manual_edits(self):
        row = self.collect("source", 摘要="手动")
        self.tracker.rows.filter(pk=row.pk).update(field_sources={"摘要": None})
        for mode in ("failure", "config", "edit", "success"):
            _, stamp, missing = self.queue("row_retry", row_id=row.pk)
            def respond(prompt):
                if mode == "failure":
                    raise ValueError("test failure")
                if mode == "config":
                    self.tracker.instruction += "更新"
                    self.tracker.save()
                if mode == "edit":
                    self.tracker.rows.update(values={**row.values, "数据": 15})
                return '{"摘要":"覆盖","部件":[{"型号":"X"}]}'
            with patch("kb.tracker._llm_invoke", side_effect=respond):
                feed_extraction.extract(row.pk, stamp, missing)
            row.refresh_from_db()
            self.assertEqual(row.status, "done")
            self.assertEqual(row.values["摘要"], "手动")
            if mode != "success":
                self.assertNotIn("部件", row.values)
                failed = self.client.get(self.data, {"status": "failed"}).json()
                self.assertEqual(failed["rows"][0]["status"], "failed")
                self.assertTrue(failed["rows"][0]["error"])
            else:
                self.assertIn("部件", row.values)
                self.assertEqual(row.values["数据"], 15)
                self.assertEqual(self.client.get(self.data, {"status": "failed"}).json()["rows"], [])

    def test_document_feed_retries_existing_rows_and_only_backfills_current_versions(self):
        self.feed.adapter_spec = {"ingest_mode": "documents"}
        self.feed.save()
        self.tracker.fields = [{"label": "摘要"}]
        self.tracker.save()
        child = KnowledgeBase.objects.create(name="child", slug="child", parent=self.kb)
        for title in ("old", "current"):
            doc = Document.objects.create(kb=child, original_name=title + ".md", status="completed",
                                          md_content=title + " publication", file_type="md")
        FeedRecord.objects.create(feed=self.feed, document=doc, external_id="current", kb=child)
        with patch("kb.tracker.run_many_async") as batch:
            self.assertTrue(self.post("backfill").json()["ok"])
        batch.assert_called_once_with([doc.pk], self.tracker.pk)
        with patch("kb.tracker._llm_invoke", return_value='{"摘要":"first"}') as llm:
            tracker.run_extraction(doc.pk, self.tracker.pk)
        self.assertIn("current publication", llm.call_args.args[0])
        row = self.tracker.rows.get()
        self.assertEqual(row.values["摘要"], "first")
        with patch("kb.tracker.run_extraction_async") as single:
            self.assertTrue(self.post("row_retry", row_id=row.pk).json()["ok"])
        with patch("kb.tracker._llm_invoke", return_value='{"摘要":"second"}'):
            tracker.run_extraction(*single.call_args.args)
        row.refresh_from_db()
        self.assertEqual((row.status, row.values["摘要"], row.proposed_values["摘要"]), ("proposed", "first", "second"))
        self.assertFalse(FeedReportDelivery.objects.exists())
