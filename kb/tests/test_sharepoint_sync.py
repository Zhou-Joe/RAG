import base64
import io
import json
import tempfile
import uuid
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from kb import sharepoint_sync as sync
from kb.models import Document, KbTracker, KnowledgeBase, SharePointFile, SharePointRun, SharePointSource, TrackerItem, TrackerRow
from kb.sharepoint_client import FolderClient, FolderError, flow_url, form_config, pack, remote_file, unpack
from kb.sharepoint_package import build_package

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

    def test_managed_solutions_bind_scope_connection_and_approved_identity(self):
        caller = str(uuid.uuid4())
        for provider, key in (("sharepoint", "shared_sharepointonline"), ("onedrive", "shared_onedriveforbusiness")):
            payload = build_package(dict(provider=provider, caller=caller, site="https://example.sharepoint.com/sites/office",
                                         library="Docs", folder="Docs/Contracts", drive_folder="folder42"))
            with zipfile.ZipFile(io.BytesIO(payload)) as package:
                manifest = ET.fromstring(package.read("solution.xml")).find("SolutionManifest")
                custom = ET.fromstring(package.read("customizations.xml"))
                self.assertEqual(manifest.findtext("Managed"), "1")
                root = manifest.find("RootComponents/RootComponent")
                flow = custom.find("Workflows/Workflow")
                self.assertEqual((root.get("type"), root.get("id")), ("29", flow.get("WorkflowId")))
                self.assertEqual(flow.findtext("Category"), "5")
                filename = flow.findtext("JsonFileName").lstrip("/")
                self.assertEqual(set(package.namelist()), {"solution.xml", "customizations.xml", "[Content_Types].xml", filename})
                contents = json.loads(package.read(filename))
                self.assertEqual(contents["schemaVersion"], "1.0.0.0")
                props = contents["properties"]
                ref = custom.find("connectionreferences/connectionreference")
                binding = props["connectionReferences"][key]
                self.assertEqual((binding["runtimeSource"], binding["api"]["name"]), ("embedded", key))
                self.assertEqual(binding["connection"]["connectionReferenceLogicalName"], ref.get("connectionreferencelogicalname"))
                self.assertEqual(ref.findtext("connectorid"), "/providers/Microsoft.PowerApps/apis/" + key)
                definition = props["definition"]
            trigger = definition["triggers"]["manual"]["inputs"]
            self.assertEqual((trigger["triggerAuthenticationType"], trigger["triggerAllowedUsers"]), ("User", caller))
            actions = definition["actions"]
            if provider == "sharepoint":
                params = actions["ListFolder"]["inputs"]["parameters"]
                self.assertEqual((params["$orderby"], params["$top"], params["folderPath"]), ("ID asc", 200, "/Docs/Contracts"))
                self.assertIn("ID gt ", params["$filter"])
                self.assertIn("ID eq ", params["$filter"])
                dispatch = actions["Dispatch"]
                self.assertIn("nextCursor", dispatch["else"]["actions"]["ReturnList"]["inputs"]["body"])
            else:
                self.assertEqual(actions["ListFolder"]["inputs"]["parameters"]["id"], "folder42")
                self.assertEqual(actions["ListFolder"]["runtimeConfiguration"]["paginationPolicy"]["minimumItemCount"], 5000)
                dispatch = actions["CheckListing"]["else"]["actions"]["Dispatch"]
                self.assertEqual(dispatch["else"]["actions"]["ReturnList"]["inputs"]["body"], "@body('ListFolder')")
            check = dispatch["actions"]["CheckFile"]
            self.assertIn("first(body('MatchFile'))", check["actions"]["ReadFile"]["inputs"]["parameters"]["id"])
            self.assertEqual(check["else"]["actions"]["NotInFolder"]["inputs"]["statusCode"], 404)
        with self.assertRaises(FolderError):
            build_package({"provider": "onedrive", "caller": ""})

    def test_solution_identity_is_stable_and_folder_and_caller_specific(self):
        def identity(folder, caller):
            payload = build_package({"provider": "onedrive", "drive_folder": folder, "caller": caller})
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                manifest = ET.fromstring(archive.read("solution.xml"))
                return manifest.findtext("SolutionManifest/UniqueName"), manifest.find(".//RootComponent").get("id")

        original = identity("folder-1", "reader@example.org")
        self.assertEqual(original, identity("folder-1", "READER@example.org"))
        for other in (identity("folder-2", "reader@example.org"), identity("folder-1", "owner@example.org")):
            self.assertNotEqual(original[0], other[0])
            self.assertNotEqual(original[1], other[1])
        with self.assertRaisesMessage(FolderError, "OneDrive 文件夹 ID"):
            identity("", "reader@example.org")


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

    def index(self, doc):
        # Publish through the normal document pipeline using real local text extraction.
        from kb.pipeline import _process_document
        with patch("kb.pipeline.run_indexing", return_value=1), patch("kb.document_outline.document_index"), \
                patch("kb.descriptions.enqueue_import"), patch("kb.tracker.run_extraction_async"), self.captureOnCommitCallbacks(execute=True):
            _process_document(str(doc.pk))
        doc.refresh_from_db()
        self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)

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
                         (group.pk, group.pk, {"Expiry": "2030"}, {"Expiry": [ref]}))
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

    def test_editing_keeps_saved_application_or_signed_credentials(self):
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        app = {"tenant_id": str(uuid.uuid4()), "client_id": str(uuid.uuid4())}
        for mode, config, form_ids in (
            ("application", {**CONFIG, **app}, {"sp_" + key: value for key, value in app.items()}),
            ("signed", {"layout": "separate", "list_url": LIST + "&sig=list-example",
                        "content_url": READ + "&sig=content-example"}, {}),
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
                response = self.client.post(page, {**form_ids, "action": "save", "sp_auth": mode,
                                            "sp_layout": "separate", "sp_start": "on"},
                                            HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(response.status_code, 200)
                self.source.refresh_from_db()
                self.assertEqual(self.source.auth_mode, mode)
                self.assertEqual(unpack(self.source), config)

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

    def test_protected_docs_and_private_default_for_admin(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.client.post(reverse("kb:manage_list"), {"purpose": "sharepoint", "name": "Private by default"})
        self.assertEqual(KnowledgeBase.objects.get(name="Private by default").visibility, "individual")
        self.scan(reply([ROW]), reply(b"hello"))
        doc = self.source.files.get().pending
        remove = self.client.post(reverse("kb:doc_delete", args=[self.kb.slug, doc.pk]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(remove.status_code, 409)
        self.assertTrue(Document.objects.filter(pk=doc.pk).exists())

    def test_existing_cron_and_standalone_scheduler_process_due_folder_once(self):
        with patch("kb.sharepoint_client.read_url", return_value=reply([])) as http:
            call_command("sync_feeds", due=True, stdout=io.StringIO())
            call_command("run_report_scheduler", once=True, stdout=io.StringIO())
        self.assertEqual((self.source.runs.count(), http.call_count), (1, 1))
