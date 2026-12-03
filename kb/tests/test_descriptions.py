from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from kb import descriptions
from kb.tests.test_prompt_catalog import agent_options
from kb.models import DescriptionState as State, Document, KbTracker, KnowledgeBase
from kb.pipeline import process_document


class DescriptionTests(TransactionTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=root, DATA_DIR=root, MD_ROOT=root / "md"))
        self.owner = get_user_model().objects.create_user("catalog-owner")
        self.client.force_login(self.owner)
        self.library = KnowledgeBase.objects.create(name="设备资料", slug="catalog", is_folder=True,
                                                   visibility="individual", created_by=self.owner, purpose="documents")
        self.upload_url = reverse("kb:manage_detail", args=[self.library.slug])
        self.kb_draft = reverse("kb:kb_description_draft", args=[self.library.slug])
        self.rename = reverse("kb:kb_rename", args=[self.library.slug])
        self.enterContext(patch("kb.ingestion.start"))
        self.enterContext(patch("kb.pipeline.process_document_async"))
        self.enterContext(patch("kb.pipeline.run_indexing", return_value=1))
        self.enterContext(patch("kb.tracker.run_extraction_async"))

    def upload(self, name="操作手册.txt", content="液压设备的保养和油压检查。"):
        response = self.client.post(self.upload_url, {"file": SimpleUploadedFile(name, content.encode())},
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        return Document.objects.get(pk=response.json()["doc_id"])

    def status(self):
        return self.client.get(reverse("kb:doc_status", args=[self.library.slug]), {"listing": 1}).json()

    def test_first_success_generates_library_once_and_every_manual_then_reaches_the_agent(self):
        first = self.upload()
        with patch("kb.descriptions._invoke", side_effect=["涵盖液压设备维护。", "说明油压检查。", "列出维护间隔。"]) as model:
            descriptions.drain_descriptions()
            model.assert_not_called()
            process_document(first.pk)
            self.assertTrue(self.status()["processing"])
            descriptions.drain_descriptions()
            self.assertEqual(self.status()["kb_description"], "涵盖液压设备维护。")
            self.assertFalse(self.status()["processing"])
            self.assertEqual([call.args[0] for call in model.call_args_list], ["知识库", "文件"])
            self.assertIn("油压检查", model.call_args_list[0].args[1]["files"][0]["excerpt"])
            self.assertNotIn("library_description", model.call_args_list[0].args[1])
            file_context = model.call_args_list[1].args[1]
            self.assertEqual((file_context["library"], file_context["library_description"]),
                             (self.library.name, "涵盖液压设备维护。"))
            self.assertEqual(file_context["style_examples"], [])
            second = self.upload("周期.txt", "每月检查维护间隔。")
            process_document(second.pk)
            descriptions.enqueue_import(first)
            descriptions.drain_descriptions()
            self.assertEqual(model.call_count, 3)
            self.assertEqual(model.call_args.args[1]["style_examples"], ["说明油压检查。"])
        self.assertEqual(KnowledgeBase.objects.get(pk=first.kb_id).description, "")
        catalog = agent_options(self.owner)["system_prompt"]
        for text in ("涵盖液压设备维护。", "说明油压检查。", "列出维护间隔。"):
            self.assertIn(text, catalog)

    def test_regeneration_uses_latest_owning_library_and_grounded_file_passages(self):
        doc = self.upload("附件03.txt")
        old = self.upload("制动系统检测报告02.txt")
        Document.objects.filter(pk=old.pk).update(status="completed", description="飞舟旧款的制动系统检测报告。")
        preamble = "本资料由资料室归档。\n" * 400
        identity = ("<table><tr><th>设备名称</th><th>资产编号</th></tr>"
                    "<tr><td>星帆飞椅</td><td>FC-07</td></tr></table>")
        text = (preamble + "\n# 制动系统检测报告\n" + preamble + identity + preamble * 9
                + "\n| 检验日期 | 检验项目 |\n|---|---|\n| 2024-11-06 | 驻车制动测试 |\n" + "附件归档。\n" * 40)
        Document.objects.filter(pk=doc.pk).update(status="completed", md_content=text)
        url = reverse("kb:doc_desc_update", args=[self.library.slug, doc.pk])
        with patch("kb.descriptions._invoke", return_value="文件草稿。") as model:
            self.assertEqual(self.client.post(url, {"action": "generate"}).status_code, 200)
            self.assertEqual(model.call_args.args[1]["library_description"], "")
            self.client.post(self.rename, {"name": "游乐设施检验档案", "description": "收录各园区制动装置的年度检验资料。"})
            self.assertEqual(self.client.post(url, {"action": "generate"}).status_code, 200)
            evidence = model.call_args.args[1]
        self.assertEqual(evidence["style_examples"], ["飞舟旧款的制动系统检测报告。"])
        self.assertEqual((evidence["library"], evidence["library_description"]),
                         ("游乐设施检验档案", "收录各园区制动装置的年度检验资料。"))
        source, = evidence["files"]
        self.assertEqual(source["file"], "附件03.txt")
        for value in ("制动系统检测报告", "星帆飞椅", "FC-07", "2024-11-06", "驻车制动测试"):
            self.assertIn(value, source["excerpt"])
        self.assertLess(len(source["excerpt"]), 1800)
        self.assertNotIn("<td>", source["excerpt"])
        doc.refresh_from_db()
        self.assertEqual(doc.description, "")

    def test_file_job_waits_for_own_library_but_can_run_if_library_generation_fails(self):
        doc = self.upload()
        process_document(doc.pk)
        KnowledgeBase.objects.filter(pk=self.library.pk).update(description_state=State.RUNNING)
        with patch("kb.descriptions._invoke", return_value="说明油压检查。") as model:
            descriptions.drain_descriptions()
            model.assert_not_called()
            doc.refresh_from_db()
            self.assertEqual(doc.description_state, State.QUEUED)
            KnowledgeBase.objects.filter(pk=self.library.pk).update(description_state=State.FAILED)
            descriptions.drain_descriptions()
            self.assertEqual(model.call_args.args[1]["library_description"], "")
            doc.refresh_from_db()
            self.assertEqual(doc.description_state, State.DONE)

    def test_selected_file_fields_never_include_unselected_identity(self):
        doc = self.upload()
        Document.objects.filter(pk=doc.pk).update(status="completed", md_content="设备名称：不公开的设备。\n检验日期：2024年。")
        self.library.active_fields = ["检验类别"]
        self.library.save(update_fields=["active_fields"])
        with patch("kb.descriptions._invoke", return_value="列出检验类别。") as model:
            descriptions.generate(self.library, doc)
        self.assertEqual(model.call_args.args[1]["files"], [{"file": doc.original_name, "fields": ["检验类别"]}])
        self.assertEqual(model.call_args.args[1]["style_examples"], [])

    def test_style_examples_are_ranked_unique_and_scoped_on_regeneration(self):
        target = self.upload("制动检修手册.txt")
        Document.objects.filter(pk=target.pk).update(status="completed", md_content="# 制动检修手册\n驻车制动检修步骤。",
                                                     description="当前文件自己的旧制动检修描述。")
        sibling = self.upload("同库资料.txt").kb
        def peer(name, description, **overrides):
            props = {"kb": sibling, "status": "completed", "file_type": "pdf"}
            return Document.objects.create(original_name=name, description=description, **(props | overrides))

        manual = "星帆号的制动检修规程。"
        peer("甲制动检修手册.pdf", manual + "额外明细。", description_state=State.MANUAL)
        peer("乙制动检修手册.pdf", manual)
        others = [f"{name}的制动检修规程。" for name in ("飞舟", "转杯", "飞椅")]
        for i, value in enumerate(others):
            peer(f"{i}制动检修手册.pdf", value)
        peer("餐费票据.csv", "记录餐饮费用。", description_state=State.MANUAL)
        peer("已撤换的制动检修手册.pdf", "已撤换的制动检修规程。", status=Document.Status.SUPERSEDED)
        peer("其他库制动检修手册.pdf", "其他库的制动检修规程。",
             kb=KnowledgeBase.objects.create(name="其他库", slug="separate-catalog"))
        url = reverse("kb:doc_desc_update", args=[self.library.slug, target.pk])
        with patch("kb.descriptions._invoke", return_value="新的描述。") as model:
            self.assertEqual(self.client.post(url, {"action": "generate"}).status_code, 200)
            evidence = model.call_args.args[1]
            self.assertEqual(evidence["style_examples"][0], manual)
            self.assertEqual(len(set(evidence["style_examples"])), 3)
            self.assertTrue(set(evidence["style_examples"][1:]) <= set(others))
            self.assertEqual([f["file"] for f in evidence["files"]], [target.original_name])
            Document.objects.filter(kb=sibling, original_name__contains="手册").update(description="")
            self.client.post(url, {"action": "generate"})
            self.assertEqual(model.call_args.args[1]["style_examples"], [])

    def test_spreadsheet_row_storage_summarizes_workbook_schema_without_cell_values(self):
        self.library.table_query, self.library.purpose = True, "spreadsheets"
        self.library.save()
        sheet = self.upload("台账.csv", "设备,日期,维护类型\n保密资产X,2026-10-01,加油")
        process_document(sheet.pk)
        self.assertTrue(KbTracker.objects.get(kb=self.library).enabled)
        with patch("kb.descriptions._invoke", return_value="记录设备维护日期和类型。") as model:
            descriptions.drain_descriptions()
        self.assertEqual([call.args[0] for call in model.call_args_list], ["知识库", "文件"])
        schema = model.call_args.args[1]["files"][0]["worksheets"]
        self.assertEqual(schema[0]["columns"], ["设备", "日期", "维护类型"])
        self.assertNotIn("保密资产X", str(model.call_args_list))
        self.library.active_fields = ["维护类型"]
        self.library.save(update_fields=["active_fields"])
        with patch("kb.descriptions._invoke", return_value="说明维护类型。") as draft:
            descriptions.generate(self.library, sheet)
        self.assertEqual(draft.call_args.args[1]["files"][0]["worksheets"][0]["columns"], ["维护类型"])

    def test_record_mode_skips_file_calls_but_owner_can_request_a_draft(self):
        KbTracker.objects.create(kb=self.library, enabled=True, fields=[{"label": "检验结果"}])
        doc = self.upload()
        process_document(doc.pk)
        url = reverse("kb:doc_desc_update", args=[self.library.slug, doc.pk])
        with patch("kb.descriptions._invoke", return_value="记录液压设备检验结果。") as model:
            descriptions.drain_descriptions()
            self.assertEqual([call.args[0] for call in model.call_args_list], ["知识库"])
            self.assertEqual(self.client.post(url, {"action": "generate"}).json()["description"], "记录液压设备检验结果。")
            doc.refresh_from_db()
            self.assertEqual(doc.description, "")
            self.assertEqual(self.client.post(url, {"description": "手写记录。"}).json()["description"], "手写记录。")
            self.client.force_login(get_user_model().objects.create_user("non-owner"))
            self.assertEqual(self.client.post(url, {"action": "generate"}).status_code, 404)
            self.assertEqual(self.client.post(self.kb_draft).status_code, 404)
            self.assertEqual(model.call_count, 2)

    def test_batch_fills_missing_tracker_descriptions_and_resumes_without_overwriting(self):
        KbTracker.objects.create(kb=self.library, enabled=True)
        first, second = self.upload("泵站.txt"), self.upload("阀门.txt")
        for doc in (first, second):
            process_document(doc.pk)
        sibling = first.kb
        def add(name, **kwargs):
            return Document.objects.create(kb=sibling, original_name=name, **kwargs)

        saved = add("已有描述", status="completed", description="人工说明。", description_state=State.MANUAL)
        pending = add("尚未入库", status="pending")
        old = add("旧版本", status="superseded")
        foreign = KnowledgeBase.objects.create(name="其他库", slug="outside-batch")
        outside = Document.objects.create(kb=foreign, original_name="外部文档", status="completed")
        url = reverse("kb:doc_descriptions_batch", args=[self.library.slug])
        self.assertContains(self.client.get(self.upload_url), url)
        self.assertEqual(self.client.get(url).status_code, 405)
        Document.objects.filter(pk=first.pk).update(description_state=State.FAILED)
        with patch("kb.descriptions._invoke", return_value="设备记录。") as model:
            self.assertRedirects(self.client.post(url), self.upload_url + "?view=documents#documents")
            self.assertEqual(set(Document.objects.filter(description_requested_at__isnull=False).values_list("pk", flat=True)),
                             {first.pk, second.pk})
            self.client.post(url)
            model.assert_not_called()
            Document.objects.filter(pk=first.pk).update(description_state=State.RUNNING)
            descriptions.recover_descriptions()
            descriptions.drain_descriptions()
            self.assertEqual(sum(call.args[0] == "文件" for call in model.call_args_list), 2)
            self.client.post(url)
            descriptions.drain_descriptions()
            self.assertEqual(sum(call.args[0] == "文件" for call in model.call_args_list), 2)
        for doc in (first, second):
            doc.refresh_from_db()
            self.assertEqual((doc.description, doc.description_state, doc.description_requested_at),
                             ("设备记录。", State.DONE, None))
        for doc in (saved, pending, old, outside):
            expected = doc.description
            doc.refresh_from_db()
            self.assertEqual(doc.description, expected)
        self.client.force_login(get_user_model().objects.create_user("other-reader"))
        self.assertEqual(self.client.post(url).status_code, 404)

    def test_manual_edit_wins_during_batch_generation(self):
        doc = self.upload()
        Document.objects.filter(pk=doc.pk).update(status="completed")
        self.client.post(reverse("kb:doc_descriptions_batch", args=[self.library.slug]))
        def edit(kind, evidence):
            self.client.post(reverse("kb:doc_desc_update", args=[self.library.slug, doc.pk]),
                             {"description": "编辑后的说明。"})
            return "自动说明。"
        with patch("kb.descriptions._invoke", side_effect=edit):
            descriptions.drain_descriptions()
        doc.refresh_from_db()
        self.assertEqual((doc.description, doc.description_state, doc.description_requested_at),
                         ("编辑后的说明。", State.MANUAL, None))

    def test_vector_sheet_legacy_manual_and_gallery_policies(self):
        doc = self.upload("附件.txt")
        doc.status = Document.Status.COMPLETED
        doc.save(update_fields=["status"])
        KbTracker.objects.create(kb=self.library, enabled=False)
        for purpose, expected in [("", True), ("spreadsheets", True), ("gallery", False), ("records", False)]:
            with self.subTest(purpose=purpose):
                self.library.purpose = purpose
                self.library.save(update_fields=["purpose"])
                Document.objects.filter(pk=doc.pk).update(description_state=State.WAITING)
                doc = Document.objects.get(pk=doc.pk)
                descriptions.enqueue_import(doc)
                doc.refresh_from_db()
                self.assertEqual(doc.description_state == State.QUEUED, expected)

    def test_manual_changes_win_against_running_generation_and_survive_reimports(self):
        doc = self.upload()
        process_document(doc.pk)
        url = reverse("kb:doc_desc_update", args=[self.library.slug, doc.pk])

        def edit_while_generating(kind, evidence):
            if kind == "知识库":
                self.client.post(self.rename, {"name": self.library.name, "description": "人工维护的说明。"})
            else:
                self.client.post(url, {"description": ""})
            return "过期的自动结果。"

        with patch("kb.descriptions._invoke", side_effect=edit_while_generating) as model:
            descriptions.drain_descriptions()
            descriptions.enqueue_import(doc)
            descriptions.drain_descriptions()
            self.assertEqual(model.call_count, 2)
        self.library.refresh_from_db()
        doc.refresh_from_db()
        self.assertEqual((self.library.description, self.library.description_state), ("人工维护的说明。", State.MANUAL))
        self.assertEqual((doc.description, doc.description_state), ("", State.MANUAL))
        with patch("kb.descriptions._invoke", return_value="更新后的草稿。"):
            self.assertEqual(self.client.post(self.kb_draft).json()["description"], "更新后的草稿。")
        self.library.refresh_from_db()
        self.assertEqual(self.library.description, "人工维护的说明。")

    def test_unavailable_model_does_not_fail_import_and_drafts_can_be_retried(self):
        with patch("kb.descriptions._invoke") as model:
            self.assertEqual(self.client.post(self.kb_draft).status_code, 409)
            model.assert_not_called()
        doc = self.upload()
        process_document(doc.pk)
        Document.objects.filter(pk=doc.pk).update(description_state=State.RUNNING)
        descriptions.recover_descriptions()
        with patch("kb.descriptions._invoke", side_effect=TimeoutError()):
            descriptions.drain_descriptions()
            self.assertEqual(self.client.post(self.kb_draft).status_code, 503)
        doc.refresh_from_db()
        self.assertEqual((doc.status, doc.description_state), (Document.Status.COMPLETED, State.FAILED))
        with patch("kb.descriptions._invoke", return_value="新的模型结果。"):
            self.assertEqual(self.client.post(self.kb_draft).json()["description"], "新的模型结果。")

    def test_library_draft_only_draws_from_sources_visible_to_its_whole_audience(self):
        public = self.upload("public.txt")
        confidential = self.upload("private.txt")
        self.library.visibility = "shared"
        self.library.department = "通用"
        self.library.save()
        confidential.kb.department = "限定部门"
        confidential.kb.save(update_fields=["department"])
        Document.objects.filter(pk__in=[public.pk, confidential.pk]).update(status="completed", md_content="正文")
        with patch("kb.descriptions._invoke", return_value="共享库。") as model:
            descriptions.generate(self.library)
        self.assertEqual([s["file"] for s in model.call_args.args[1]["files"]], ["public.txt"])
        self.assertNotIn("style_examples", model.call_args.args[1])
        Document.objects.filter(pk=confidential.pk).update(description="限定部门的正文描述。")
        with patch("kb.descriptions._invoke", return_value="共享文件。") as model:
            descriptions.generate(self.library, public)
        self.assertEqual(model.call_args.args[1]["style_examples"], [])
        public.kb.department = confidential.kb.department
        public.kb.save(update_fields=["department"])
        with patch("kb.descriptions._invoke", return_value="部门文件。") as model:
            descriptions.generate(self.library, public)
        self.assertEqual(model.call_args.args[1]["style_examples"], ["限定部门的正文描述。"])

    def test_one_sentence_output_and_bounded_prompt(self):
        doc = self.upload(content="原文" * 6000)
        process_document(doc.pk)
        with patch("kb.agent._get_llm") as build, patch("kb.config.llm_settings", return_value={}):
            engine = build.return_value.bind.return_value
            engine.invoke.return_value = SimpleNamespace(content="<think>分析过程</think>\n描述：说明设备保养。另一句。")
            self.assertEqual(descriptions.generate(self.library, doc), "说明设备保养。")
            self.assertLess(len(engine.invoke.call_args.args[0][1][1]), 2200)
            self.assertEqual(build.return_value.bind.call_args.kwargs["max_tokens"], 512)
            engine.invoke.return_value = SimpleNamespace(content="<think>仅有推理</think>")
            with self.assertRaises(ValueError):
                descriptions.generate(self.library, doc)
        self.assertEqual(descriptions.short_sentence("Covers release 3.5 controls. More detail."), "Covers release 3.5 controls.")
        self.assertEqual(descriptions.short_sentence("Ride No. 2 brake manual, Rev. C. Extra."),
                         "Ride No. 2 brake manual, Rev. C.")
        self.assertLessEqual(len(descriptions.short_sentence("资料" * 500)), descriptions.MAX_SENTENCE)
