import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.models import (ArchivePolicy, ArchiveProject, ArchiveRecord, Document, KbTracker, KnowledgeBase,
                       KnowledgeFeed, TrackerRow)
from kb.tracker_subtables import column_names, configure


class TrackerFieldDesignTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("designer")
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="Materials", slug="materials", visibility="individual",
                                               created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        self.url = reverse("kb:tracker_field_design", args=[self.kb.slug])
        self.invoke = self.enterContext(patch("kb.tracker_field_design.invoke"))
        self.proposal = {"fields": [{"label": "编号"},
                                    {"label": "材料", "type": "subtable", "columns": ["名称", "用量"],
                                     "instruction": "逐项登记"}], "instruction": "保留单位"}
        self.invoke.return_value = self.proposal

    def source(self, name, *, item=None, kb=None, status="completed", text=None):
        return Document.objects.create(kb=kb or self.kb, status=status, original_name=name, file_type="txt",
                                       md_content=text or f"Source {name}", tracker_item=item)

    def test_samples_three_groups_not_three_files_and_read_tool_cannot_expand_scope(self):
        for number in range(4):
            item = self.tracker.items.create(name=f"Record {number}")
            for side in ("a", "b"):
                self.source(f"file-{number}-{side}.txt", item=item,
                            text="paragraph " * 200 + f"end-{number}-{side}")
        self.source("paused.txt", status="disabled")
        foreign = KnowledgeBase.objects.create(slug="foreign", name="Private", created_by=self.owner)
        other = self.source("foreign.txt", kb=foreign, text="private-material")
        self.invoke.side_effect = [
            [{"tool": "read_records", "ids": ["R1", "R2", "R3", str(other.pk)], "kb": foreign.slug}],
            self.proposal,
        ]
        response = self.client.post(self.url, {"kb": foreign.slug, "documents": [str(other.pk)]})
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result["samples"], [{"name": f"Record {n}", "count": 2} for n in (3, 2, 1)])
        self.assertEqual(self.invoke.call_count, 2)
        tools = self.invoke.call_args_list[0].kwargs["tools"]
        self.assertEqual({t["function"]["name"] for t in tools}, {"read_records", "propose_fields"})
        samples = self.invoke.call_args.args[1]["samples"]
        for sample, n in zip(samples, (3, 2, 1)):
            self.assertIn(f"end-{n}-a", sample["text"])
            self.assertIn(f"end-{n}-b", sample["text"])
        self.assertNotIn("private-material", str(self.invoke.call_args_list))
        self.assertNotIn("paragraph", str(result))
        self.tracker.refresh_from_db()
        self.assertEqual((self.tracker.fields, self.tracker.instruction), ([], ""))
        self.assertFalse(TrackerRow.objects.exists())

    def test_project_samples_are_grouped_and_a_hidden_contributor_excludes_the_project(self):
        ArchivePolicy.objects.create(kb=self.kb, enabled=True, registry=True)
        for name in ("A", "B", "Hidden"):
            project = ArchiveProject.objects.create(kb=self.kb, key=name, name=name, code=f"Code {name}")
            for n in range(2):
                doc = self.source(f"{name}-{n}.txt", status="disabled" if n and name == "Hidden" else "completed")
                ArchiveRecord.objects.create(document=doc).projects.add(project)
        result = self.client.post(self.url).json()
        self.assertEqual(result["samples"], [{"name": "B", "count": 2}, {"name": "A", "count": 2}])
        payload = str(self.invoke.call_args.args[1])
        self.assertIn("Code A", payload)
        self.assertIn("B-1.txt", payload)
        self.assertNotIn("Hidden", payload)

    def test_existing_and_unsaved_fields_and_subtable_instructions_survive(self):
        saved = [{"label": "编号"}, {"label": "检查项", "type": "subtable", "auto": True,
                                   "fields": [{"label": "原始列", "type": "text"}], "instruction": "原要求"}]
        self.tracker.fields = saved
        self.tracker.save()
        self.source("inspection.txt")
        self.invoke.return_value = [dict(self.proposal, tool="propose_fields")]
        response = self.client.post(self.url, {
            "fields_text": "编号\n检查项\n未保存字段", "instruction": "保留编号前导零",
            "subtables": json.dumps([{"label": "检查项", "auto": True, "instruction": "列名：指标，结果\n以新要求为准"}]),
        })
        result = response.json()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["instruction"], "保留编号前导零\n保留单位")
        fields = {f["label"]: f for f in result["fields"]}
        self.assertEqual(list(fields), ["编号", "检查项", "未保存字段", "材料"])
        self.assertEqual(fields["检查项"]["columns"], ["指标", "结果"])
        self.assertIn("以新要求为准", fields["检查项"]["instruction"])
        details = [{"label": f["label"], "instruction": f["instruction"], "auto": True}
                   for f in fields.values() if f["type"] == "subtable"]
        configured = configure([{"label": label} for label in fields], json.dumps(details), saved)
        self.assertEqual(column_names(configured[-1]), ["名称", "用量"])
        self.tracker.refresh_from_db()
        self.assertEqual(self.tracker.fields, saved)

    def test_draft_removals_win_and_missing_inputs_preserve_saved_fields(self):
        self.tracker.fields = [{"label": "编号"}, {"label": "材料", "type": "subtable", "auto": True,
                               "fields": [{"label": "旧列", "type": "text"}], "instruction": "逐件登记"}]
        self.tracker.save()
        self.source("parts.txt")
        draft = self.client.post(self.url).json()
        self.assertEqual([f["label"] for f in draft["fields"]], ["编号", "材料"])
        self.assertEqual(draft["fields"][1]["columns"], ["名称", "用量"])
        self.assertIn("逐件登记", draft["fields"][1]["instruction"])
        draft = self.client.post(self.url, {"fields_text": "材料", "subtables": "[]"}).json()
        self.assertEqual(draft["fields"], [{"label": "材料", "type": "text", "columns": [], "instruction": ""}])

    def test_json_only_model_uses_local_excerpts_and_writes_one_column_header(self):
        self.source("a.txt", text="content " * 200 + "end-of-record")
        self.proposal["fields"][1]["instruction"] = "列名：名称，用量\n逐项登记"
        self.invoke.side_effect = [[], self.proposal]
        draft = self.client.post(self.url).json()
        self.assertNotIn("tools", self.invoke.call_args.kwargs)
        self.assertIn("end-of-record", str(self.invoke.call_args.args[1]))
        self.assertEqual(draft["fields"][1]["instruction"], "列名：名称，用量\n逐项登记")

    def test_split_reports_and_masked_folders_do_not_leak_full_documents(self):
        split = self.source("reports.txt", text="another-report-body")
        split.split_pdf_reports = True
        split.save()
        self.tracker.fields = [{"label": "项目"}]
        self.tracker.save()
        self.tracker.rows.create(document=split, status="done", report_number=1, values={"项目": "本报告"})
        self.assertTrue(self.client.post(self.url).json()["ok"])
        self.assertNotIn("another-report-body", str(self.invoke.call_args_list))
        self.kb.is_folder, self.kb.active_fields = True, ["项目"]
        self.kb.save()
        child = KnowledgeBase.objects.create(name="Child", slug="child", parent=self.kb, created_by=self.owner)
        self.source("hidden.txt", kb=child, text="hidden-original")
        self.assertTrue(self.client.post(self.url, {"instruction": "登记材料"}).json()["ok"])
        self.assertNotIn("hidden-original", str(self.invoke.call_args_list))

    def test_local_document_fallback_never_splits_a_hidden_group(self):
        group = self.tracker.items.create(name="Sensitive group")
        self.source("private.txt", item=group)
        self.source("disabled.txt", item=group, status="disabled")
        self.source("ready.txt")
        self.source("unfinished.txt", status="pending")
        result = self.client.post(self.url).json()
        self.assertEqual(result["samples"], [{"name": "ready.txt", "count": 1}])
        self.assertNotIn("private", str(self.invoke.call_args_list))

    def test_digest_uses_visible_local_values_without_sampling_another_library(self):
        self.kb.category, self.kb.active_fields = "business", ["日期"]
        self.kb.save()
        self.tracker.fields = [{"label": "日期"}, {"label": "内部字段"}]
        self.tracker.save()
        self.tracker.rows.create(status="done", external_id="digest:7", values={"日期": "2026-01-01", "内部字段": "秘密"})
        self.assertTrue(self.client.post(self.url).json()["ok"])
        samples = str(self.invoke.call_args.args[1]["samples"])
        self.assertIn("2026-01-01", samples)
        self.assertNotIn("秘密", samples)

    def test_requires_management_rights_and_skips_direct_engine_trackers(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        with patch("kb.access.can_manage_kb", return_value=False):
            self.assertEqual(self.client.post(self.url).status_code, 403)
        self.kb.category = "business"
        self.kb.save()
        feed = KnowledgeFeed.objects.create(kb=self.kb, name="Automated", created_by=self.owner,
                                            adapter_spec={"ingest_mode": "records"})
        self.assertEqual(self.client.post(self.url, {"instruction": "登记材料"}).status_code, 409)
        self.invoke.assert_not_called()
        feed.adapter_spec = {"ingest_mode": "documents"}
        feed.save()
        self.assertTrue(self.client.post(self.url, {"instruction": "登记材料"}).json()["ok"])

    def test_empty_library_and_bad_replies_do_not_create_a_tracker(self):
        self.tracker.delete()
        self.assertEqual(self.client.post(self.url).status_code, 400)
        self.invoke.assert_not_called()
        self.invoke.return_value = {"fields": [{"label": "<invalid>"}]}
        self.assertEqual(self.client.post(self.url, {"instruction": "登记材料"}).status_code, 400)
        self.invoke.side_effect = ValueError("provider internal error: sensitive-data")
        response = self.client.post(self.url, {"instruction": "登记材料"})
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("sensitive-data", response.json()["message"])
        self.assertFalse(KbTracker.objects.exists())
