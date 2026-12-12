import json
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb import digest_design_activity as activity
from kb.models import DigestDesignDraft, Document, FeedReportPlan, KbTracker, KnowledgeBase
from kb.tests.test_digest_design import answer, proposal


class DigestDocumentDesignTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('designer')
        self.client.force_login(self.user)
        self.a, self.b = [KnowledgeBase.objects.create(name=name, slug=name, created_by=self.user,
                                                       visibility='individual') for name in ('income', 'cost')]
        KbTracker.objects.create(kb=self.a, enabled=True, fields=[{'label': 'Ignore'}])
        self.docs = [Document.objects.create(kb=kb, status='completed', original_name=name, md_content='confidential')
                     for kb, name in ((self.a, 'first.pdf'), (self.a, 'other.pdf'), (self.b, 'second.pdf'))]
        self.ids = {str(kb.pk): [str(doc.pk)] for kb, doc in [(self.a, self.docs[0]), (self.b, self.docs[2])]}
        self.url = reverse('kb:digest_design_new')
        token = uuid.uuid4()
        self.draft_url = reverse('kb:digest_design_draft', args=[token])
        self.data = {'token': token, 'revision': 0, 'action': 'talk', 'message': 'Compare',
                     'libraries': [self.a.pk, self.b.pk], 'document_ids': json.dumps(self.ids)}

    def test_readable_catalogue_and_scope_checks_before_model_call(self):
        endpoint = reverse('kb:digest_design_documents')
        page = self.client.get(endpoint, {'library': self.a.pk, 'q': 'first'})
        self.assertEqual([d['name'] for d in page.json()['documents']], ['first.pdf'])
        self.assertNotContains(page, 'confidential')
        self.assertEqual(self.client.get(endpoint, {'library': self.a.pk, 'page': 0}).status_code, 400)
        self.b.created_by = get_user_model().objects.create_user('other')
        self.b.save()
        self.assertEqual(self.client.get(endpoint, {'library': self.b.pk}).status_code, 404)
        self.b.created_by = self.user
        self.b.save()
        wrong = {str(self.a.pk): [str(self.docs[2].pk)]}
        with patch('kb.digest_design.infer_digest') as model:
            for raw in ('null', '...', '[]', json.dumps(wrong), json.dumps({str(self.a.pk): []})):
                response = self.client.post(self.url, {**self.data, 'document_ids': raw})
                self.assertEqual(response.status_code, 400)
            model.assert_not_called()
        self.assertFalse(DigestDesignDraft.objects.exists())

    def test_queued_selection_survives_clarification_rehearsal_approval_and_edit(self):
        with self.captureOnCommitCallbacks(execute=False):
            response = self.client.post(self.url, self.data, HTTP_X_DIGEST_BACKGROUND='1')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.client.get(self.draft_url).context['document_ids'], self.ids)
        draft = DigestDesignDraft.objects.get()
        with patch('kb.digest_design.infer_digest', return_value=answer(None, 'Which key?')) as model, \
                patch.object(activity, 'connections'), patch.object(activity, 'close_old_connections'):
            activity._execute(draft.pk, draft.active_turn['id'])
        prompt = json.loads(model.call_args.args[0][1]['content'])
        self.assertEqual([s['pinned_documents'] for s in prompt['sources']], [1, 1])
        self.assertNotIn('confidential', str(prompt))
        self.assertNotIn('Ignore', str(prompt))
        self.assertEqual(self.client.get(self.draft_url).context['document_ids'], self.ids)
        with patch('kb.digest_design.infer_digest', return_value=answer(proposal())):
            update = {**self.data, 'revision': 1}
            del update['document_ids']  # an older client should not silently remove the selection
            self.assertEqual(self.client.post(self.draft_url, update).status_code, 302)
        with patch('kb.report_documents.invoke', return_value={'rows': []}) as extraction:
            preview = self.client.post(self.draft_url, {'action': 'preview', 'revision': 2})
            self.assertEqual(preview.status_code, 200)
            self.assertCountEqual([c.args[1]['name'] for c in extraction.call_args_list], ['first.pdf', 'second.pdf'])
        apply = {'action': 'apply', 'revision': 2}
        self.assertEqual(self.client.post(self.draft_url, apply).status_code, 302)
        plan = FeedReportPlan.objects.get()
        self.assertEqual(plan.spec['document_ids'], self.ids)
        detail = self.client.get(reverse('kb:digest_library_plan', args=[plan.pk]))
        self.assertContains(detail, 'first.pdf')
        self.assertNotContains(detail, 'other.pdf')
        self.assertEqual(self.client.post(self.draft_url, {'action': 'clear', 'revision': 2}).status_code, 302)
        self.assertEqual(self.client.get(self.draft_url).context['document_ids'], self.ids)
        with patch('kb.digest_design.infer_digest', return_value=answer(proposal())) as model:
            edit = self.client.post(self.draft_url, {**self.data, 'document_ids': '{}', 'revision': 3})
            self.assertEqual(edit.status_code, 302)
        self.assertTrue(json.loads(model.call_args.args[0][1]['content'])['sources_changed'])
        self.assertEqual(self.client.post(self.draft_url, {**apply, 'revision': 4}).status_code, 302)
        plan.refresh_from_db()
        self.assertNotIn('document_ids', plan.spec)

    def test_disabled_selection_cannot_be_approved_or_leak_its_name(self):
        with patch('kb.digest_design.infer_digest', return_value=answer(proposal())):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        Document.objects.filter(pk=self.docs[0].pk).update(status='disabled')
        for action in ('preview', 'apply'):
            page = self.client.post(self.draft_url, {'action': action, 'revision': 1})
            self.assertNotContains(page, 'first.pdf', status_code=400)
        self.assertFalse(FeedReportPlan.objects.exists())
