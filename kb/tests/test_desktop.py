import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from io import BytesIO
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from kb.models import DesktopUpload, Document, KbTracker, KnowledgeBase, TrackerRow


class CompanionTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=root, DATA_DIR=root))
        self.owner = get_user_model().objects.create_user('companion-owner')
        self.other = get_user_model().objects.create_user('companion-peer')
        self.kb = KnowledgeBase.objects.create(name='Manual',slug='manual',is_folder=True,
                                               visibility='individual',created_by=self.owner)
        self.key = uuid.uuid4()
        self.url = reverse('kb:desktop_upload',args=[self.kb.slug,self.key])
        self.progress = reverse('kb:desktop_progress')
        self.client.force_login(self.owner)
        self.enqueue = self.enterContext(patch('kb.pipeline.process_document_async'))

    def post(self, name='说明书.txt', content=b'example'):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url,{'file':SimpleUploadedFile(name,content)}, HTTP_X_ENGENIE_USER=str(self.owner.pk))

    def test_combined_pdf_upload_survives_receipt_replay_and_rejects_unsupported_files(self):
        listing = reverse('kb:desktop_libraries')
        self.assertTrue(self.client.get(listing).json()['libraries'][0]['split_pdf_reports'])
        data = {'file': SimpleUploadedFile('notes.txt', b'text'), 'split_pdf_reports': '1'}
        self.assertEqual(self.client.post(self.url, data).status_code, 400)
        self.assertFalse(DesktopUpload.objects.filter(pk=self.key).exists())
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(self.url, {'file': SimpleUploadedFile('reports.PDF', b'%PDF-1.7'), 'split_pdf_reports': '1'})
        self.assertEqual(result.status_code, 201)
        self.assertEqual(self.client.post(self.url).status_code, 200)
        self.assertTrue(Document.objects.get().split_pdf_reports)
        self.enqueue.assert_called_once()
        KnowledgeBase.objects.filter(pk=self.kb.pk).update(table_query=True)
        self.assertFalse(self.client.get(listing).json()['libraries'][0]['split_pdf_reports'])

    def test_library_picker_infers_legacy_types_and_respects_template_purpose(self):
        from kb.models import SharePointSource
        listing = reverse('kb:desktop_libraries')
        def purpose():
            return self.client.get(listing).json()['libraries'][0]['purpose']
        self.assertEqual(purpose(),'documents')
        KbTracker.objects.create(kb=self.kb,enabled=True)
        self.assertEqual(purpose(),'records')
        KnowledgeBase.objects.filter(pk=self.kb.pk).update(table_query=True)
        self.assertEqual(purpose(),'spreadsheets')
        SharePointSource.objects.create(kb=self.kb)
        self.assertEqual(purpose(),'sharepoint')
        KnowledgeBase.objects.filter(pk=self.kb.pk).update(purpose='gallery')
        self.assertEqual(purpose(),'gallery')

    def state(self):
        return self.client.get(self.progress,{'id':str(self.key)}).json()['uploads'][str(self.key)]

    def test_idempotent_upload_real_stages_and_retry(self):
        self.assertEqual(self.post().status_code,201)
        self.assertEqual(self.post().status_code,200)
        doc = Document.objects.get()
        self.assertEqual(doc.original_name,'说明书.txt')
        self.enqueue.assert_called_once_with(doc.pk)
        self.assertEqual(self.state()['state'],'processing')
        Document.objects.update(status='indexing',stage_detail='正在向量化 3/4')
        self.assertEqual(self.state()['detail'],'正在向量化 3/4')
        Document.objects.update(status='failed',error_msg='服务超时')
        self.assertEqual(self.state()['state'],'failed')
        self.client.post(reverse('kb:desktop_retry',args=[self.kb.slug,self.key]))
        self.assertEqual(self.state()['state'],'processing')
        Document.objects.update(status='completed')
        self.assertEqual(self.state()['state'],'done')
        doc.delete()
        self.assertEqual(self.state()['state'],'unavailable')

    def test_current_user_write_scope_csrf_and_account_switch(self):
        mine = reverse('kb:desktop_libraries')
        self.assertEqual(Client().get(mine).status_code,401)
        peer = KnowledgeBase.objects.create(name='Peer',slug='peer',visibility='individual',created_by=self.other)
        self.assertEqual([kb['slug'] for kb in self.client.get(mine).json()['libraries']], [self.kb.slug])
        self.assertEqual(self.client.post(self.url,HTTP_X_ENGENIE_USER=str(self.other.pk)).status_code,403)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.owner)
        self.assertEqual(strict.post(self.url).status_code,403)
        self.assertEqual(self.post().status_code,201)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.progress,{'id':self.key}).json()['uploads'],{})
        self.assertEqual(self.client.post(self.url).status_code,403)
        self.assertEqual(self.client.post(reverse('kb:desktop_upload',args=[peer.slug,self.key])).status_code,409)

    def test_group_is_atomic_idempotent_and_keeps_each_source(self):
        url = reverse('kb:desktop_record', args=[self.kb.slug, self.key])
        names = ['request.txt', 'review.txt', 'approval.txt']
        def send(files=names, count='3', title='Case 017'):
            body = {'file': [SimpleUploadedFile(n, n.encode()) for n in files],
                    'file_count': count, 'item_name': title}
            with self.captureOnCommitCallbacks(execute=True):
                return self.client.post(url, body)
        def available():
            return self.client.get(reverse('kb:desktop_libraries')).json()['libraries'][0]['group_records']
        self.assertFalse(available())
        self.assertEqual(send().status_code, 400)
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label':'Evidence'}])
        self.assertTrue(available())
        for invalid in (send(count='4'), send(title=' '), send(files=[*names[:2], 'bad.exe'])):
            self.assertEqual(invalid.status_code, 400)
        self.assertFalse(DesktopUpload.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(TrackerRow.objects.exists())
        self.assertEqual(send().status_code, 201)
        # An acknowledged operation can be recovered without resending the bodies.
        self.assertEqual(self.client.post(url).status_code, 200)
        self.enqueue.assert_called_once()
        row = tracker.rows.get()
        self.assertEqual(row.item.name, 'Case 017')
        docs = list(row.item.documents.order_by('created_at','pk'))
        self.assertEqual([doc.original_name for doc in docs], names)
        self.assertEqual(DesktopUpload.objects.get().document_ids, [str(doc.pk) for doc in docs])
        Document.objects.filter(pk__in=[d.pk for d in docs[:2]]).update(status='completed')
        Document.objects.filter(pk=docs[-1].pk).update(status='failed', error_msg='timeout')
        self.assertEqual(self.state()['state'], 'failed')
        self.client.post(reverse('kb:desktop_retry',args=[self.kb.slug,self.key]))
        self.assertEqual(list(row.item.documents.order_by('created_at','pk').values_list('status',flat=True)),
                         ['completed','completed','pending'])
        self.assertEqual(tracker.rows.count(), 1)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_group_over_100_files_has_one_record_and_one_receipt(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        url = reverse('kb:desktop_record', args=[self.kb.slug, self.key])
        names = [f'source-{i:03}.txt' for i in range(101)]
        body = {'file': [SimpleUploadedFile(name, name.encode()) for name in names],
                'file_count': str(len(names)), 'item_name': 'Case 101'}
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, body)
        self.assertEqual(response.status_code, 201, response.content[:500])
        docs = list(tracker.rows.get().item.documents.order_by('created_at', 'pk'))
        self.assertEqual([doc.original_name for doc in docs], names)
        self.assertEqual(DesktopUpload.objects.get().document_ids, [str(doc.pk) for doc in docs])
        for doc in (docs[0], docs[-1]):
            self.assertEqual(Path(doc.file.path).read_bytes(), doc.original_name.encode())
        self.enqueue.assert_called_once()

    def test_group_capability_requires_enabled_document_tracker_but_fields_are_optional(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=False, fields=[])
        url = reverse('kb:desktop_libraries')
        self.assertFalse(self.client.get(url).json()['libraries'][0]['group_records'])
        tracker.enabled = True
        tracker.save(update_fields=['enabled'])
        self.assertTrue(self.client.get(url).json()['libraries'][0]['group_records'])
        self.kb.table_query = True
        self.kb.save()
        self.assertFalse(self.client.get(url).json()['libraries'][0]['group_records'])
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse('kb:desktop_record', args=[self.kb.slug,self.key])).status_code,403)

    def test_zip_tracks_every_member_and_invalid_files_leave_no_receipt(self):
        self.assertEqual(self.post('bad.exe').status_code,400)
        self.assertFalse(DesktopUpload.objects.exists())
        KbTracker.objects.create(kb=self.kb,enabled=True,fields=[{'label':'code'}])
        raw = BytesIO()
        with ZipFile(raw,'w') as archive:
            archive.writestr('first.txt','one')
            archive.writestr('second.txt','two')
        self.assertEqual(self.post('archive.zip',raw.getvalue()).status_code,201)
        docs = Document.objects.all()
        self.assertEqual(docs.count(),2)
        self.assertEqual(len(set(docs.values_list('tracker_item_id',flat=True))),1)
        Document.objects.filter(pk=docs.first().pk).update(status='completed')
        self.assertEqual(self.state()['state'],'processing')
        docs.update(status='completed')
        self.assertEqual(self.state()['percent'],100)
