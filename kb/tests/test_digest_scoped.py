"""Regression coverage for cross-library design, bounded joins and row repairs."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from kb import digest_design as design, digest_libraries as engine, feed_reports, report_documents
from kb.models import DigestDesignDraft, Document, KbTracker, KnowledgeBase
from kb.tests.test_digest_design import proposal, answer


class ScopedDigestTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("designer")
        self.libs = [
            KnowledgeBase.objects.create(
                slug=key, name=key, created_by=self.owner, visibility="individual", category="business"
            )
            for key in ("projects", "invoices")
        ]
        self.ids = [str(k.pk) for k in self.libs]
        self.rules = {
            self.ids[0]: {"columns": ["项目编号", "名称"], "join_key": "项目编号", "window": "all"},
            self.ids[1]: {
                "columns": ["项目编号", "金额"],
                "join_key": "项目编号",
                "window": "added",
                "days": 7,
                "driver": True,
                "batch_by_key": True,
            },
        }
        self.draft = DigestDesignDraft.objects.create(owner=self.owner)

    def tables(self):
        return [
            KbTracker.objects.create(
                kb=k,
                enabled=True,
                fields=[{"label": label} for label in ("项目编号", "名称", "金额", "日期", "已批", "详情")],
            )
            for k in self.libs
        ]

    def plan(self, **kwargs):
        return engine.create_plan(
            self.owner,
            self.libs,
            "test",
            "按项目编号关联发票",
            ["项目编号", "金额"],
            7,
            "0 8 * * *",
            "Asia/Shanghai",
            **kwargs,
        )

    def test_complete_pairwise_discovery_and_visible_subtable_paths(self):
        more = KnowledgeBase.objects.create(slug="suppliers", name="suppliers", created_by=self.owner)
        for lib, labels in zip(
            [*self.libs, more],
            [[f"列{i}" for i in range(80)] + ["项目编号"], ["项目编号", "供应商"], ["供应商"]],
        ):
            KbTracker.objects.create(kb=lib, enabled=True, fields=[{"label": x} for x in labels])
        metadata = design.source_metadata(self.owner, self.libs, {})

        def call(name, **args):
            return design._read_tool({"tool": name, **args}, metadata, [], design.Progress())

        self.assertIn("项目编号", call("compare_source_fields")["shared_fields"])
        wrapped = json.dumps({"source": self.ids[0], "page": "2"})
        self.assertEqual(call("read_source_fields", arguments=wrapped)["fields"], ["项目编号"])
        with self.assertRaisesMessage(ValueError, "冲突"):
            call("read_source_fields", source=self.ids[1], arguments=wrapped)
        self.assertEqual(call("read_source_fields", source=self.ids[0], page="2")["fields"], ["项目编号"])
        metadata += design.source_metadata(self.owner, [more], {})
        metadata[-1]["subtables"] = {"明细": ["项目编号"]}
        pairs = call("compare_source_fields")["candidates"]
        self.assertIn("明细.项目编号", {pair["right_field"] for pair in pairs})
        self.assertIn("供应商", {pair["left_field"] for pair in pairs})
        self.libs[0].active_fields = ["列1"]
        metadata = design.source_metadata(self.owner, self.libs, {})
        self.assertEqual(call("compare_source_fields")["shared_fields"], [])

    def test_independent_corrections_normalize_and_persist_user_settings(self):
        self.tables()
        replies = [
            ({"tool": "preview_schedule", "cron": False}, "fake"),
            (
                {"tool": "preview_schedule", "arguments": {"cron": "0 8 * * *", "zone": "Asia/Shanghai"}},
                "fake",
            ),
        ]
        sequence = [(json.dumps(obj), model) for obj, model in replies]
        sequence += [
            answer(proposal(days="wrong")),
            answer(
                proposal(days="7", totals_only="false", source_rules=self.rules, required_fields=["项目"])
            ),
        ]
        with patch("kb.digest_design.infer_digest", side_effect=sequence) as model:
            design.talk(self.draft, 0, self.ids, "按项目编号关联发票")
        self.assertEqual(model.call_count, 4)
        saved = design.apply(self.draft, 1)
        self.assertEqual(saved.spec["source_rules"], self.rules)
        self.assertEqual(design.active_proposal(saved)["required_fields"], ["项目"])
        self.assertEqual(saved.spec["days"], 7)
        self.assertIs(saved.spec["totals_only"], False)

    def test_key_stats_exclude_hidden_fields_and_never_send_sample_values(self):
        a, b = self.tables()
        for t, ids in ((a, ["A-1", "A-2", None]), (b, ["A-1", "A-1"])):
            for value in ids:
                t.rows.create(status="done", values={"项目编号": value})
        meta = design.source_metadata(self.owner, self.libs, {})
        request = {
            "tool": "check_join",
            "left": self.ids[0],
            "right": self.ids[1],
            "left_field": "项目编号",
            "right_field": "项目编号",
        }
        counts = design._read_tool(request, meta, [], design.Progress(), user=self.owner)
        self.assertEqual(
            (counts["unmatched"], counts["multi_match"], counts["right"]["duplicate_keys"]), (2, 1, 1)
        )
        self.assertNotIn("A-1", str(counts))
        self.libs[0].active_fields = ["名称"]
        self.libs[0].save()
        with self.assertRaises(ValueError):
            design._read_tool(request, meta, [], design.Progress(), user=self.owner)

    def test_projection_and_independent_windows_before_capacity_and_manifest_check(self):
        a, b = self.tables()
        for n in range(15):
            for t in (a, b):
                t.rows.create(
                    status="done",
                    values={"项目编号": f"{n:03d}", "金额": n, "名称": f"p{n}", "详情": "甲" * 2000},
                )
        old = timezone.now() - timedelta(days=90)
        a.rows.create(status="done", values={"项目编号": "1", "名称": "unrelated"})
        a.rows.update(created_at=old)
        past = b.rows.create(status="done", values={"项目编号": "001", "金额": 999})
        b.rows.filter(pk=past.pk).update(created_at=old)
        plan = self.plan(source_rules=self.rules)
        with patch("kb.digest_libraries.infer_digest", return_value=('{"rows":[]}', "fake")) as model:
            result = feed_reports.send(plan)
        self.assertEqual(result.status, "skipped", result.error)
        payload = json.loads(model.call_args.args[0][-1]["content"])
        self.assertEqual([x["count"] for x in payload["sources"]], [15, 15])
        self.assertNotIn("详情", str(payload))
        self.assertNotIn("unrelated", str(payload))
        self.assertEqual(payload["sources"][0]["rows"][0][1], "000")
        self.assertEqual(result.digest["join_stats"][0]["unmatched"], 0)

    def test_manual_scalar_filters_preserve_leading_zeros_and_distinguish_booleans(self):
        a, _ = self.tables()
        for code, approved in (("001", True), ("1", True), ("001", 1), ("001", False)):
            a.rows.create(status="done", values={"项目编号": code, "已批": approved, "金额": 0})
        rule = {"columns": ["项目编号"], "filters": {"项目编号": "001", "已批": "true", "金额": "0"}}
        plan = self.plan(source_rules={self.ids[0]: rule})
        block = engine._snapshot(plan, timezone.now())[0][0]
        self.assertEqual(block["count"], 1)
        self.assertEqual(block["rows"][0][1], "001")

    def test_date_filter_and_stats_follow_driver_records(self):
        a, b = self.tables()
        day = timezone.localtime().date().isoformat()
        for key in ["K", "K", "U"]:
            a.rows.create(status="done", values={"项目编号": key, "名称": "P"})
        for key, when, approved in [
            ("K", day, True),
            ("M", day, True),
            ("K", day, False),
            ("U", "2020-01-01", True),
        ]:
            b.rows.create(status="done", values={"项目编号": key, "金额": 0, "已批": approved, "日期": when})
        self.rules[self.ids[1]].update(window="date", date_field="日期", filters={"已批": True})
        plan = self.plan(source_rules=self.rules)
        blocks = engine._snapshot(plan, timezone.now())[0]
        self.assertEqual([block["count"] for block in blocks], [2, 2])
        self.assertEqual(
            blocks[0]["join_stats"], {"driver_rows": 2, "unmatched": 1, "multi_match": 1, "match_rate": 0.5}
        )
        self.assertTrue(blocks[1]["rows"][0][-1])

    def test_access_loss_cannot_widen_projected_columns(self):
        self.tables()
        plan = self.plan(source_rules=self.rules)
        self.libs[0].active_fields = ["项目编号"]
        self.libs[0].save()
        with self.assertRaisesRegex(ValueError, "不可用"):
            engine._snapshot(plan, timezone.now())

    def test_manual_scope_roundtrip_including_history_and_preview_counts(self):
        a, b = self.tables()
        b.rows.create(status="done", values={"项目编号": "missing", "金额": 15})
        self.client.force_login(self.owner)
        schema = self.client.get(
            reverse("kb:digest_design_documents"), {"library": self.ids[0], "schema": "1"}
        )
        self.assertIn("项目编号", schema.json()["fields"])
        url = reverse("kb:digest_design_draft", args=[self.draft.pk])
        data = {
            **proposal(),
            "action": "manual",
            "revision": 0,
            "token": str(self.draft.pk),
            "libraries": self.ids,
            "fields": "项目编号,金额",
            "required_fields": "项目编号",
            "frequency": "* * *",
            "clock": "08:00",
        }
        for key, rule in self.rules.items():
            for name, value in rule.items():
                data[f"source_{key}_{name}"] = "\n".join(value) if isinstance(value, list) else value
        self.assertRedirects(self.client.post(url, data), url)
        response = self.client.get(url)
        self.assertEqual(response.context["source_rules"], self.rules)
        self.assertContains(response, "驱动表")
        with patch("kb.digest_libraries.infer_digest", return_value=('{"rows":[]}', "fake")):
            self.assertContains(self.client.post(url, {"action": "preview", "revision": 1}), "未匹配 1 行")
            saved = design.apply(self.draft, 1)
            feed_reports.send(saved)
        self.assertContains(
            self.client.get(reverse("kb:digest_library_plan", args=[saved.pk])), "未匹配 1 行"
        )

    def test_saved_design_compares_bounded_join_samples_without_sending_cells(self):
        master, events = self.tables()
        for key in ("001", "002", "003", "004"):
            events.rows.create(status="done", values={"项目编号": key})
        for key in ("001", "001", "004", "private-key"):
            master.rows.create(status="done", values={"项目编号": key})
        self.client.force_login(self.owner)
        url = reverse("kb:digest_design_draft", args=[self.draft.pk])
        data = {
            **proposal(),
            "action": "manual",
            "revision": 0,
            "token": str(self.draft.pk),
            "libraries": self.ids,
            "fields": "项目编号,金额",
            "frequency": "* * *",
            "clock": "08:00",
        }
        for key, rule in self.rules.items():
            for name, value in rule.items():
                data[f"source_{key}_{name}"] = "\n".join(value) if isinstance(value, list) else value
        with patch("kb.digest_libraries.infer_digest") as model:
            self.assertRedirects(self.client.post(url, data), url)
            self.draft.refresh_from_db()
            probe = self.draft.turns[-1]["join_probe"]
            counts = probe["results"][self.ids[0]]
            self.assertEqual((counts["driver_rows"], counts["unmatched"], counts["multi_match"]), (3, 2, 1))
            self.assertNotIn("private-key", str(probe))
            self.assertNotIn("001", str(counts))
            master.rows.create(status="done", values={"项目编号": "002"})
            self.assertRedirects(self.client.post(url, {**data, "revision": 1}), url)
            model.assert_not_called()
        response = self.client.get(url)
        self.assertContains(response, "上次方案试算")
        self.assertContains(response, "未匹配 2 行")
        self.assertContains(response, "未匹配 1 行")
        self.assertNotContains(response, "private-key")

    def test_subtable_projection_has_only_selected_children(self):
        a, b = self.tables()
        a.fields += [
            {
                "label": "材料",
                "type": "subtable",
                "fields": [{"label": "品名", "type": "text"}, {"label": "备注", "type": "text"}],
            }
        ]
        a.save()
        a.rows.create(
            status="done",
            values={"项目编号": "A", "材料": json.dumps([{"品名": "螺栓", "备注": "无关内容"}])},
        )
        plan = self.plan(source_rules={self.ids[0]: {"columns": ["材料.品名"]}})
        block = engine._snapshot(plan, timezone.now())[0][0]
        self.assertEqual(block["subtables"]["材料"]["columns"], ["品名"])
        self.assertEqual(block["rows"][0][1], [["螺栓"]])

    def test_batches_keep_whole_keys_and_verify_input_counts_before_commit(self):
        a, b = self.tables()
        for n in range(60):
            a.rows.create(status="done", values={"项目编号": str(n), "名称": "中" * 1100})
            for value in (10, 11):
                b.rows.create(status="done", values={"项目编号": str(n), "金额": value})
        plan = self.plan(source_rules=self.rules)
        seen = set()

        def analyze(messages, **kwargs):
            data = json.loads(messages[-1]["content"])
            master, events = data["sources"]
            keys = {line[1] for line in master["rows"]}
            self.assertFalse(seen & keys)
            seen.update(keys)
            self.assertEqual(keys, {line[1] for line in events["rows"]})
            self.assertEqual(events["count"], len(keys) * 2)
            self.assertEqual(int(events["numeric_statistics"]["金额"]["sum"]), len(keys) * 21)
            return json.dumps({"rows": [{"项目编号": k, "金额": 21} for k in keys]}), "fake"

        with patch("kb.digest_libraries.infer_digest", side_effect=analyze) as model:
            result = feed_reports.send(plan)
        self.assertEqual(result.status, "accepted", result.error)
        self.assertGreater(model.call_count, 1)
        self.assertEqual(result.digest["written"], 60)

    def test_repair_only_bad_cells_and_keep_optional_nulls(self):
        a, b = self.tables()
        a.rows.create(status="done", values={"项目编号": "001"})
        plan = self.plan(required_fields=["项目编号"])

        def run(messages, **kwargs):
            if len(messages) == 2:
                return json.dumps(
                    {"rows": [{"项目编号": "001"}, {"项目编号": "002", "金额": [1, 2]}]}
                ), "fake"
            self.assertNotIn("001", messages[-1]["content"])
            self.assertIn("002", messages[-1]["content"])
            return json.dumps({"rows": [{"金额": 3}]}), "fake"

        with patch("kb.digest_libraries.infer_digest", side_effect=run):
            result = feed_reports.send(plan)
        self.assertEqual(result.status, "accepted", result.error)
        self.assertEqual([r.values["金额"] for r in plan.tracker.rows.order_by("pk")], [None, 3])
        with patch("kb.digest_libraries.infer_digest", return_value=('{"rows":[{"金额":5}]}', "fake")):
            bad = feed_reports.send(plan)
        self.assertEqual(bad.status, "failed")
        self.assertIn("第 1 行", bad.error)
        self.assertIn("项目编号", bad.error)
        self.assertEqual(plan.tracker.rows.count(), 2)

    def test_repair_whitespace_only_and_ignore_unrequested_columns(self):
        from kb.digest_rows import validated_rows
        from unittest.mock import Mock

        model = Mock(
            side_effect=[
                ('{"rows":[{"金额":0,"备注":"extra"},{"金额":"  ","编号":"001"}]}', "fake"),
                ('{"rows":[{"金额":2,"备注":"extra"}]}', "fake"),
            ]
        )
        rows = validated_rows([], ["编号", "金额"], ["金额"], model, Mock())
        self.assertEqual(rows, [{"编号": None, "金额": 0}, {"编号": "001", "金额": 2}])
        self.assertEqual(model.call_count, 2)
        self.assertNotIn("extra", model.call_args.args[0][-1]["content"])

    def test_line_number_coercion_and_whitespace_preserve_originals(self):
        for lib in self.libs:
            Document.objects.create(
                kb=lib, original_name="invoice.pdf", status="completed", md_content="001 合同额 100元"
            )
        values = dict(zip(engine.DOC_FIELDS, ["001", "合同额", 100, "元"]))
        response = json.dumps({"rows": [{"项目编号": "001", "金额": 100}]}), "fake"
        with (
            patch(
                "kb.report_documents.invoke",
                side_effect=[{"rows": [{"values": values, "source_line": line}]} for line in (1, "1")],
            ),
            patch("kb.digest_libraries.infer_digest", return_value=response),
        ):
            attempt = feed_reports.send(self.plan())
        self.assertEqual(attempt.status, "accepted", attempt.error)
        original = "金额   100\u00a0元"
        reply = lambda prompt, data: {"passages": ["金额 100 元"] if "金额" in data["document"] else []}
        matched = report_documents.evidence(
            original + "x" * 65000 + original,
            {"fields": ["金额"], "instructions": "提取金额"},
            extractor=reply,
        )
        self.assertEqual(matched, original + "\n\n" + original)
