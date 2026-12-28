from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from kb.models import ArchivePolicy, Document, DocumentFolder, KbTracker, KnowledgeBase, TrackerItem, TrackerRow
from kb.tracker import backfill_async, run_extraction
from kb.tracker_items import source_failed
from kb.tests.presentation_samples import pptx_bytes
from kb.tests.test_ppt_binary import ppt_payload


class GroupedRecordTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=self.root, DATA_DIR=self.root))
        self.user = get_user_model().objects.create_user('parts-owner')
        self.reader = get_user_model().objects.create_user('second-user')
        self.client.force_login(self.user)
        self.kb = KnowledgeBase.objects.create(name='Parts', slug='parts-items', is_folder=True,
                                               visibility='individual', created_by=self.user)
        self.tr = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label':'材质'}, {'label':'强度'}])
        self.page = reverse('kb:manage_detail',args=[self.kb.slug])
        self.data = reverse('kb:tracker_kb_data',args=[self.kb.slug])
        self.tracker = reverse('kb:tracker',args=[self.kb.slug])

    def upload(self, names, **options):
        body = {'record_mode':'group', 'item_name':'轴承 B-17', 'tracker_upload_key':str(uuid4()),
                'file':[SimpleUploadedFile(name, name.encode()) for name in names], **options}
        with patch('kb.pipeline.process_document_async'), self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.page, body, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def complete(self, doc, text):
        Document.objects.filter(pk=doc.pk).update(status='completed', md_content=text)

    def test_project_group_and_retry_open_the_document_folder_not_a_hidden_tracker_row(self):
        from kb.views import _editable_tracker_rows

        ArchivePolicy.objects.create(kb=self.kb, enabled=True, registry=True)
        folder = DocumentFolder.objects.create(kb=self.kb, name="Engineering")
        key = str(uuid4())
        for _ in range(2):
            result = self.upload(["request.txt", "approval.txt"], document_folder=str(folder.pk),
                                 tracker_upload_key=key).json()
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["project_tracker"])
            target = f"{self.page}?folder={folder.pk}#document-record-{result['item_id']}"
            self.assertEqual(result["record_url"], target)
            self.assertContains(self.client.get(target), "轴承 B-17")
        self.assertEqual(self.tr.items.get().documents.count(), 2)
        self.assertFalse(_editable_tracker_rows(self.tr, self.kb, self.user).exists())
        self.assertNotContains(self.client.get(self.tracker), "轴承 B-17")

    def test_old_upload_link_follows_a_visible_group_only_when_the_register_takes_over(self):
        policy = ArchivePolicy.objects.create(kb=self.kb, enabled=True, registry=False)
        result = self.upload(["request.txt", "approval.txt"]).json()
        row = self.tr.rows.get()
        old = result["record_url"]
        self.assertEqual(old, f"{self.tracker}?record={row.pk}#record-{row.pk}")
        self.assertContains(self.client.get(old), "轴承 B-17")
        policy.registry = True
        policy.save(update_fields=["registry"])
        self.assertRedirects(self.client.get(old), f"{self.page}#document-record-{row.item_id}")
        self.assertEqual(self.client.get(self.tracker, {"record": row.pk, "updates": 1}).status_code, 404)
        self.assertEqual(self.client.get(self.tracker, {"record": row.pk + 1}).status_code, 404)
        row.item.documents.filter(original_name="approval.txt").update(status=Document.Status.DISABLED)
        self.assertEqual(self.client.get(old).status_code, 404)

    def test_project_tracker_keeps_zip_upload_in_documents(self):
        ArchivePolicy.objects.create(kb=self.kb, enabled=False, registry=True)
        package = self.archive("package.zip", [("a.txt", "A"), ("b.txt", "B")])
        result = self.post_files([package]).json()
        self.assertTrue(result["project_tracker"])
        self.assertEqual(result["record_url"], f"{self.page}#document-record-{result['item_id']}")
        self.assertContains(self.client.get(result["record_url"]), "package")

    def test_retry_does_not_link_to_a_group_with_a_hidden_member(self):
        key = str(uuid4())
        names = ["a.txt", "b.txt"]
        original = self.upload(names, tracker_upload_key=key).json()
        self.tr.items.get().documents.filter(original_name="a.txt").update(status=Document.Status.DISABLED)
        retry = self.upload(names, tracker_upload_key=key).json()
        self.assertEqual(retry["item_id"], original["item_id"])
        self.assertEqual(retry["record_url"], self.page)
        self.assertEqual(self.client.get(original["record_url"]).status_code, 404)
        self.assertEqual(self.tr.items.get().documents.count(), 2)

    def test_append_from_plain_file_without_tracker_is_idempotent_and_resumes_when_enabled(self):
        from kb.tracker import _queue_backfill
        from kb.views import _create_manual_document

        self.tr.delete()
        original = _create_manual_document(self.kb, SimpleUploadedFile("application.txt", b"request"), self.user)
        self.complete(original, "request")
        reader = reverse("kb:document_html", args=[original.pk])
        self.assertContains(self.client.get(reader), f"?append_document={original.pk}#uploadForm")
        self.assertContains(self.client.get(self.page, {"append_document": original.pk}), 'id="appendTarget"')
        self.assertFalse(KbTracker.objects.filter(kb=self.kb).exists())
        options = {"record_mode": "append", "target_document": str(original.pk), "tracker_upload_key": str(uuid4())}
        for _ in range(2):
            result = self.upload(["decision.txt", "terms.txt"], **options).json()
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["record_url"], self.page)
        tracker = KbTracker.objects.get(kb=self.kb)
        self.assertFalse(tracker.enabled)
        row = tracker.rows.get()
        self.assertEqual(row.item.name, original.original_name)
        self.assertEqual(row.item.documents.count(), 3)
        for source in row.item.documents.all():
            self.complete(source, source.original_name)
        self.assertFalse(run_extraction(original.pk))
        tracker.enabled = True
        tracker.save(update_fields=["enabled"])
        self.assertEqual(len(_queue_backfill(tracker.pk, reports_only=True)), 1)
        self.assertTrue(run_extraction(original.pk))
        self.assertEqual(tracker.rows.get().status, "done")
        tracker.fields = [{"label": "Status"}]
        tracker.save(update_fields=["fields"])
        self.assertEqual(len(_queue_backfill(tracker.pk, reports_only=True)), 1)
        with patch("kb.tracker_record_research.extract_record", return_value=({"Status": "Approved"}, {})):
            self.assertTrue(run_extraction(original.pk))
        row.refresh_from_db()
        self.assertEqual(row.values, {"Status": "Approved"})
        self.assertIsNone(row.append_requested_at)
        self.assertEqual(_queue_backfill(tracker.pk, reports_only=True), [])

    def test_append_checks_whole_record_and_rejects_ambiguous_targets(self):
        from kb.views import _create_manual_document

        self.upload(["one.txt", "two.txt"])
        row = self.tr.rows.get()
        first, second = row.item.documents.all()
        self.complete(first, "first")
        self.complete(second, "second")
        self.assertContains(self.client.get(self.page), "data-append-document=", count=1)
        Document.objects.filter(pk=second.pk).update(status="disabled")
        self.assertNotContains(self.client.get(self.page), "data-append-document=")
        self.assertEqual(self.client.get(self.page, {"append_to": row.pk}).status_code, 404)
        self.assertEqual(self.client.get(self.page, {"append_document": first.pk}).status_code, 404)
        other = KnowledgeBase.objects.create(name="Other", slug="other", created_by=self.user)
        foreign = _create_manual_document(other, SimpleUploadedFile("second.txt", b"source"), self.user)
        split = _create_manual_document(self.kb, SimpleUploadedFile("bundle.pdf", b"pdf"), self.user, split_pdf_reports=True)
        table = _create_manual_document(self.kb, SimpleUploadedFile("sheet.csv", b"name"), self.user, spreadsheet_mode="rows")
        for target in ({"target_row": row.pk}, {"target_document": first.pk}, {"target_document": foreign.pk},
                       {"target_document": split.pk}, {"target_document": table.pk}, {"target_document": "abc"},
                       {"target_document": first.pk, "target_row": row.pk}, {}):
            with self.subTest(target=target):
                self.assertFalse(self.upload(["more.txt"], record_mode="append", **target).json()["ok"])
        self.assertEqual(row.item.documents.count(), 2)
        self.assertEqual(self.tr.rows.count(), 1)
        self.assertFalse(Document.objects.filter(original_name="more.txt").exists())

    def test_document_list_groups_existing_files_and_updates_as_members_change(self):
        from kb.views import _create_manual_document
        loose = _create_manual_document(self.kb, SimpleUploadedFile("manual.txt", b"manual"), self.user)
        original = _create_manual_document(self.kb, SimpleUploadedFile("request.txt", b"request"), self.user)
        row = TrackerRow.objects.create(tracker=self.tr, document=original)
        status = reverse("kb:doc_status", args=[self.kb.slug])

        def poll(cursor=""):
            return self.client.get(status, {"listing": "1", "cursor": cursor}).json()

        first = poll()
        self.assertEqual(first["list_count"], 2)
        self.assertTrue(self.upload(["approval.txt"], record_mode="append", target_row=str(row.pk)).json()["ok"])
        row.refresh_from_db()
        item = row.item
        key = f"record-{item.pk}"
        added = item.documents.exclude(pk=original.pk).get()
        self.complete(added, "approved")
        update = poll(first["cursor"])
        self.assertTrue(update["incremental"])
        self.assertEqual(update["removed"], [str(original.pk)])
        self.assertEqual(update["order"], [key, str(loose.pk)])
        self.assertEqual(update["rows_html"].count('data-entry-id="'), 1)
        self.assertIn(f'data-entry-id="{key}"', update["rows_html"])
        self.assertTrue(update["processing"])
        unchanged = poll(update["cursor"])
        self.assertEqual(unchanged["rows_html"], "")

        self.tr.enabled = False
        self.tr.save(update_fields=["enabled"])
        listing = self.client.get(self.page)
        entries = list(listing.context["document_entries"])
        self.assertEqual([entry.key for entry in entries], [key, str(loose.pk)])
        self.assertEqual(entries[0].opening_source, added)
        self.assertEqual(listing.context["doc_list_count"], 2)
        self.assertContains(listing, 'id="kbDocCount">2</span>')
        original_url = reverse("kb:document_html", args=[original.pk])
        self.assertEqual(list(self.client.get(original_url).context["source_documents"]), [original, added])
        self.assertNotContains(self.client.get(reverse("kb:document_html", args=[loose.pk])), 'id="recordFilesLabel"')

        added.delete()
        removal = poll(unchanged["cursor"])
        self.assertEqual(removal["removed"], [key])
        self.assertEqual(removal["list_count"], 2)
        self.assertIn(f'data-entry-id="{original.pk}"', removal["rows_html"])
        self.assertNotContains(self.client.get(original_url), 'id="recordFilesLabel"')

    def test_record_card_shows_saved_summary_or_file_descriptions_to_readers(self):
        self.tr.fields = [{"label": "记录摘要"}]
        self.tr.save(update_fields=["fields"])
        self.assertTrue(self.upload(["检验.txt", "批准.txt"]).json()["ok"])
        row = self.tr.rows.get()
        row.item.documents.update(status="completed")
        row.status, row.values = TrackerRow.Status.DONE, {"记录摘要": "轴承 B-17 的验收资料。"}
        row.save()
        self.kb.visibility = "shared"
        self.kb.save(update_fields=["visibility"])
        self.client.force_login(self.reader)
        url = reverse("kb:doc_status", args=[self.kb.slug])
        initial = self.client.get(url, {"listing": 1}).json()
        self.assertIn("轴承 B-17 的验收资料。", initial["rows_html"])
        self.assertNotIn("record-controls", initial["rows_html"])
        row.values, row.proposed_values, row.status = {}, {"记录摘要": "待确认的修改。"}, TrackerRow.Status.PROPOSED
        row.save()
        fallback = self.client.get(url, {"listing": 1, "cursor": initial["cursor"]}).json()
        self.assertIn("来源文件", fallback["rows_html"])
        self.assertNotIn("待确认的修改", fallback["rows_html"])
        doc = row.item.documents.get(original_name="检验.txt")
        doc.description = "B-17 的材质检验报告。"
        doc.save(update_fields=["description", "updated_at"])
        updated = self.client.get(url, {"listing": 1, "cursor": fallback["cursor"]}).json()
        self.assertIn("B-17 的材质检验报告。", updated["rows_html"])
        self.assertContains(self.client.get(self.page), "B-17 的材质检验报告。")
        self.assertEqual(updated["list_count"], 1)

    def test_named_record_without_fields_is_searchable_and_can_be_backfilled_later(self):
        self.tr.fields = []
        self.tr.save(update_fields=['fields'])
        self.assertTrue(self.upload(['application.txt', 'approval.txt']).json()['ok'])
        row = self.tr.rows.get()
        first, second = row.item.documents.order_by('created_at')
        with patch('kb.tracker_record_research.extract_record') as model:
            self.complete(first, 'Part A submitted')
            self.assertFalse(run_extraction(first.pk))
            self.complete(second, 'Part B approved')
            self.assertTrue(run_extraction(second.pk))
            self.assertFalse(run_extraction(first.pk))
            model.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.status, row.values), ('done', {}))
        listed = self.client.get(self.data, {'q': row.item.name}).json()
        self.assertEqual([(entry['row_id'], entry['document_name']) for entry in listed['rows']],
                         [(row.pk, row.item.name)])
        detail = self.client.get(self.data, {'kind': 'record', 'row': row.pk}).json()
        self.assertEqual([source['name'] for source in detail['sources']], ['application.txt', 'approval.txt'])
        self.assertContains(self.client.get(self.tracker), 'id="trkRecords"')
        self.client.post(self.tracker, {'action': 'config_save', 'fields_text': 'Status'})
        self.tr.refresh_from_db()
        with patch('kb.tracker.threading.Thread'):
            self.assertEqual(backfill_async(self.tr), 1)
        with patch('kb.tracker_record_research.extract_record', return_value=({"Status":"Approved"},{})) as model:
            self.assertTrue(run_extraction(first.pk))
            model.assert_called_once()
            self.assertEqual(model.call_args.args[1].item_id, row.item_id)
            self.assertEqual(model.call_args.args[3], self.tr.fields)
        row.refresh_from_db()
        self.assertEqual(row.values, {'Status': 'Approved'})
        self.assertEqual(self.tr.rows.count(), 1)
        self.assertEqual(backfill_async(self.tr), 0)

    def test_upload_cannot_enable_or_reenable_a_tracker(self):
        self.tr.delete()
        names = ['request.txt', 'decision.txt']
        self.assertFalse(self.upload(names).json()['ok'])
        response = self.upload(names, enable_tracker='1').json()
        self.assertFalse(response['ok'])
        self.assertFalse(response['group_records'])
        self.assertFalse(KbTracker.objects.filter(kb=self.kb).exists())
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        key = str(uuid4())
        options = {'enable_tracker': '1', 'tracker_upload_key': key}
        self.assertTrue(self.upload(names, **options).json()['ok'])
        tracker.enabled = False
        tracker.save(update_fields=['enabled'])
        self.assertFalse(self.upload(names, **options).json()['ok'])
        self.assertFalse(self.upload(names, enable_tracker='1').json()['ok'])
        tracker.refresh_from_db()
        self.assertFalse(tracker.enabled)
        self.assertEqual(tracker.rows.get().item.documents.count(), 2)
        self.kb.table_query = True
        self.kb.save(update_fields=['table_query'])
        self.assertFalse(self.upload(names, enable_tracker='1').json()['ok'])
        tracker.refresh_from_db()
        self.assertFalse(tracker.enabled)

    def test_three_sources_become_one_searchable_record_with_links_and_one_summary_count(self):
        key = str(uuid4())
        names = ['材质报告.txt','强度报告.txt','合格证.txt']
        self.assertTrue(self.upload(names, tracker_upload_key=key).json()['ok'])
        self.assertTrue(self.upload(names, tracker_upload_key=key).json()['ok'])
        row = self.tr.rows.get()
        docs = list(row.item.documents.order_by('created_at'))
        self.assertEqual(len(docs), 3)
        with patch('kb.tracker_record_research.extract_record', return_value=({"材质":"Q355","强度":"470 MPa"},{})) as llm:
            self.complete(docs[0], '材料为 Q355')
            self.assertFalse(run_extraction(docs[0].pk))
            llm.assert_not_called()
            self.complete(docs[1], '强度 470 MPa')
            self.complete(docs[2], '合格证编号 C-88')
            self.assertTrue(run_extraction(docs[2].pk))
            self.assertFalse(run_extraction(docs[1].pk))
            self.assertEqual(llm.call_args.kwargs["name"],row.item.name)
            self.assertEqual(llm.call_args.args[1].item_id,row.item_id)
            self.assertCountEqual(llm.call_args.args[1].item.documents.values_list("original_name",flat=True),names)
            llm.assert_called_once()
        result = self.client.get(self.data,{'q':'B-17'}).json()
        self.assertEqual(result['total_matched'], 1)
        self.assertEqual(result['rows'][0]['document_name'], '轴承 B-17')
        full = self.client.get(self.data,{'kind':'record','row':row.pk}).json()
        self.assertEqual({source['name'] for source in full['sources']}, set(names))
        self.assertNotIn("append_url", full)
        self.assertContains(self.client.get(self.page), "data-append-document=", count=1)
        self.assertEqual(self.client.get(self.data,{'kind':'summary','op':'count'}).json()['total_matched'], 1)
        self.assertEqual(backfill_async(self.tr), 0)
        self.assertContains(self.client.get(self.tracker), '合格证.txt')
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(self.data).status_code, 404)
        self.assertEqual(self.client.get(full['sources'][0]['url']).status_code, 404)

    def test_legacy_append_to_single_row_updates_once_then_retries_require_review(self):
        from kb.views import _create_manual_document
        doc = _create_manual_document(self.kb, SimpleUploadedFile('original.pdf', b'source'), self.user)
        self.complete(doc, '材料为 Q355')
        row = TrackerRow.objects.create(tracker=self.tr, document=doc, status='done',values={'材质':'Q355','强度':''})
        response = self.upload(['合格证.txt'], record_mode='append', target_row=str(row.pk))
        self.assertTrue(response.json()['ok'])
        row.refresh_from_db(); doc.refresh_from_db()
        self.assertIsNone(row.document_id)
        self.assertEqual(doc.tracker_item_id, row.item_id)
        self.assertIsNotNone(row.append_requested_at)
        added = row.item.documents.exclude(pk=doc.pk).get()
        self.complete(added, '强度 470')
        with patch('kb.tracker_record_research.extract_record',return_value=({"材质":"Q355","强度":"470"},{})) as extract:
            self.assertTrue(run_extraction(added.pk))
            self.assertFalse(run_extraction(doc.pk))
            extract.assert_called_once()
        row.refresh_from_db()
        self.assertEqual((self.tr.rows.count(), row.status, row.values['强度']), (1, 'done', '470'))
        self.assertEqual(row.proposed_values, {})
        self.assertIsNone(row.append_requested_at)
        with patch("kb.tracker.run_extraction_async") as enqueue:
            self.client.post(self.tracker, {"action": "row_retry", "row_id": row.pk})
            enqueue.assert_called_once()
        with patch('kb.tracker_record_research.extract_record', return_value=({"材质":"Q355","强度":"520"}, {})):
            self.assertTrue(run_extraction(doc.pk))
        row.refresh_from_db()
        self.assertEqual(row.status,'proposed')
        self.assertEqual(row.values['强度'],'470')
        self.client.post(self.tracker,{'action':'row_confirm','row_id':row.pk,'choices':'{"强度":"new"}'})
        row.refresh_from_db()
        self.assertEqual((self.tr.rows.count(),row.status,row.values['强度']),(1,'done','520'))

    def test_document_append_retries_and_retains_manual_edits_and_omitted_values(self):
        self.tr.fields += [{"label": key} for key in ("审定", "备注", "批次", "长度")]
        self.tr.fields.append({"label": "明细", "type": "subtable", "auto": True,
                               "fields": [{"label": "项目", "type": "text"}]})
        self.tr.save(update_fields=["fields"])
        self.upload(["original.txt", "drawing.txt"])
        row = self.tr.rows.get()
        row.item.documents.update(status="completed")
        original = row.item.documents.get(original_name="original.txt")
        row.status = "done"
        row.values = {"材质": "Q235", "强度": "390", "审定": "人工确认", "备注": "",
                      "批次": "A", "长度": "2", "明细": '[{"项目":"焊缝"}]'}
        row.field_sources = {"审定": None, "备注": None, "批次": [{"doc_id": str(original.pk)}]}
        row.save()
        previous, sources = dict(row.values), dict(row.field_sources)
        options = {"record_mode": "append", "target_document": original.pk, "tracker_upload_key": str(uuid4())}
        self.assertTrue(self.upload(["decision.txt"], **options).json()["ok"])
        row.refresh_from_db()
        requested = row.append_requested_at
        self.assertIsNotNone(requested)
        added = row.item.documents.get(original_name="decision.txt")
        self.complete(added, "材质改为 Q355")
        with patch("kb.tracker_record_research.extract_record", side_effect=ValueError("model failed")):
            self.assertFalse(run_extraction(added.pk))
        row.refresh_from_db()
        self.assertEqual((row.status, row.values, row.append_requested_at), ("failed", previous, requested))
        updates = {"材质": "Q355", "审定": "AI", "备注": "自动添加", "批次": "  ", "长度": None, "明细": []}
        added_refs = [{"doc_id": str(added.pk)}]
        with patch("kb.tracker_record_research.extract_record",
                   return_value=(updates, dict.fromkeys(updates, added_refs))) as extract:
            self.assertTrue(run_extraction(added.pk))
            self.assertEqual(extract.call_args.args[4], previous)
        row.refresh_from_db()
        self.assertEqual(row.values, {**previous, "材质": "Q355"})
        self.assertEqual(row.field_sources, {**sources, "材质": added_refs})
        self.assertEqual((row.status, row.proposed_values, row.append_requested_at), ("done", {}, None))
        self.assertTrue(self.upload(["decision.txt"], **options).json()["ok"])
        row.refresh_from_db()
        self.assertEqual((row.status, row.append_requested_at, row.item.documents.count()), ("done", None, 3))

    def test_resume_after_retrying_failed_attachment_while_tracker_was_off(self):
        from kb.tracker import _queue_backfill

        self.upload(["material.txt"])
        row = self.tr.rows.get()
        original = row.item.documents.get()
        self.complete(original, "材质 Q235")
        row.status, row.values = "done", {"材质": "Q235"}
        row.save()
        self.tr.set_enabled(False)
        self.assertTrue(self.upload(["revision.txt"], record_mode="append", target_document=original.pk).json()["ok"])
        added = row.item.documents.get(original_name="revision.txt")
        Document.objects.filter(pk=added.pk).update(status="failed")
        source_failed(added)
        self.complete(added, "材质修订为 Q355")
        self.assertFalse(run_extraction(added.pk))
        self.tr.enabled = True
        self.tr.save(update_fields=["enabled"])
        self.assertEqual(len(_queue_backfill(self.tr.pk, reports_only=True)), 1)
        with patch("kb.tracker_record_research.extract_record", return_value=({"材质": "Q355"}, {})):
            self.assertTrue(run_extraction(added.pk))
        row.refresh_from_db()
        self.assertEqual((row.status, row.values["材质"], row.append_requested_at), ("done", "Q355", None))

    def test_remote_revision_does_not_finish_an_append_while_tracking_is_off(self):
        from kb.sharepoint_sync import _transfer_tracker_records
        from kb.tracker import _queue_backfill
        from kb.views import _create_manual_document

        self.upload(["original.txt"])
        row = self.tr.rows.get()
        original = row.item.documents.get()
        self.complete(original, "材质 Q235")
        row.status, row.values = "done", {"材质": "Q235"}
        row.save()
        self.tr.set_enabled(False)
        self.assertTrue(self.upload(["extra.txt"], record_mode="append", target_document=original.pk).json()["ok"])
        self.complete(row.item.documents.get(original_name="extra.txt"), "强度 470 MPa")
        replacement = _create_manual_document(self.kb, SimpleUploadedFile("new.txt", b"revised"), self.user)
        self.complete(replacement, "材质 Q355")
        _transfer_tracker_records(original, replacement)
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        self.assertIsNotNone(row.append_requested_at)
        self.assertEqual(row.item.documents.count(), 2)
        self.tr.enabled = True
        self.tr.save(update_fields=["enabled"])
        self.assertEqual(len(_queue_backfill(self.tr.pk, reports_only=True)), 1)
        result = {"材质": "Q355", "强度": "470 MPa"}
        with patch("kb.tracker_record_research.extract_record", return_value=(result, {})):
            self.assertTrue(run_extraction(replacement.pk))
        row.refresh_from_db()
        self.assertEqual((row.status, row.values, row.append_requested_at), ("done", result, None))

    def test_failed_or_foreign_group_does_not_leave_partial_uploads(self):
        self.assertFalse(self.upload(['valid.txt','bad.exe']).json()['ok'])
        self.assertFalse(TrackerItem.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(any(p.is_file() for p in self.root.rglob('*')))
        other = KnowledgeBase.objects.create(name='Elsewhere',slug='elsewhere',is_folder=True,created_by=self.reader)
        other_tr = KbTracker.objects.create(kb=other,enabled=True)
        other_row = TrackerRow.objects.create(tracker=other_tr)
        self.assertFalse(self.upload(['certificate.txt'], record_mode='append',target_row=other_row.pk).json()['ok'])
        self.upload(['material.txt','certificate.txt'])
        row=self.tr.rows.get()
        first,second = row.item.documents.all()
        self.complete(first,'material')
        Document.objects.filter(pk=second.pk).update(status='failed')
        source_failed(second)
        row.refresh_from_db()
        self.assertEqual(row.status,'failed')
        self.assertTrue(self.upload(['additional.txt'], record_mode='append', target_row=row.pk).json()['ok'])
        added = row.item.documents.get(original_name='additional.txt')
        self.complete(added, 'extra material')
        with patch('kb.tracker_record_research.extract_record') as llm:
            self.assertFalse(run_extraction(added.pk))
            row.refresh_from_db()
            self.assertEqual(row.status, 'failed')
            self.assertIn(second.original_name, row.error)
            self.assertFalse(run_extraction(first.pk))
            llm.assert_not_called()
        self.complete(second,'certificate')
        with patch('kb.tracker_record_research.extract_record',return_value=({},{})):
            self.assertTrue(run_extraction(second.pk))
        with patch('kb.tracker.run_extraction_async'), self.captureOnCommitCallbacks(execute=True):
            second.delete()
            added.delete()
        row.refresh_from_db()
        self.assertEqual(row.status,'pending')
        first.delete()
        self.assertFalse(self.tr.rows.exists())

    def test_supplement_during_single_file_extraction_discards_stale_result(self):
        from kb.views import _create_manual_document

        doc = _create_manual_document(self.kb, SimpleUploadedFile("application.txt", b"original"), self.user)
        self.complete(doc, "old")
        row = self.tr.rows.create(document=doc)

        def add_source(*args, **kwargs):
            result = self.upload(["signed.txt"], record_mode="append", target_document=doc.pk).json()
            self.assertTrue(result["ok"], result)
            return {"材质": "stale"}

        with patch("kb.tracker._extract_document", side_effect=add_source) as extract:
            self.assertFalse(run_extraction(doc.pk))
            extract.assert_called_once()
        saved = self.tr.rows.get()
        self.assertEqual((saved.pk, saved.status, saved.values), (row.pk, "pending", {}))
        self.assertEqual(saved.item.documents.count(), 2)

    def test_append_during_extraction_discards_earlier_result(self):
        self.upload(['first.txt'])
        row = self.tr.rows.get()
        doc = row.item.documents.get()
        self.complete(doc, 'first')
        def change_sources(*args,**kwargs):
            self.upload(['second.txt'],record_mode='append',target_row=row.pk)
            return {"材质":"old"},{}
        with patch('kb.tracker_record_research.extract_record',side_effect=change_sources):
            self.assertFalse(run_extraction(doc.pk))
        row.refresh_from_db()
        self.assertEqual((row.status,row.values),('pending',{}))
        self.assertEqual(self.tr.rows.count(), 1)

    def test_restart_and_backfill_schedule_one_extraction_per_ready_item(self):
        from kb.tracker_items import resume_ready_items
        self.upload(['material.txt', 'strength.txt'])
        row = self.tr.rows.get()
        first, second = row.item.documents.order_by('created_at')
        self.complete(first, 'alloy')
        with patch('kb.tracker.run_extraction_async') as enqueue:
            resume_ready_items()
            enqueue.assert_not_called()
            self.complete(second, '470 MPa')
            resume_ready_items()
            enqueue.assert_called_once()
            self.assertIn(enqueue.call_args.args[0], {first.pk, second.pk})
        # Deleting just the extracted summary preserves the original group.
        row.delete()
        with patch('kb.tracker.threading.Thread') as worker:
            self.assertEqual(backfill_async(self.tr), 1)
            worker.return_value.start.assert_called_once()
        with patch('kb.tracker_record_research.extract_record', return_value=({},{})):
            self.assertTrue(run_extraction(first.pk))
        self.assertEqual(self.tr.rows.get().item.documents.count(), 2)

    def test_restricted_source_hides_whole_summary_from_page_export_and_agent(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from kb import access
        from kb.tracker_query import TrackerQuery
        self.upload(['open.txt', 'second-open.txt', 'internal.txt'])
        row = self.tr.rows.get()
        self.tr.fields += [{'label': '摘要'}]
        self.tr.save(update_fields=['fields'])
        row.status, row.values = TrackerRow.Status.DONE, {'材质': 'restricted-value', '摘要': '整组的受限摘要。'}
        row.save()
        self.kb.visibility = 'shared'
        self.kb.save(update_fields=['visibility'])
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(self.data).json()['total_matched'], 1)
        self.assertNotIn("append_url", self.client.get(self.data, {'kind':'record','row':row.pk}).json())
        open_url = reverse('kb:document_html', args=[row.item.documents.get(original_name='open.txt').pk])
        status_url = reverse('kb:doc_status', args=[self.kb.slug])
        snapshot = self.client.get(status_url, {'listing': '1'}).json()
        self.assertEqual(snapshot['list_count'], 1)
        self.assertIn('整组的受限摘要。', snapshot['rows_html'])
        self.assertNotIn('class="record-controls"', snapshot['rows_html'])
        self.assertContains(self.client.get(open_url), 'internal.txt')
        hidden = row.item.documents.get(original_name='internal.txt').kb
        hidden.department = 'RSE'
        hidden.save(update_fields=['department'])
        documents = self.client.get(self.page)
        self.assertEqual(documents.context['doc_list_count'], 2)
        self.assertTrue(all(entry.record_name is None for entry in documents.context['document_entries']))
        delta = self.client.get(status_url, {'listing': '1', 'cursor': snapshot['cursor']}).json()
        self.assertEqual(delta['removed'], [f'record-{row.item_id}'])
        self.assertNotIn('internal.txt', delta['rows_html'])
        self.assertNotIn('整组的受限摘要。', delta['rows_html'])
        reader = self.client.get(open_url)
        self.assertNotContains(reader, row.item.name)
        self.assertNotContains(reader, 'internal.txt')
        self.assertNotContains(reader, 'id="recordFilesLabel"')
        self.assertEqual(self.client.get(self.data).json()['total_matched'], 0)
        self.assertEqual(self.client.get(self.data, {'kind':'record','row':row.pk}).status_code, 404)
        self.assertNotContains(self.client.get(self.tracker), 'restricted-value')
        result = self.client.get(self.tracker, {'xlsx':1})
        sheet = load_workbook(BytesIO(result.content), read_only=True).active
        self.assertEqual(sheet.max_row, 1)
        query = TrackerQuery(lambda library: access.kb_accessible(self.reader, library))
        self.assertEqual(query.preview(self.kb.slug)['tables'][0]['row_count'], 0)
        self.assertEqual(query.lookup(kb_slug=self.kb.slug)['total_matched'], 0)

    @staticmethod
    def archive(name, members):
        stream = BytesIO()
        with ZipFile(stream, 'w', compression=ZIP_DEFLATED) as package:
            for path, content in members:
                # A retry of the same upload has identical bytes even across a clock tick.
                package.writestr(ZipInfo(path), content, compress_type=ZIP_DEFLATED)
        return SimpleUploadedFile(name, stream.getvalue(), content_type='application/zip')

    def post_files(self, files, **fields):
        with patch('kb.pipeline.process_document_async'), self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.page, {'file': files, **fields}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def assert_record_files(self, response, names, *, existing=()):
        self.assertEqual(response.status_code, 200, response.content[:500])
        result = response.json()
        self.assertTrue(result['ok'], result)
        item = self.tr.rows.get().item
        self.assertEqual(result['item_id'], item.pk)
        docs = item.documents.all()
        self.assertCountEqual(docs.values_list('original_name', flat=True), [*existing, *names])
        for name in (names[0], names[-1]):
            self.assertEqual(Path(docs.get(original_name=name).file.path).read_bytes(), name.encode())

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_group_over_100_files_in_one_request(self):
        names = [f'part-{i:03}.txt' for i in range(101)]
        self.assert_record_files(self.upload(names), names)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_append_over_100_files_in_one_request(self):
        self.assertTrue(self.upload(['original.txt']).json()['ok'])
        row = self.tr.rows.get()
        names = [f'addition-{i:03}.txt' for i in range(101)]
        response = self.upload(names, record_mode='append', target_row=row.pk)
        self.assert_record_files(response, names, existing=['original.txt'])
        self.assertEqual(self.tr.rows.get().item_id, row.item_id)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_batch_key_does_not_collapse_same_sized_archives_in_different_folders(self):
        key = str(uuid4())
        def upload(label):
            file = self.archive("files.zip", [("part.txt", label)])
            return self.post_files([file], tracker_upload_key=key, relative_path=f"{label}/files.zip").json()
        a, b = upload("A"), upload("B")
        self.assertTrue(a["ok"] and b["ok"])
        self.assertNotEqual(a["item_id"], b["item_id"])
        self.assertEqual(self.tr.rows.count(), 2)
        self.assertEqual(Document.objects.filter(tracker_item__tracker=self.tr).count(), 2)

    def test_archive_over_100_files_creates_one_record(self):
        names = [f'sheet-{i:03}.txt' for i in range(101)]
        archive = self.archive('drawings.zip', [(name, name.encode()) for name in names])
        self.assert_record_files(self.post_files([archive]), names)

    def test_archives_default_to_separate_named_records_and_retries_are_idempotent(self):
        token = str(uuid4())
        def packages():
            return [
                self.archive('春季活动.ZIP', [('方案/说明.txt', '初稿'), ('现场/说明.txt', '实录'),
                                         ('__MACOSX/._说明.txt', 'metadata'), ('.DS_Store', 'metadata')]),
                self.archive('项目复盘.zip', [('会议纪要.md', '决议')]),
            ]
        result = self.post_files(packages(), tracker_upload_key=token).json()
        self.assertTrue(result['ok'])
        self.assertEqual(self.post_files(packages(), tracker_upload_key=token).json(), result)
        self.assertEqual(self.tr.rows.count(), 2)
        sources = self.tr.items.get(name='春季活动').documents.all()
        self.assertEqual({d.original_name: Path(d.file.path).read_text() for d in sources},
                         {'方案 — 说明.txt': '初稿', '现场 — 说明.txt': '实录'})
        self.assertEqual(self.tr.items.get(name='项目复盘').documents.get().original_name, '会议纪要.md')

    def test_zip_with_slides_preserves_types_and_rejects_oversized_presentations_atomically(self):
        data = pptx_bytes('Inspection summary')
        members = [('Notes.txt', 'Agenda'), ('Meeting.v1.PPTX', data), ('archive.ppt', ppt_payload())]
        with patch('kb.tracker_archives.PPT_MAX_BYTES', len(data) - 1):
            result = self.post_files([self.archive('Minutes.zip', members)]).json()
            self.assertFalse(result['ok'])
            self.assertFalse(Document.objects.exists())
        result = self.post_files([self.archive('Minutes.zip', members)]).json()
        self.assertTrue(result['ok'], result)
        documents = self.tr.items.get(name='Minutes').documents
        self.assertEqual(documents.count(), 3)
        self.assertEqual(documents.get(file_type='ppt').original_name, 'archive.ppt')
        deck = documents.get(file_type='pptx')
        self.assertEqual(deck.original_name, 'Meeting.v1.PPTX')
        self.assertEqual(Path(deck.file.path).read_bytes(), data)

    def test_zip_can_supplement_or_be_grouped_with_loose_files(self):
        result = self.post_files([self.archive('申请.zip', [('说明.txt', '用途')]),
                                  SimpleUploadedFile('预算.txt', b'cost')],
                                 record_mode='group', item_name='培训申请', tracker_upload_key=str(uuid4())).json()
        self.assertTrue(result['ok'])
        row = self.tr.rows.get()
        result = self.post_files([self.archive('后补材料.zip', [('回执.md', '已批准')])],
                                 record_mode='append', target_row=row.pk, tracker_upload_key=str(uuid4())).json()
        self.assertEqual(result['item_id'], row.item_id)
        self.assertEqual(row.item.name, '培训申请')
        self.assertEqual(row.item.documents.count(), 3)
        self.assertEqual(self.tr.rows.count(), 1)

    def test_invalid_archive_has_no_partial_sources_or_rows(self):
        for package in [self.archive('空.zip', [('.DS_Store', '')]),
                        SimpleUploadedFile('损坏.zip', b'unreadable'),
                        self.archive('不支持.zip', [('说明.txt', '材料'), ('附件.xyz', '附件')])]:
            with self.subTest(package=package.name):
                result = self.post_files([self.archive('第一个.zip', [('日程.txt', '日程')]), package]).json()
                self.assertFalse(result['ok'])
                self.assertFalse(self.tr.items.exists())
                self.assertFalse(Document.objects.exists())
        with patch('kb.tracker_archives.MAX_BYTES', 1024):
            self.assertFalse(self.post_files([self.archive('过大.zip', [('资料.txt', 'a' * 1025)])]).json()['ok'])
        self.assertFalse(any(path.is_file() for path in self.root.rglob('*')))

    def test_archive_requires_tracker_and_write_access(self):
        self.client.force_login(self.reader)
        self.assertEqual(self.post_files([self.archive('私有.zip', [('说明.txt', '内容')])]).status_code, 404)
        self.client.force_login(self.user)
        self.tr.enabled = False
        self.tr.save(update_fields=['enabled'])
        self.assertFalse(self.post_files([self.archive('普通库.zip', [('说明.txt', '内容')])]).json()['ok'])
        self.assertFalse(self.tr.items.exists())

    def test_group_excerpt_matches_python_with_unequal_unicode_documents(self):
        from kb.tracker import _MAX_CONTENT_CHARS, _md_head_tail
        from kb.tracker_items import group_text
        self.upload(['short.txt', 'middle.txt', 'long.txt', 'longer.txt'])
        item = self.tr.items.get()
        bodies = ['摘要🙂', '中段😀' * 900 + '\x00' + '合约' * 300, '甲🌱乙🙂丙' * 9000, '𝄞結尾' * 24000]
        docs = list(item.documents.order_by('created_at', 'pk'))
        for doc, text in zip(docs, bodies):
            self.complete(doc, text)
        headers = [f'\n【来源 {i}：{doc.original_name}】\n' for i, doc in enumerate(docs, 1)]
        remaining = _MAX_CONTENT_CHARS - sum(map(len, headers))
        parts = [''] * len(docs)
        for pos, i in enumerate(sorted(range(len(bodies)), key=lambda k: len(bodies[k]))):
            share = remaining // (len(docs) - pos)
            body = bodies[i] if len(bodies[i]) <= share else _md_head_tail(bodies[i], share - 24)
            parts[i] = headers[i] + body
            remaining -= len(body)
        self.assertEqual(group_text(item), ''.join(parts))
