import base64
import io
import json
import tempfile
import uuid
from datetime import timedelta
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from kb import sharepoint_sync as sync
from kb.models import Document, KbTracker, KnowledgeBase, SharePointFile, SharePointRun, SharePointSource, TrackerItem, TrackerRow
from kb.sharepoint_client import FolderClient, FolderError, flow_url, form_config, folder_head, only_files, pack, remote_file, run_cap, selection, unpack
from kb.tests.presentation_samples import pptx_bytes
from kb.tests.test_ppt_binary import ppt_payload

LIST = "https://sample.environment.api.powerplatform.com/powerautomate/automations/direct/workflows/abc/triggers/manual/paths/invoke?api-version=1"
READ = LIST.replace("/abc/", "/def/")
CONFIG = {"list_url": LIST, "content_url": READ, "layout": "separate", "secret": "test-only"}
ROW = {"Id": "file-1", "Name": "terms.txt", "Path": "/Contracts/terms.txt", "ETag": "v1", "Size": 5}
SP = {"ID": 7, "{Identifier}": "library%2Fold", "{FilenameWithExtension}": "terms.txt", "{IsFolder}": False,
      "{FullPath}": "Shared Documents/Contracts/terms.txt", "{VersionNumber}": "2.0"}


def reply(value, status=200):
    if isinstance(value, bytes):
        return status, {"content-type": "application/octet-stream"}, value
    return status, {"content-type": "application/json"}, json.dumps(value).encode()


class ClientTests(SimpleTestCase):
    def test_presentation_format_and_size_checks_for_native_and_wrapped_responses(self):
        client = FolderClient(CONFIG, "bearer")
        for provider, name, raw in [
            ("onedrive", "Legacy.PPT", ppt_payload()),
            ("sharepoint", "Report.PPTX", pptx_bytes("Opening hours")),
        ]:
            with self.subTest(provider=provider):
                file = remote_file({"Id": "file", "Name": name}, provider)
                self.assertTrue(file.supported)
                self.assertFalse(remote_file({"Id": "temp", "Name": "~$" + name}, provider).supported)
                self.assertEqual(file.max_bytes, 100 * 1024 * 1024)
                file.check_size(file.max_bytes)
                with self.assertRaisesRegex(FolderError, "100 MB"):
                    file.check_size(file.max_bytes + 1)
                with patch("kb.sharepoint_client.read_url", side_effect=[
                        reply(raw), reply(base64.b64encode(raw)), reply(b"wrong file")]):
                    self.assertEqual(client.content(file), raw)
                    self.assertEqual(client.content(file), raw)
                    with self.assertRaises(FolderError):
                        client.content(file)
                # A listing can omit Size. Check the actual content after decoding.
                with patch("kb.sharepoint_client.PPT_MAX_BYTES", len(raw) - 1), \
                        patch("kb.sharepoint_client.read_url", return_value=reply(base64.b64encode(raw))):
                    with self.assertRaisesRegex(FolderError, "100 MB"):
                        client.content(file)

    def test_scope_native_metadata_and_cursor_stay_on_same_endpoint(self):
        client = FolderClient(CONFIG, "bearer")
        more = {**ROW, "Id": "other", "Path": "/Contracts-old/else.txt"}
        with patch("kb.sharepoint_client.read_url", side_effect=[
                reply({"value": [ROW, {"IsFolder": True}], "nextCursor": "cursor-2"}), reply({"value": [more]})]) as http:
            files = client.listing("onedrive", "Contracts")
        self.assertEqual([file.name for file in files.values()], ["terms.txt"])
        self.assertEqual([(c.args[0], c.kwargs["json_body"]) for c in http.call_args_list], [(LIST, {}), (LIST, {"cursor": "cursor-2"})])

    def test_partial_malformed_duplicate_and_cycle_are_errors(self):
        for pages in ([{"value": [ROW], "@odata.nextLink": "https://outside.invalid"}], [{"value": [ROW], "hasMore": True}],
                      [{"value": [ROW], "nextCursor": "p"}, {"value": [], "nextCursor": "p"}],
                      [{"value": [ROW, {**ROW, "Name": "conflict.txt"}]}], [{"error": "broken"}]):
            with self.subTest(pages=pages), patch("kb.sharepoint_client.read_url", side_effect=list(map(reply, pages))) as http:
                with self.assertRaises(FolderError):
                    FolderClient(CONFIG, "bearer").listing("onedrive", "")
                self.assertTrue(all(c.args[0] == LIST for c in http.call_args_list))

    def test_sharepoint_identifier_can_change_without_duplicate(self):
        before = remote_file(SP, "sharepoint")
        after = remote_file({**SP, "{Identifier}": "library%2Fnew", "{FilenameWithExtension}": "new.txt"}, "sharepoint")
        self.assertEqual(before.key, after.key)
        self.assertNotEqual(before.version, after.version)
        with patch("kb.sharepoint_client.read_url", return_value=reply({"$content": base64.b64encode(b"hello").decode()})) as http:
            self.assertEqual(FolderClient(CONFIG, "bearer").content(after), b"hello")
            self.assertEqual(http.call_args.kwargs["json_body"], {"operation": "content", "id": "library%2Fnew", "itemId": 7})

    def test_library_local_ids_are_scoped_but_signature_rotation_preserves_identity(self):
        def key(url):
            with patch("kb.sharepoint_client.read_url", return_value=reply([SP])):
                return next(iter(FolderClient({**CONFIG, "list_url": url}, "bearer").listing("sharepoint", "")))
        self.assertEqual(key(LIST), key(LIST + "&signature=rotated"))
        self.assertNotEqual(key(LIST), key(READ))

    def test_never_ingest_listing_login_page_or_truncated_content(self):
        file = remote_file(ROW, "onedrive")
        for result in (reply({"value": [ROW]}), reply(b'{"value":[]}'), reply({"$content": "."}), reply(b"hi"),
                       (200, {"content-type": "text/html"}, b"hello"), reply({}, status=202)):
            with self.subTest(result=result), patch("kb.sharepoint_client.read_url", return_value=result), self.assertRaises(FolderError):
                FolderClient(CONFIG, "bearer").content(file)

    def test_app_tokens_are_scoped_cached_and_renewed(self):
        config = {**CONFIG, "tenant_id": str(uuid.uuid4()), "client_id": str(uuid.uuid4())}
        token = {"access_token": "temporary", "expires_in": 300}
        with patch("kb.sharepoint_client.read_url", side_effect=[reply(token), reply([]), reply([]), reply(token), reply([])]) as http:
            client = FolderClient(config, "application")
            client.listing("onedrive", ""); client.listing("onedrive", "")
            client.expires = 0
            client.listing("onedrive", "")
        auth = http.call_args_list[0]
        self.assertEqual(auth.args[0], f"https://login.microsoftonline.com/{config['tenant_id']}/oauth2/v2.0/token")
        self.assertEqual(auth.kwargs["form_body"]["scope"], "https://service.flow.microsoft.com//.default")
        self.assertEqual(http.call_args_list[1].kwargs["headers"], {"Authorization": "Bearer temporary"})
        self.assertEqual([c.args[0] for c in http.call_args_list].count(auth.args[0]), 2)

    def test_reject_non_workflow_urls_and_private_hosts(self):
        for url in ("http://127.0.0.1", LIST.replace("sample.", "evil.invalid/"), LIST.replace("https:", "http:"),
                    LIST.replace("/paths/invoke", "/admin"), LIST.replace("sample.", "x@sample.")):
            with self.subTest(url=url), self.assertRaises(FolderError):
                flow_url(url)

    def test_only_files_normalizes_and_validates_the_selection(self):
        self.assertEqual(only_files("Keep.csv\n /Sub/Other.pdf \nkeep.CSV\n\n"), ["Keep.csv", "Sub/Other.pdf"])
        self.assertEqual(only_files("", ["keep.csv"]), [])                      # 清空：恢复同步全部文件
        self.assertEqual(only_files(None, ["keep.csv"]), ["keep.csv"])         # 没带这一栏：保留已存的
        self.assertEqual(selection({"only": ["/A/b.pdf"]}), {"a/b.pdf"})
        with self.assertRaises(FolderError):
            only_files("bad\x1fname")
        with self.assertRaises(FolderError):
            only_files("\n".join(f"f{number}.pdf" for number in range(501)))

    def test_run_cap_is_a_whole_number_or_nothing(self):
        self.assertEqual(run_cap(" 20 "), 20)
        self.assertEqual(run_cap("", 20), None)      # 清空：不限制
        self.assertEqual(run_cap(None, 20), 20)      # 没带这一栏：保留已存的
        for value in ("0", "501", "2.5", "abc", "２０", "-1"):
            with self.subTest(value=value), self.assertRaises(FolderError):
                run_cap(value)

    def test_folder_head_is_the_first_two_levels_of_a_listed_file(self):
        def head(path, name="terms.txt"):
            return folder_head(remote_file({**ROW, "Path": path, "Name": name}, "onedrive"))
        self.assertEqual(head("/Contracts/terms.txt"), "Contracts")
        self.assertEqual(head("Site/GE&T/Standards/DS-001.pdf", "DS-001.pdf"), "Site/GE&T")
        self.assertEqual(head("/Contracts"), "Contracts")            # 路径不含文件名：整个路径就是文件夹
        self.assertEqual(head("terms.txt"), "(根目录)")
        self.assertEqual(head(""), "(根目录)")

    def test_bare_base64_text_is_the_file_body(self):
        """工作流的「响应」直接回文件的 base64()（text/plain）时按正文解码：正文本身永远优先，
        只有解出来正是这个文件（签名、大小都对）才采用；解出来不对、HTML 页面照旧报错。"""
        binary = b"%PDF-1.7\nfixture\x00\xff"
        file = remote_file({**ROW, "Name": "memo.pdf", "Size": len(binary)}, "onedrive")

        def call(raw, mime="text/plain; charset=utf-8"):
            with patch("kb.sharepoint_client.read_url", return_value=(200, {"content-type": mime}, raw)):
                return FolderClient(CONFIG, "bearer").content(file)

        wrapped = base64.b64encode(binary).decode()
        self.assertEqual(call(base64.b64encode(binary) + b"\r\n"), binary)       # 末尾有换行
        self.assertEqual(call("\n".join(wrapped[offset:offset + 4] for offset in range(0, len(wrapped), 4)).encode()), binary)
        self.assertEqual(call(binary), binary)                                   # 原始文件字节照旧
        with self.assertRaises(FolderError):
            call(base64.b64encode(b"not a pdf at all"))                          # 解出来不是 PDF
        with self.assertRaises(FolderError):
            call(base64.b64encode(binary + b"x"))                                # 解出来大小对不上
        with self.assertRaises(FolderError):
            call(binary, mime="text/html")                                       # HTML 页面仍然拒绝

    def test_entra_default_reads_originals_from_both_workflow_layouts(self):
        ids = {"sp_tenant_id": str(uuid.uuid4()), "sp_client_id": str(uuid.uuid4())}
        token = {"access_token": "app-token", "expires_in": 300}
        for provider, row in (("sharepoint", {**SP, "FileSize": 5}), ("onedrive", ROW)):
            for layout, content_url in (("single", LIST), ("separate", READ)):
                with self.subTest(provider=provider, layout=layout):
                    fields, config = form_config({**ids, "sp_secret": "app-secret", "sp_provider": provider,
                                                  "sp_list_url": LIST, "sp_content_url": READ, "sp_layout": layout})
                    self.assertEqual((fields["auth_mode"], fields["provider"]), ("application", provider))
                    with patch("kb.sharepoint_client.read_url", side_effect=[reply(token), reply([row]), reply(b"hello")]) as http:
                        client = FolderClient(config, fields["auth_mode"])
                        file, = client.listing(provider, "").values()
                        self.assertEqual(client.content(file), b"hello")
                    self.assertEqual([call.args[0] for call in http.call_args_list[1:]], [LIST, content_url])
                    for call in http.call_args_list[1:]:
                        self.assertEqual(call.kwargs["headers"], {"Authorization": "Bearer app-token"})


class SyncTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media", MD_ROOT=root / "md", CHROMA_ROOT=root / "chroma"))
        self.owner = get_user_model().objects.create_user("library-owner")
        self.kb = KnowledgeBase.objects.create(name="Contracts", slug="contracts", purpose="sharepoint", created_by=self.owner,
                                               is_folder=True, visibility="individual")
        self.source = SharePointSource.objects.create(kb=self.kb, provider="onedrive", auth_mode="bearer", connection=pack(CONFIG),
                                                      enabled=True, next_run_at=timezone.now(), requested="initial")
        self.client.force_login(self.owner)
        self.queue = self.enterContext(patch("kb.pipeline.process_document_async"))
        self.enterContext(patch("kb.sharepoint_sync.wake"))
        self.enterContext(patch("kb.retriever.reset_kb_collection"))
        self.enterContext(patch("kb.keyword_index.delete_kb"))
        self.enterContext(patch("kb.document_outline.discard_index"))

    def scan(self, *responses):
        SharePointSource.objects.filter(pk=self.source.pk).update(next_run_at=timezone.now())
        with patch("kb.sharepoint_client.read_url", side_effect=responses) as http, self.captureOnCommitCallbacks(execute=True):
            run = sync.execute(self.source.pk)
        return run, http

    def index(self, doc, *, descriptions=False):
        # Publish through the normal document pipeline using real local text extraction.
        from kb.pipeline import _process_document
        with patch("kb.pipeline.run_indexing", return_value=1), patch("kb.document_outline.document_index"), \
                (nullcontext() if descriptions else patch("kb.descriptions.enqueue_import")), patch("kb.tracker.run_extraction_async"), self.captureOnCommitCallbacks(execute=True):
            _process_document(str(doc.pk))
        doc.refresh_from_db()
        self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)

    def test_workbook_override_follows_remote_replacement_without_duplicate_rows(self):
        one = b'Name,Time\nCastle,08:00\n'
        two = b'Name,Time\nCastle,09:00\nRiver,10:00\n'
        record = {**ROW, 'Name': 'hours.csv', 'Path': '/Contracts/hours.csv', 'Size': len(one)}
        self.scan(reply([record]), reply(one))
        source_file = self.source.files.get()
        first = source_file.pending
        url = reverse('kb:doc_spreadsheet_mode', args=[self.kb.slug, first.pk])
        self.assertEqual(self.client.post(url, {'spreadsheet_mode':'rows'}).status_code, 200)
        self.index(first)
        self.assertEqual(first.tracker_rows.get().values['Time'], '08:00')
        self.scan(reply([{**record, 'ETag':'v2', 'Size':len(two)}]), reply(two))
        source_file.refresh_from_db()
        second = source_file.pending
        self.assertEqual(second.spreadsheet_mode, 'rows')
        self.index(second)
        source_file.refresh_from_db()
        self.assertEqual(source_file.current_id, second.pk)
        self.assertCountEqual(second.tracker_rows.values_list('values__Time', flat=True), ['09:00','10:00'])
        self.assertFalse(TrackerRow.objects.filter(document_id=first.pk).exists())

    def test_full_lifecycle_updates_safely_and_never_touches_manual_files(self):
        run, _ = self.scan(reply({"value": [ROW, {**ROW, "Id": "exe", "Name": "a.exe"}]}), reply(b"hello"))
        self.assertEqual((run.status, run.trigger, run.counts["created"], run.counts["skipped"]), ("done", "initial", 1, 1))
        item = self.source.files.get()
        first = item.pending
        self.queue.assert_called_once_with(first.pk)
        self.index(first)
        self.assertIn("hello", first.md_content)
        run, http = self.scan(reply({"value": [ROW]}))
        self.assertEqual((run.counts["unchanged"], http.call_count), (1, 1))
        newer = {**ROW, "ETag": "v2", "Name": "renewal.txt"}
        run, _ = self.scan(reply({"value": [newer]}), reply(b"world"))
        item.refresh_from_db()
        self.assertEqual((run.counts["updated"], item.current.pk), (1, first.pk))
        second = item.pending
        second.status = Document.Status.FAILED; second.save(update_fields=["status"])
        run, http = self.scan(reply({"value": [newer]}))
        self.assertEqual((run.counts["retried"], http.call_count), (1, 1))
        item.refresh_from_db()
        self.assertEqual(item.current, first)
        self.index(second)
        item.refresh_from_db()
        self.assertEqual(item.current.original_name, "renewal.txt")
        self.assertFalse(Document.objects.filter(pk=first.pk).exists())
        self.assertFalse(first.file.storage.exists(first.file.name))
        manual = Document.objects.create(kb=self.kb, original_name="manual.txt")
        run, _ = self.scan(reply({"value": []}))
        self.assertTrue(Document.objects.filter(pk=second.pk).exists())
        self.source.mirror_deletes = True; self.source.save(update_fields=["mirror_deletes"])
        run, _ = self.scan(reply({"value": [], "nextLink": "https://elsewhere.invalid/next"}))
        self.assertEqual(run.status, "failed")
        self.assertTrue(Document.objects.filter(pk=second.pk).exists())
        run, _ = self.scan(reply({"value": []}))
        self.assertEqual((run.counts["removed"], self.source.files.count()), (1, 0))
        self.assertTrue(Document.objects.filter(pk=manual.pk).exists())

    def test_pinned_digest_follows_only_the_published_revision_of_the_same_remote_file(self):
        from kb.digest_libraries import create_plan
        other = KnowledgeBase.objects.create(name='Other', slug='other', created_by=self.owner, visibility='individual')
        self.scan(reply([ROW]), reply(b"first"))
        first = self.source.files.get().pending
        self.index(first)
        key = str(self.kb.pk)
        # An unrelated file with exactly the same filename must not be remapped.
        sibling = KnowledgeBase.objects.create(name='Manual', slug='manual-other', parent=self.kb)
        same_name = Document.objects.create(kb=sibling, original_name=first.original_name,
                                            status='completed', md_content='unrelated')
        unrelated = create_plan(self.owner, [self.kb, other], 'Manual terms', 'Check terms', ['Value'], 7,
                                '0 8 * * *', 'Asia/Shanghai', document_ids={key: [str(same_name.pk)]})
        plan = create_plan(self.owner, [self.kb, other], 'Overview', 'Check terms', ['Value'], 7,
                           '0 8 * * *', 'Asia/Shanghai', document_ids={key: [str(first.pk)]})
        self.scan(reply([{**ROW, "ETag": "v2"}]), reply(b"later"))
        second = self.source.files.get().pending
        plan.refresh_from_db()
        self.assertEqual(plan.spec['document_ids'], {key: [str(first.pk)]})
        self.index(second)
        plan.refresh_from_db()
        self.assertEqual(plan.spec['document_ids'], {key: [str(second.pk)]})
        unrelated.refresh_from_db()
        self.assertEqual(unrelated.spec['document_ids'], {key: [str(same_name.pk)]})

    def test_replacement_keeps_corrected_record_and_proposes_changes(self):
        from kb.tracker import run_extraction
        tracker = KbTracker.objects.create(kb=self.kb, fields=[{"label": "Expiry"}], enabled=True)
        self.scan(reply([ROW]), reply(b"first"))
        first = self.source.files.get().pending
        self.index(first)
        row = TrackerRow.objects.create(tracker=tracker, document=first, status="done",
                                        values={"Expiry": "2030"}, field_sources={"Expiry": None})
        self.scan(reply([{**ROW, "ETag": "v2"}]), reply(b"later"))
        second = self.source.files.get().pending
        self.index(second)
        row.refresh_from_db()
        self.assertEqual((row.document_id, row.status, row.values, row.field_sources),
                         (second.pk, "pending", {"Expiry": "2030"}, {"Expiry": None}))
        with patch("kb.tracker._llm_invoke", return_value='{"Expiry":"2031"}'):
            self.assertTrue(run_extraction(second.pk))
        row.refresh_from_db()
        self.assertEqual((row.status, row.values, row.proposed_values),
                         ("proposed", {"Expiry": "2030"}, {"Expiry": "2031"}))

    def test_retired_revision_cannot_fail_the_new_extraction(self):
        from kb.tracker import run_extraction
        tracker = KbTracker.objects.create(kb=self.kb, fields=[{"label": "Expiry"}], enabled=True)
        self.scan(reply([ROW]), reply(b"first"))
        old = self.source.files.get().pending
        self.index(old)
        row = TrackerRow.objects.create(tracker=tracker, document=old, status="pending", values={"Expiry": "2030"})
        self.scan(reply([{**ROW, "ETag": "v2"}]), reply(b"later"))
        new = self.source.files.get().pending

        def replace_during_model_call(prompt):
            self.index(new)
            # Another worker claimed the carried-over row before the first model reply arrived.
            TrackerRow.objects.filter(pk=row.pk).update(status="running", updated_at=timezone.now())
            return '{"Expiry":"1990"}'

        with patch("kb.tracker._llm_invoke", side_effect=replace_during_model_call):
            self.assertFalse(run_extraction(old.pk))
        row.refresh_from_db()
        self.assertEqual((row.status, row.document_id, row.values), ("running", new.pk, {"Expiry": "2030"}))

    def test_replacement_preserves_group_and_invalidates_retired_citations(self):
        tracker = KbTracker.objects.create(kb=self.kb, fields=[{"label": "Expiry"}], enabled=True)
        self.scan(reply([ROW]), reply(b"first"))
        old = self.source.files.get().pending
        self.index(old)
        group = TrackerItem.objects.create(tracker=tracker, name="Contract")
        old.tracker_item = group
        old.save(update_fields=["tracker_item"])
        other = Document.objects.create(kb=self.kb, tracker_item=group, original_name="second.txt", status="completed")
        ref = {"doc_id": str(other.pk), "quote": "retained"}
        row = TrackerRow.objects.create(tracker=tracker, item=group, status="running", values={"Expiry": "2030"},
                                        field_sources={"Expiry": [ref, {"doc_id": str(old.pk)}]})
        self.scan(reply([{**ROW, "ETag": "v2"}]), reply(b"later"))
        new = self.source.files.get().pending
        self.index(new)
        row.refresh_from_db()
        self.assertEqual((row.item_id, new.tracker_item_id, row.values, row.field_sources),
                         (group.pk, group.pk, {"Expiry": "2030"}, {"Expiry": [{"doc_id": str(other.pk)}]}))
        self.assertEqual(set(group.documents.values_list("pk", flat=True)), {other.pk, new.pk})

    def test_unchanged_scan_bulk_reads_versions_without_per_file_writes(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        rows = [{**ROW, "Id": str(i)} for i in range(25)]
        self.scan(reply(rows), *[reply(b"hello") for _ in rows])
        for item in self.source.files.all():
            SharePointFile.objects.filter(pk=item.pk).update(current=item.pending, current_version=item.pending_version,
                                                             pending=None, pending_version="")
        with CaptureQueriesContext(connection) as queries:
            run, http = self.scan(reply(rows))
        updates = [q for q in queries if q["sql"].startswith('UPDATE "kb_sharepointsource"')]
        self.assertLessEqual(len(updates), 3)
        self.assertLessEqual(sum(q["sql"].startswith("SELECT ") for q in queries), 5)
        self.assertEqual((run.counts["unchanged"], http.call_count), (25, 1))

    def test_oversized_presentations_do_not_block_later_files_in_the_same_scan(self):
        data = pptx_bytes("Annual review", "Planned shutdown 10:30")
        rows = [{"Id": f"large-{i}", "Name": f"{i}.ppt", "Size": 101 * 1024 * 1024} for i in range(10)]
        rows.append({"Id": "real", "Name": "annual.review.pptx", "Size": len(data), "ETag": "v4"})
        run, http = self.scan(reply(rows), reply({"$content": base64.b64encode(data).decode()}))
        self.assertEqual((run.counts["failed"], run.counts["created"], http.call_count), (10, 1, 2))
        self.assertIn("100 MB", run.error)
        item = self.source.files.get()
        self.assertEqual(item.pending.file_type, "pptx")
        self.index(item.pending)
        item.refresh_from_db()
        self.assertIn("Planned shutdown 10:30", item.current.md_content)

    def test_binary_file_preserved_and_failure_keeps_current_version(self):
        binary = b"%PDF-1.7\nfixture\x00\xff"
        file = {**ROW, "Name": "memo.pdf", "Size": len(binary)}
        run, _ = self.scan(reply([file]), reply({"$content": base64.b64encode(binary).decode()}))
        item = self.source.files.get()
        with item.pending.file.open("rb") as stored:
            self.assertEqual(stored.read(), binary)
        self.assertEqual(item.pending.file_type, "pdf")
        file["ETag"] = "next"
        run, _ = self.scan(reply([file]))
        self.assertEqual(run.counts["waiting"], 1)
        item.pending.status = "completed"; item.pending.save(update_fields=["status"])
        sync.publish(item.pending)
        run, _ = self.scan(reply([file]), reply({"error": "test-secret-marker"}, 403))
        item.refresh_from_db()
        self.assertEqual((run.status, run.counts["failed"]), ("failed", 1))
        self.assertIn("403", run.error)
        self.assertNotIn("test-secret-marker", run.error)
        self.assertIsNotNone(item.current)

    def test_ten_unreadable_files_in_a_row_stop_the_scan(self):
        """目录读得到、每个文件的内容读取都失败（工作流对 content 请求回 502）时，连续 10 个就停下并说明原因，
        不把两千个文件逐个试到天亮；中间读成功一个就重新计数。"""
        good = b"Name,Time\nCastle,08:00\n"
        rows = [{**ROW, "Id": f"f{number}", "Name": f"file{number:02}.csv", "Size": len(good) if number == 10 else 5}
                for number in range(1, 16)]
        run, http = self.scan(reply(rows), *([reply({}, 502)] * 10))
        self.assertEqual((run.status, run.counts["failed"], run.counts["created"]), ("failed", 10, 0))
        self.assertIn("连续 10 个文件读取失败", run.error)
        self.assertIn("file01.csv", run.error)
        self.assertEqual(http.call_count, 11)   # 一页目录 + 十次内容读取
        self.assertFalse(SharePointFile.objects.filter(source=self.source).exists())
        responses = [reply(rows), *([reply({}, 502)] * 9), reply(good), *([reply({}, 502)] * 5)]
        SharePointSource.objects.filter(pk=self.source.pk).update(next_run_at=timezone.now())
        with patch("kb.sharepoint_client.read_url", side_effect=responses) as http, self.captureOnCommitCallbacks(execute=True):
            run = sync.execute(self.source.pk)
        self.assertEqual((run.counts["failed"], run.counts["created"], http.call_count), (14, 1, len(responses)))

    def test_oversized_files_do_not_count_toward_the_stop(self):
        """超过同步上限的文件在本地就被拒绝、没有打扰工作流，连续再多也只是逐个跳过。"""
        rows = [{**ROW, "Id": f"big{number}", "Name": f"big{number:02}.pdf", "Size": 60 * 1024 * 1024}
                for number in range(1, 13)]
        run, http = self.scan(reply(rows))
        self.assertEqual((run.counts["failed"], http.call_count), (12, 1))
        self.assertNotIn("连续", run.error)

    def test_only_listed_files_are_downloaded(self):
        """每行一个文件名指定范围：目录照读，只下载列出的文件，其余记为未选择；
        已入库但没被选中的文件不会被镜像移除。"""
        sheet, pdf = b"Name,Time\n", b"%PDF-1.7 fixture"
        keep = {**ROW, "Id": "keep", "Name": "keep.csv", "Path": "/Contracts/keep.csv", "Size": len(sheet)}
        other = {**ROW, "Id": "other", "Name": "other.pdf", "Path": "/Contracts/Sub/other.pdf", "Size": len(pdf)}
        skip = {**ROW, "Id": "skip", "Name": "skip.csv", "Path": "/Contracts/skip.csv", "Size": len(sheet)}
        self.source.connection = pack({**CONFIG, "only": ["Keep.CSV", "/Contracts/Sub/other.pdf"]})
        self.source.save(update_fields=["connection"])
        run, http = self.scan(reply([keep, other, skip]), reply(sheet), reply(pdf))
        self.assertEqual((run.status, run.counts["created"], run.counts["unselected"]), ("done", 2, 1))
        self.assertEqual(http.call_count, 3)   # 一页目录 + 两个选中的文件
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        form = {"action": "save", "sp_auth": "bearer", "sp_token": "test-only", "sp_start": "", "sp_only": ""}
        self.client.post(page, form)            # 清空：恢复同步全部文件
        self.source.refresh_from_db()
        self.assertEqual(unpack(self.source).get("only", []), [])
        run, _ = self.scan(reply([keep, other, skip]), reply(sheet))
        self.assertEqual((run.counts["created"], run.counts["unchanged"]), (1, 2))
        self.client.post(page, {**form, "sp_only": "Keep.CSV\n/Contracts/Sub/other.pdf\nkeep.csv"})
        self.source.refresh_from_db()
        self.assertEqual(unpack(self.source)["only"], ["Keep.CSV", "Contracts/Sub/other.pdf"])
        self.assertContains(self.client.get(page), "Keep.CSV")
        self.source.mirror_deletes = True
        self.source.save(update_fields=["mirror_deletes"])
        run, http = self.scan(reply([keep, other, skip]))
        self.assertEqual((run.counts["unchanged"], run.counts["unselected"], run.counts["removed"], http.call_count), (2, 1, 0, 1))
        self.assertEqual(self.source.files.count(), 3)

    def test_each_run_downloads_at_most_the_cap(self):
        """「每轮最多同步 N 个」：一轮按清单顺序只下载 N 个，运行照常记为完成并记下还剩多少留给下一轮；
        下一轮接着下载接下来的 N 个。目录仍是完整读的，达到上限也不影响镜像移除。"""
        good = b"Name,Time\nCastle,08:00\n"
        rows = [{**ROW, "Id": f"f{number}", "Name": f"file{number:02}.csv", "Size": len(good)} for number in range(1, 9)]
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        form = {"action": "save", "sp_auth": "bearer", "sp_token": "test-only", "sp_start": ""}
        for value in ("0", "abc", "501"):
            rejected = self.client.post(page, {**form, "sp_cap": value}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertEqual(rejected.status_code, 400, value)
        self.source.refresh_from_db()
        self.assertNotIn("cap", unpack(self.source))
        self.client.post(page, {**form, "sp_cap": "2"})
        self.source.refresh_from_db()
        self.assertEqual(unpack(self.source)["cap"], 2)
        self.assertContains(self.client.get(page), 'name="sp_cap"')
        run, http = self.scan(reply(rows), reply(good), reply(good))
        self.assertEqual((run.status, run.counts["created"], run.counts["remaining"], http.call_count), ("done", 2, 6, 3))
        run, http = self.scan(reply(rows), reply(good), reply(good))
        self.assertEqual((run.counts["created"], run.counts["unchanged"], run.counts["remaining"], http.call_count), (2, 2, 4, 3))
        for item in self.source.files.select_related("pending"):
            self.index(item.pending)                   # 还在排队入库的文件不删：先入库完成
        self.source.mirror_deletes = True
        self.source.save(update_fields=["mirror_deletes"])
        run, http = self.scan(reply([rows[0], *rows[4:]]), reply(good), reply(good))
        # f2–f4 已不在清单里：目录读完了，本轮虽达到上限，镜像移除照常生效
        self.assertEqual((run.status, run.counts["created"], run.counts["remaining"], run.counts["removed"], http.call_count),
                         ("done", 2, 2, 3, 3))
        self.assertEqual(self.source.files.count(), 3)
        self.client.post(page, {**form, "sp_cap": ""})
        self.source.refresh_from_db()
        self.assertNotIn("cap", unpack(self.source))
        run, http = self.scan(reply(rows), *([reply(good)] * 5))
        self.assertEqual((run.counts["created"], run.counts.get("remaining", 0), http.call_count), (5, 0, 6))

    def test_failed_reads_do_not_spend_the_cap(self):
        """上限是「下载名额」：读失败的文件没有入库，不占名额。"""
        good = b"Name,Time\nCastle,08:00\n"
        rows = [{**ROW, "Id": f"f{number}", "Name": f"file{number:02}.csv", "Size": len(good)} for number in range(1, 5)]
        self.source.connection = pack({**CONFIG, "cap": 2})
        self.source.save(update_fields=["connection"])
        run, http = self.scan(reply(rows), reply({}, 502), reply(good), reply(good))
        self.assertEqual((run.status, run.counts["created"], run.counts["failed"], run.counts["remaining"], http.call_count),
                         ("failed", 2, 1, 1, 4))

    def test_preview_counts_only_the_selection_and_names_what_is_missing(self):
        keep = {**ROW, "Id": "keep", "Name": "keep.csv", "Path": "/Contracts/keep.csv"}
        skip = {**ROW, "Id": "skip", "Name": "skip.csv", "Path": "/Contracts/skip.csv"}
        with patch("kb.sharepoint_client.read_url", side_effect=[reply([keep, skip]), reply(b"hello")]) as http:
            response = self.client.post(reverse("kb:sharepoint_preview"),
                                        {"sp_auth": "bearer", "sp_token": "test-only", "sp_list_url": LIST,
                                         "sp_only": "keep.csv\nabsent.pdf"})
        self.assertEqual(response.json(), {"listed": 1, "sample": "keep.csv", "missing": 1, "ok": True,
                                           "message": "已验证文件内容。清单里找不到 1 个指定的文件：absent.pdf",
                                           "first": ["Contracts/keep.csv"], "folders": [["Contracts", 1]]})
        self.assertEqual(http.call_count, 2)

    def test_claim_recovery_pause_and_tenant_failure(self):
        expired = sync._claim(self.source.pk)
        self.assertIsNone(sync._claim(self.source.pk))
        SharePointSource.objects.filter(pk=self.source.pk).update(lease_until=timezone.now() - timedelta(minutes=1))
        run, _ = self.scan(reply({}, 401))
        expired.refresh_from_db()
        self.assertEqual((expired.status, run.status), ("failed", "failed"))
        self.assertNotIn(CONFIG["secret"], run.error)
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        self.client.post(page, {"action": "pause"})
        self.source.refresh_from_db()
        self.assertFalse(self.source.enabled)
        self.assertIsNone(self.source.next_run_at)
        self.client.post(page, {"action": "sync"})
        self.source.refresh_from_db()
        self.assertFalse(self.source.enabled)
        self.assertEqual(self.source.requested, "manual")
        self.client.post(page, {"action": "resume"})
        self.source.refresh_from_db()
        self.assertTrue(self.source.enabled)

    def test_activity_response_includes_current_controls_without_saved_credentials_or_flash(self):
        url = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        response = self.client.post(url, {"action": "pause"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["message"], "已暂停定时同步。")
        self.assertIn('value="resume"', data["activity_html"])
        self.assertNotContains(response, CONFIG["secret"])
        self.assertNotContains(response, LIST)
        self.assertEqual(list(self.client.get(url).context["messages"]), [])
        regular = self.client.post(url, {"action": "resume"}, follow=True)
        self.assertEqual([str(message) for message in regular.context["messages"]], ["已恢复定时同步。"])

    def test_pausing_ends_the_round_in_progress_while_other_changes_still_wait_for_it(self):
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        SharePointSource.objects.filter(pk=self.source.pk).update(lease=uuid.uuid4(), lease_until=timezone.now() + timedelta(minutes=5))
        running = SharePointRun.objects.create(source=self.source, trigger="initial")
        activity = self.client.get(reverse("kb:sharepoint_activity", args=[self.kb.slug])).content.decode()
        self.assertIn('<button class="btn outline" name="action" value="pause">暂停定时同步</button>', activity)
        for action in ("save", "sync", "resume"):
            response = self.client.post(page, {"action": action}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertEqual((response.status_code, response.json()["message"]), (400, "正在同步，请在本轮结束后修改。"))
        response = self.client.post(page, {"action": "pause"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        data = response.json()
        self.assertEqual((data["ok"], data["message"]), (True, "已暂停定时同步，本轮已停止。"))
        self.assertIn('<button class="btn outline" name="action" value="resume">恢复定时同步</button>', data["activity_html"])
        self.source.refresh_from_db()
        self.assertEqual((self.source.enabled, self.source.lease, self.source.lease_until, self.source.next_run_at),
                         (False, None, None, None))
        running.refresh_from_db()
        self.assertEqual((running.status, running.error), ("failed", "已暂停定时同步，本轮已停止。"))
        self.assertIsNone(sync.execute(self.source.pk))

    def test_a_paused_round_stops_after_the_file_in_hand_and_resuming_continues_with_the_rest(self):
        good = b"Name,Time\nCastle,08:00\n"
        rows = [{**ROW, "Id": f"f{number}", "Name": f"file{number:02}.csv", "Size": len(good)} for number in range(1, 4)]
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        staged, stage = [], sync._stage

        def stage_then_pause(*args, **kwargs):
            outcome = stage(*args, **kwargs)
            staged.append(outcome)
            if len(staged) == 1:
                # The owner pauses once the first file is in.
                response = self.client.post(page, {"action": "pause"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(response.json()["message"], "已暂停定时同步，本轮已停止。")
            return outcome

        SharePointSource.objects.filter(pk=self.source.pk).update(next_run_at=timezone.now())
        with patch("kb.sharepoint_sync._stage", side_effect=stage_then_pause), \
                patch("kb.sharepoint_client.read_url", side_effect=[reply(rows), reply(good)] * 3) as http, \
                self.captureOnCommitCallbacks(execute=True):
            stopped = sync.execute(self.source.pk)
        # The round is closed by the pause and reads nothing after it.
        self.assertEqual((stopped.status, stopped.error, stopped.counts["created"], stopped.counts["failed"]),
                         ("failed", "已暂停定时同步，本轮已停止。", 1, 0))
        self.assertEqual(http.call_count, 2)
        self.assertEqual(self.source.files.filter(pending__isnull=False).count(), 1)
        self.assertIsNone(sync.execute(self.source.pk))

        self.client.post(page, {"action": "resume"})
        with patch("kb.sharepoint_client.read_url", side_effect=[reply(rows), reply(good), reply(good)]), \
                self.captureOnCommitCallbacks(execute=True):
            run = sync.execute(self.source.pk)
        self.assertEqual((run.status, run.counts["created"], run.counts["unchanged"], run.error), ("done", 2, 1, ""))
        self.assertEqual(self.source.files.filter(pending__isnull=False).count(), 3)

    def test_create_atomic_draft_and_preview_without_writes(self):
        url = reverse("kb:manage_list")
        options = dict(action="create_kb", purpose="sharepoint", name="Policy", access_level="individual",
                       sp_auth="bearer", sp_start="on", sp_list_url=LIST, sp_token="scoped")
        before = SharePointSource.objects.count()
        failed = self.client.post(url, {**options, "sp_token": ""}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(failed.status_code, 400)
        self.assertEqual(SharePointSource.objects.count(), before)
        with patch("kb.sharepoint_client.read_url", side_effect=[reply([ROW]), reply([ROW])]):
            preview = self.client.post(reverse("kb:sharepoint_preview"), options)
        self.assertEqual((preview.status_code, preview.json()["listed"]), (400, 1))
        self.assertEqual(SharePointRun.objects.count(), 0)
        response = self.client.post(url, {**options, "sp_start": "", "sp_token": ""}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        page = self.client.get(response.json()["url"])
        self.assertContains(page, "定时同步已暂停")
        created = SharePointSource.objects.get(kb__name="Policy")
        self.assertFalse(created.enabled)
        self.assertFalse(created.next_run_at)
        response = self.client.post(url, {**options, "name": "Ready"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        ready = SharePointSource.objects.get(kb__name="Ready")
        self.assertEqual((ready.requested, ready.enabled), ("initial", True))
        self.assertNotIn("scoped", ready.connection)
        self.assertContains(self.client.get(reverse("kb:manage_detail", args=[ready.kb.slug])), response.json()["url"])
        self.assertNotContains(self.client.get(response.json()["url"]), "scoped")

    def test_secrets_stay_hidden_and_bound_for_preview_and_save(self):
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        for value in (LIST, READ, CONFIG["secret"]):
            self.assertNotContains(self.client.get(page), value)
        fields = {"sp_auth":"bearer", "sp_layout":"separate", "sp_provider":"onedrive"}
        self.assertEqual(form_config(fields, self.source)[1]["secret"], CONFIG["secret"])
        with self.assertRaises(FolderError):
            form_config({**fields, "sp_list_url": LIST.replace("/abc/", "/different/")}, self.source)
        with patch("kb.sharepoint_client.read_url", side_effect=[reply([ROW]), reply(b"hello")]):
            result = self.client.post(reverse("kb:sharepoint_test", args=[self.kb.slug]), fields)
        self.assertEqual((result.status_code, result.json()["sample"]), (200, ROW["Name"]))
        self.assertFalse(Document.objects.exists())
        self.assertEqual(unpack(self.source)["list_url"], LIST)

    def test_editing_keeps_saved_workflow_and_credentials_when_identity_is_omitted(self):
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        app = {"tenant_id": str(uuid.uuid4()), "client_id": str(uuid.uuid4())}
        for mode, config in (
            ("application", {**CONFIG, **app}),
            ("bearer", CONFIG),
            ("signed", {"layout": "separate", "list_url": LIST + "&sig=list-example",
                        "content_url": READ + "&sig=content-example"}),
        ):
            with self.subTest(mode=mode):
                self.source.auth_mode = mode
                self.source.connection = pack(config)
                self.source.save(update_fields=["auth_mode", "connection"])
                response = self.client.get(page)
                self.assertContains(response, f'<option value="{mode}" selected>')
                if mode == "signed":
                    self.assertNotContains(response, "sig=list-example")
                else:
                    self.assertNotContains(response, '<option value="signed"')
                response = self.client.post(page, {"action": "save", "sp_start": "on"},
                                            HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(response.status_code, 200)
                self.source.refresh_from_db()
                self.assertEqual((self.source.auth_mode, self.source.provider), (mode, "onedrive"))
                self.assertEqual(unpack(self.source), config)

    def test_solution_download_is_removed(self):
        url = reverse("kb:sharepoint_preview").replace("/preview/", "/guide/")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"provider": "onedrive"}).status_code, 404)

    def test_only_owner_can_configure_even_for_shared_library(self):
        self.kb.visibility="shared"; self.kb.save(update_fields=["visibility"])
        visitor = get_user_model().objects.create_user("contributor")
        self.kb.contributors.add(visitor)
        self.client.force_login(visitor)
        self.assertNotContains(self.client.get(reverse("kb:manage_detail", args=[self.kb.slug])), "文件夹同步")
        for view in ("sharepoint_settings", "sharepoint_test", "sharepoint_activity"):
            url = reverse("kb:"+view, args=[self.kb.slug])
            r = self.client.get(url) if view == "sharepoint_activity" else self.client.post(url, {"action":"sync"})
            self.assertEqual(r.status_code, 404)
        self.assertEqual(SharePointRun.objects.count(), 0)

    def test_duplicate_names_and_missing_etags_track_distinct_file_content(self):
        rows = [{**ROW, "Id": key, "Path": f"/{key}/terms.txt", "ETag": ""} for key in ("A", "B")]
        first, _ = self.scan(reply(rows), reply(b"hello"), reply(b"world"))
        self.assertEqual((first.counts["created"], self.source.files.count()), (2, 2))
        for item in self.source.files.select_related("pending"):
            self.index(item.pending)
        second, _ = self.scan(reply(rows), reply(b"hello"), reply(b"world"))
        self.assertEqual(second.counts["unchanged"], 2)
        updated, _ = self.scan(reply(rows), reply(b"HELLO"), reply(b"world"))
        self.assertEqual((updated.counts["updated"], updated.counts["unchanged"]), (1, 1))
        self.assertEqual(self.source.files.filter(current__isnull=False).count(), 2)

    def test_removing_library_also_removes_synced_originals_after_commit(self):
        self.scan(reply([ROW]), reply(b"hello"))
        item = self.source.files.get()
        stored = item.pending.file
        self.assertTrue(stored.storage.exists(stored.name))
        self.assertTrue(stored.name.startswith("documents/sharepoint/"))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("kb:manage_delete", args=[self.kb.slug]))
        self.assertFalse(stored.storage.exists(stored.name))
        self.assertFalse(SharePointSource.objects.filter(pk=self.source.pk).exists())

    def test_revoked_owner_makes_no_network_requests(self):
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        failed, http = self.scan()
        self.assertEqual(failed.status, "failed")
        self.assertIn("权限", failed.error)
        http.assert_not_called()

    def test_can_remove_a_queued_cloud_file_and_private_default_for_admin(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.client.post(reverse("kb:manage_list"), {"purpose": "sharepoint", "name": "Private by default"})
        self.assertEqual(KnowledgeBase.objects.get(name="Private by default").visibility, "individual")
        self.scan(reply([ROW]), reply(b"hello"))
        doc = self.source.files.get().pending
        remove = self.client.post(reverse("kb:doc_delete", args=[self.kb.slug, doc.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(remove.status_code, 200)
        self.assertFalse(Document.objects.filter(pk=doc.pk).exists())
        run, http = self.scan(reply([ROW]))
        self.assertEqual((run.counts["excluded"], http.call_count), (1, 1))

    def test_summary_uses_synchronized_contents_and_user_saved_text_survives_replacement(self):
        from kb import descriptions
        self.source.provider = "sharepoint"
        self.source.save(update_fields=["provider"])
        self.scan(reply([ROW]), reply(b"hello"))
        item = self.source.files.get()
        first = item.pending
        self.index(first, descriptions=True)
        self.assertEqual(first.description_state, "queued")
        detail = reverse("kb:manage_detail", args=[self.kb.slug])
        self.assertContains(self.client.get(detail), 'class="btn sm outline desc-edit-btn"')
        listing = self.client.get(reverse("kb:doc_status", args=[self.kb.slug]), {"listing":1}).json()
        self.assertIn("data-folder-synced", listing["rows_html"])
        url = reverse("kb:doc_desc_update", args=[self.kb.slug, first.pk])
        with patch.object(descriptions, "_invoke", return_value="本文件记录营业时间。") as model:
            draft = self.client.post(url, {"action":"generate"})
        self.assertEqual(draft.json()["description"], "本文件记录营业时间。")
        self.assertIn("hello", str(model.call_args.args[1]["files"]))
        self.assertEqual(self.client.post(url, {"description":"已核对的营业时间。"}).status_code, 200)
        self.scan(reply([{**ROW, "ETag":"v2"}]), reply(b"world"))
        item.refresh_from_db()
        second = item.pending
        self.index(second, descriptions=True)
        self.assertEqual((second.description, second.description_state), ("已核对的营业时间。","manual"))

    def test_remove_skips_later_versions_and_restore_imports_again_without_touching_siblings(self):
        other = {**ROW, "Id":"other-id", "Path":"/Contracts/other/terms.txt"}
        self.scan(reply([ROW, other]), reply(b"hello"), reply(b"world"))
        items = list(self.source.files.order_by("pk"))
        for item in items:
            self.index(item.pending)
            item.refresh_from_db()
        target, sibling = items
        doc = target.current
        later = {**ROW, "ETag":"v2"}
        self.scan(reply([later, other]), reply(b"newer"))
        target.refresh_from_db()
        pending = target.pending
        url = reverse("kb:doc_delete", args=[self.kb.slug, doc.pk])
        outsider = get_user_model().objects.create_user("other-cloud-reader")
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(self.client.post(reverse("kb:doc_desc_update", args=[self.kb.slug, doc.pk]),
                                          {"description":"不可写"}).status_code, 404)
        self.client.force_login(self.owner)
        with self.captureOnCommitCallbacks(execute=True):
            removed = self.client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(removed.json()["ok"])
        self.assertFalse(Document.objects.filter(pk__in=[doc.pk, pending.pk]).exists())
        self.assertFalse(doc.file.storage.exists(doc.file.name))
        self.assertTrue(Document.objects.filter(pk=sibling.current_id).exists())
        self.assertTrue(self.client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()["already_deleted"])
        self.source.mirror_deletes = True
        self.source.save(update_fields=["mirror_deletes"])
        self.scan(reply([other]))
        renamed = {**ROW, "Name":"renamed.txt", "ETag":""}
        skipped, http = self.scan(reply([renamed, other]))
        self.assertEqual((skipped.counts["excluded"], http.call_count), (1, 1))
        settings_url = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        self.assertContains(self.client.get(settings_url), "恢复文件同步")
        self.client.post(settings_url, {"action":"restore_file", "remote_id":target.remote_id})
        restored, _ = self.scan(reply([renamed, other]), reply(b"again"))
        self.assertEqual(restored.counts["created"], 1)
        target.refresh_from_db()
        self.assertEqual(target.pending.original_name, "renamed.txt")

    def test_deleting_from_a_stale_listing_excludes_the_newly_published_revision(self):
        self.scan(reply([ROW]), reply(b"hello"))
        item = self.source.files.get()
        first = item.pending
        self.index(first)
        self.assertContains(self.client.get(reverse("kb:manage_detail", args=[self.kb.slug])),
                            f'data-folder-synced="{item.remote_id}"')
        self.scan(reply([{**ROW, "ETag":"v2"}]), reply(b"world"))
        item.refresh_from_db()
        latest = item.pending
        self.index(latest)
        self.assertFalse(Document.objects.filter(pk=first.pk).exists())

        endpoint = reverse("kb:doc_delete", args=[self.kb.slug, first.pk])
        response = self.client.post(endpoint, {"folder_file":item.remote_id}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertFalse(response.json()["already_deleted"])
        self.assertFalse(Document.objects.filter(pk=latest.pk).exists())
        run, http = self.scan(reply([ROW]))
        self.assertEqual((run.counts["excluded"], http.call_count), (1, 1))

    def test_delete_during_download_and_late_index_write_cannot_restore_the_source(self):
        from kb.pipeline import _process_document, doc_image_dir
        from kb.provenance import _meta_dir
        self.scan(reply([ROW]), reply(b"hello"))
        doc = self.source.files.get().pending
        self.index(doc)
        url = reverse("kb:doc_delete", args=[self.kb.slug, doc.pk])

        def delete_while_downloading(file):
            response = self.client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertTrue(response.json()["ok"])
            return b"world"

        with patch.object(FolderClient, "content", side_effect=delete_while_downloading):
            run, http = self.scan(reply([{**ROW, "ETag":"v2"}]))
        self.assertEqual((run.counts["excluded"], http.call_count), (1, 1))
        self.assertFalse(Document.objects.filter(kb__parent=self.kb).exists())
        item = self.source.files.get()
        self.client.post(reverse("kb:sharepoint_settings", args=[self.kb.slug]),
                         {"action":"restore_file", "remote_id":item.remote_id})
        self.scan(reply([ROW]), reply(b"hello"))
        item.refresh_from_db()
        pending = item.pending

        def write_after_removal(*args, **kwargs):
            self.client.post(reverse("kb:doc_delete", args=[self.kb.slug, pending.pk]),
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            for directory in (doc_image_dir(pending.pk), _meta_dir(pending.pk)):
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "late").write_text("retired revision")
            return 1

        with patch("kb.pipeline.run_indexing", side_effect=write_after_removal), patch("kb.document_outline.document_index"), \
                self.captureOnCommitCallbacks(execute=True):
            _process_document(str(pending.pk))
            self.assertFalse(_meta_dir(pending.pk).exists())
            self.assertFalse(doc_image_dir(pending.pk).exists())
        self.assertFalse(Document.objects.filter(pk=pending.pk).exists())

    def test_existing_cron_and_standalone_scheduler_process_due_folder_once(self):
        with patch("kb.sharepoint_client.read_url", return_value=reply([])) as http:
            call_command("sync_feeds", due=True, stdout=io.StringIO())
            call_command("run_report_scheduler", once=True, stdout=io.StringIO())
        self.assertEqual((self.source.runs.count(), http.call_count), (1, 1))


class FolderDocumentBrowserTests(StaticLiveServerTestCase):
    def test_sync_controls_preserve_unsaved_connection_and_use_only_saved_credentials(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options

        owner = get_user_model().objects.create_user("folder-owner")
        self.client.force_login(owner)
        kb = KnowledgeBase.objects.create(name="Contracts", slug="folder-activity", purpose="sharepoint",
                                          created_by=owner, is_folder=True, visibility="individual")
        source = SharePointSource.objects.create(kb=kb, auth_mode="bearer", enabled=True, connection=pack(CONFIG))
        url = self.live_server_url + reverse("kb:sharepoint_settings", args=[kb.slug])
        with patch("kb.sharepoint_sync.wake"), sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                          "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.goto(url)
                draft = page.locator("[name=sp_list_url]")
                token = page.locator("[name=sp_token]")
                start = page.locator("[name=sp_start]")
                draft.fill("https://example.test/draft")
                token.fill("draft-token")
                activity = page.locator("[data-sp-activity]")
                for action, notice in (("pause", "已暂停定时同步。"), ("sync", "同步已排队。"), ("resume", "已恢复定时同步。")):
                    with page.expect_request(lambda request: request.method == "POST") as submitted:
                        activity.locator(f'button[value="{action}"]').click()
                    self.assertNotIn("draft", submitted.value.post_data)
                    self.assertNotIn("sp_token", submitted.value.post_data)
                    expect(page.locator("#toastHost")).to_contain_text(notice)
                    expect(start).to_be_checked(checked=action == "resume")
                    expect(draft).to_have_value("https://example.test/draft")
                    expect(token).to_have_value("draft-token")
                expect(activity.locator("[value=sync]")).to_be_disabled()
                previous = activity.locator("[value=sync]").element_handle()
                start.uncheck()
                page.wait_for_function("button => !button.isConnected", arg=previous)
                expect(start).not_to_be_checked()
                expect(draft).to_have_value("https://example.test/draft")
            finally:
                browser.close()
        source.refresh_from_db()
        self.assertTrue(source.enabled)
        self.assertEqual(unpack(source), CONFIG)

    def test_owner_generates_summary_removes_from_child_and_restores_in_settings(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options

        owner = get_user_model().objects.create_user("cloud-browser")
        self.client.force_login(owner)
        root = KnowledgeBase.objects.create(name="部门合同", slug="cloud-browser", purpose="sharepoint",
                                            created_by=owner, is_folder=True, visibility="individual")
        child = KnowledgeBase.objects.create(name="合同附件", slug="spfile-browser", parent=root, purpose="sharepoint",
                                             created_by=owner)
        source = SharePointSource.objects.create(kb=root, provider="onedrive", connection=pack(CONFIG))
        doc = Document.objects.create(kb=child, original_name="租约.txt", file_type="txt", status="completed",
                                      md_content="租约于明年五月到期。")
        item = SharePointFile.objects.create(source=source, remote_id="a"*64, current=doc)
        root_url = self.live_server_url + reverse("kb:manage_detail", args=[root.slug])
        child_url = self.live_server_url + reverse("kb:manage_detail", args=[child.slug])
        with (patch("kb.descriptions._invoke", return_value="本文件说明租约到期时间。"),
              patch("kb.sharepoint_sync._clean_indexes"), sync_playwright() as p):
            browser = p.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width":390, "height":820})
                page.context.add_cookies([{"name":settings.SESSION_COOKIE_NAME, "url":self.live_server_url,
                                          "value":self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.goto(root_url)
                row = page.locator(f'.doc-item[data-doc-id="{doc.pk}"]')
                row.locator(".doc-more summary").click()
                row.get_by_role("button", name="更新描述").click()
                dialog = page.locator("#documentDescriptionDialog")
                dialog.get_by_role("button", name="AI 生成一句话").click()
                expect(dialog.locator("textarea")).to_have_value("本文件说明租约到期时间。")
                dialog.get_by_role("button", name="保存").click()
                expect(row.locator("[data-doc-desc]")).to_have_text("本文件说明租约到期时间。")
                page.goto(child_url)
                row.locator(".doc-more summary").click()
                row.get_by_role("button", name="删除").click()
                confirmation = page.locator("dialog[open]")
                expect(confirmation).to_contain_text("云端原文件会保留")
                confirmation.get_by_role("button", name="删除").click()
                expect(page).to_have_url(root_url)
                expect(row).to_have_count(0)
                page.goto(self.live_server_url + reverse("kb:sharepoint_settings", args=[root.slug]))
                page.locator("[name=sp_list_url]").fill("https://example.test/unsaved")
                page.get_by_text("已排除的文件", exact=True).click()
                restore = page.get_by_role("button", name="恢复文件同步")
                expect(restore).to_be_visible()
                restore.click()
                expect(restore).to_have_count(0)
                expect(page.locator("[data-sp-excluded]")).to_have_count(0)
                expect(page.locator("[name=sp_list_url]")).to_have_value("https://example.test/unsaved")
                expect(page.locator("#toastHost")).to_contain_text("文件将在下次同步时重新入库。")
            finally:
                browser.close()
        item.refresh_from_db()
        self.assertEqual(item.excluded_name, "")
