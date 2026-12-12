from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from django.urls import reverse

from kb import descriptions
from kb.document_controls import set_enabled
from kb.models import DescriptionState as State, Document, KnowledgeBase, SharePointFile, SharePointSource
from kb.sharepoint_sync import _existing
from kb.views import _scope_docs


class DocumentControlTests(TransactionTestCase):
    def setUp(self):
        for target in ("kb.ingestion.start","kb.pipeline.process_document_async","kb.tracker.run_extraction_async"):
            self.enterContext(patch(target))
        self.owner = get_user_model().objects.create_user("file-owner")
        self.kb = KnowledgeBase.objects.create(slug="office-folder", name="Office folder", is_folder=True,
            visibility="individual", purpose="sharepoint", created_by=self.owner, description="Documents")
        self.child = KnowledgeBase.objects.create(parent=self.kb, slug="office-file", name="File",
            purpose="sharepoint", created_by=self.owner)
        self.doc = Document.objects.create(kb=self.child, original_name="A.pdf", status="completed",
            md_content="项目名称 North. Report approved.", description="Original", description_state=State.MANUAL)
        self.client.force_login(self.owner)

    def test_failed_reindex_can_resume_only_until_replacement_is_staged(self):
        # A reindex of a published document (e.g. a spreadsheet mode change) can fail too.
        source = SharePointSource.objects.create(kb=self.kb, provider="onedrive")
        replacement = Document.objects.create(kb=self.child, original_name="A.pdf", status="pending")
        item = SharePointFile.objects.create(source=source, remote_id="a"*64, current=self.doc, pending=replacement)
        Document.objects.filter(pk=self.doc.pk).update(status="failed")
        retry = reverse("kb:doc_retry", args=[self.kb.slug, self.doc.pk])
        listing = reverse("kb:manage_detail", args=[self.kb.slug])
        self.assertNotContains(self.client.get(listing), f'action="{retry}"')
        status = reverse("kb:doc_status", args=[self.kb.slug])
        cursor = self.client.get(status, {"listing": 1}).json()["cursor"]
        self.assertEqual(self.client.post(retry).status_code, 409)
        item.pending = None
        item.save(update_fields=["pending"])
        self.assertContains(self.client.get(listing), f'action="{retry}"')
        delta = self.client.get(status, {"listing": 1, "cursor": cursor}).json()
        self.assertIn(f'action="{retry}"', delta["rows_html"])
        self.assertEqual(self.client.post(retry).status_code, 302)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status, "pending")

    def test_pause_follows_remote_id_and_preserves_both_versions(self):
        staged = Document.objects.create(kb=self.child, original_name="B.pdf", status="ocr")
        item = SharePointFile.objects.create(source=SharePointSource.objects.create(kb=self.kb),
            remote_id="a"*64, current=self.doc, current_version="1", pending=staged, pending_version="2")
        url = reverse("kb:doc_availability", args=[self.kb.slug,self.doc.pk])
        self.assertEqual(self.client.post(url, {"mode":"disable","folder_file":item.remote_id}).status_code,302)
        item.refresh_from_db()
        self.assertTrue(item.paused)
        self.assertEqual(_existing(item, "a-new-version"), "excluded")
        self.assertFalse(_scope_docs(self.kb,self.owner).exists())
        self.assertEqual(_scope_docs(self.kb,self.owner, include_disabled=True).count(),2)
        self.assertEqual(set(Document.objects.filter(kb=self.child).values_list("status", flat=True)),{"disabled"})
        set_enabled(self.owner,self.kb,self.doc.pk,True)
        item.refresh_from_db()
        self.doc.refresh_from_db()
        staged.refresh_from_db()
        self.assertFalse(item.paused)
        self.assertEqual((self.doc.status, staged.status, self.doc.description),("completed","pending","Original"))

    def test_batch_regenerates_existing_description_and_keeps_last_success_on_failure(self):
        suspended = Document.objects.create(kb=self.child, original_name="Hold", status="disabled", description="Hold")
        batch = reverse("kb:doc_descriptions_batch",args=[self.kb.slug])
        def generate(kind, evidence):
            self.assertEqual(evidence["description_template"], "{项目名称} | {结论}")
            self.assertIn("North",evidence["files"][0]["matching_passages"]["项目名称"])
            return "North | Approved"
        self.client.post(batch, {"mode":"all","template":"{项目名称} | {结论}"})
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.description,self.doc.description_state),("Original",State.QUEUED))
        with patch("kb.descriptions._invoke",side_effect=generate):
            descriptions.drain_descriptions()
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.description,self.doc.description_state),("North | Approved",State.DONE))
        self.client.post(batch, {"mode":"all"})
        with patch("kb.descriptions._invoke",side_effect=TimeoutError):
            descriptions.drain_descriptions()
        self.doc.refresh_from_db()
        suspended.refresh_from_db()
        self.assertEqual((self.doc.description,self.doc.description_state),("North | Approved",State.FAILED))
        self.assertEqual(suspended.description,"Hold")

    def test_fill_missing_uses_template_without_touching_manual_descriptions(self):
        missing = Document.objects.create(kb=self.child, original_name="Blank.pdf", status="completed",
                                          md_content="项目名称 North")
        batch = reverse("kb:doc_descriptions_batch", args=[self.kb.slug])
        response = self.client.post(batch, {"mode":"missing", "template":" {项目名称} "})
        self.assertEqual(response.status_code, 302)
        self.doc.refresh_from_db()
        missing.refresh_from_db()
        self.assertEqual((missing.description_state, missing.description_template), (State.QUEUED, "{项目名称}"))
        self.assertEqual((self.doc.description_state, self.doc.description), (State.MANUAL, "Original"))
        with patch("kb.descriptions._invoke", return_value="North") as model:
            descriptions.drain_descriptions()
            self.assertEqual(model.call_args.args[1]["description_template"], "{项目名称}")

    def test_another_user_cannot_pause(self):
        self.client.force_login(get_user_model().objects.create_user("other-reader"))
        url = reverse("kb:doc_availability",args=[self.kb.slug,self.doc.pk])
        self.assertEqual(self.client.post(url,{"mode":"disable"}).status_code,404)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status,"completed")

