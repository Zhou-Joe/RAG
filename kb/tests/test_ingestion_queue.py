from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from kb.models import Document, KnowledgeBase
from kb.ingestion import run_next, recover_interrupted


class IngestionQueueTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('queue-admin',is_staff=True)
        self.kb = KnowledgeBase.objects.create(name='queue',slug='queue',created_by=self.user)
        self.doc = Document.objects.create(kb=self.kb, original_name='x.txt',file='documents/x.txt', file_type='txt')
    def test_queue_claims_oldest_and_only_once(self):
        Document.objects.create(kb=self.kb,original_name='y.txt')
        with patch('kb.pipeline.process_document') as process:
            self.assertTrue(run_next())
            self.assertEqual(process.call_args.args,(str(self.doc.id),))
            self.assertTrue(run_next())
            self.assertFalse(run_next())
            self.assertEqual(process.call_count,2)
    def test_transient_claim_lock_does_not_duplicate_processing(self):
        from django.db import OperationalError
        from django.db.models import QuerySet
        update = QuerySet.update
        locked = True

        def lock_once(rows, **changes):
            nonlocal locked
            if locked and rows.model is Document and changes.get("status") == Document.Status.OCR:
                locked = False
                raise OperationalError("database table is locked: kb_document")
            return update(rows, **changes)

        with patch.object(QuerySet, "update", lock_once), patch("kb.pipeline.process_document") as process:
            self.assertTrue(run_next())
            self.assertFalse(run_next())
        process.assert_called_once_with(str(self.doc.pk))

    def test_restart_requeues_only_interrupted_documents(self):
        self.doc.status = 'indexing'
        self.doc.md_content = 'saved text'
        self.doc.save()
        failed = Document.objects.create(kb=self.kb,original_name='failed.txt',status='failed')
        self.assertEqual(recover_interrupted(),1)
        self.doc.refresh_from_db(); failed.refresh_from_db()
        self.assertEqual((self.doc.status,self.doc.md_content),('pending','saved text'))
        self.assertEqual(failed.status,'failed')
    def test_retry_preserves_ocr_and_rejects_duplicate_submission(self):
        self.doc.status='failed'; self.doc.md_content='saved text'; self.doc.save()
        self.client.force_login(self.user)
        url=reverse('kb:doc_retry',args=[self.kb.slug,self.doc.id])
        with patch('kb.pipeline.process_document_async') as enqueue:
            self.assertEqual(self.client.post(url).status_code,302)
            self.assertEqual(self.client.post(url).status_code,409)
            enqueue.assert_called_once_with(self.doc.id)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.md_content,'saved text')
        self.assertEqual(self.doc.status,'pending')
    def test_saved_ocr_resume_does_not_repeat_parser(self):
        self.doc.md_content='saved text'; self.doc.save()
        with patch('kb.pipeline.run_ocr_with_images') as ocr, patch('kb.pipeline.run_indexing',return_value=9), patch('kb.tracker.run_extraction_async'):
            from kb.pipeline import process_document
            process_document(str(self.doc.id))
            ocr.assert_not_called()
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status,self.doc.chunk_count),('completed',9))

    def test_retry_cannot_expand_department_permissions(self):
        from kb.models import DEPARTMENT_GENERAL
        outsider=get_user_model().objects.create_user('queue-outsider')
        self.doc.status='failed'; self.doc.save()
        self.kb.department='Restricted'; self.kb.save()
        self.client.force_login(outsider)
        with patch('kb.pipeline.process_document_async') as enqueue:
            result=self.client.post(reverse('kb:doc_retry',args=[self.kb.slug,self.doc.id]))
        self.assertIn(result.status_code,[302,403,404])
        enqueue.assert_not_called()
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status,'failed')

    def test_retry_requires_csrf(self):
        from django.test import Client
        self.doc.status='failed'; self.doc.save()
        client=Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        with patch('kb.pipeline.process_document_async') as enqueue:
            response=client.post(reverse('kb:doc_retry',args=[self.kb.slug,self.doc.id]))
        self.assertEqual(response.status_code,403)
        enqueue.assert_not_called()

    def test_progress_reports_saved_batch_count(self):
        self.doc.status='indexing'; self.doc.stage_detail='正在向量化 4/8 个片段；已完成片段可续传'; self.doc.save()
        self.client.force_login(self.user)
        response=self.client.get(reverse('kb:doc_status',args=[self.kb.slug]))
        self.assertEqual(response.json()['docs'][0]['progress'],62)

    def test_unexpected_job_failure_does_not_stall_queue(self):
        with patch('kb.pipeline.process_document',side_effect=RuntimeError('crash')):
            self.assertTrue(run_next())
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status,'failed')
        self.assertFalse(run_next())

    def test_poll_cursor_sends_only_updates_and_removals(self):
        self.client.force_login(self.user)
        other = Document.objects.create(kb=self.kb, original_name='another.txt', status='completed')
        url = reverse('kb:doc_status',args=[self.kb.slug])
        initial = self.client.get(url, {'poll':1}).json()
        self.assertFalse(initial['incremental'])
        same = self.client.get(url, {'poll':1, 'cursor':initial['cursor']}).json()
        self.assertTrue(same['incremental'])
        self.assertEqual(same['docs'], [])
        self.doc.status = 'completed'
        self.doc.save()
        removed = str(other.pk)
        other.delete()
        delta = self.client.get(url, {'poll':1, 'cursor':same['cursor']}).json()
        self.assertEqual([d['id'] for d in delta['docs']], [str(self.doc.pk)])
        self.assertEqual(delta['removed'], [removed])
        self.assertFalse(delta['processing'])
        restored = self.client.get(url, {'poll':1, 'cursor':'expired'}).json()
        self.assertFalse(restored['incremental'])
        self.assertEqual(restored['docs'], self.client.get(url).json()['docs'])

    def test_queue_health_counts_stages_without_login(self):
        Document.objects.create(kb=self.kb,original_name='a.txt',status='pending')
        Document.objects.create(kb=self.kb,original_name='b.pdf',status='ocr',stage_detail='解析中…')
        Document.objects.create(kb=self.kb,original_name='c.pdf',status='completed')
        response=self.client.get('/health/queue/')   # 不登录：外部由平台网关 Basic 挡
        self.assertEqual(response.status_code,200)
        body=response.json()
        # pending=2：本条新建的 + setUp 里那份默认待处理的
        self.assertEqual((body['pending'],body['ocr'],body['indexing']),(2,1,0))
        self.assertEqual((body['current']['name'],body['current']['stage']),('b.pdf','解析中…'))
        self.assertGreaterEqual(body['current']['stage_age_s'],0)
        self.assertNotIn('parser',body)   # 没开共享服务模式就不探测解析服务

    def test_queue_health_reveals_stalled_document(self):
        from django.utils import timezone
        import datetime
        stuck=Document.objects.create(kb=self.kb,original_name='z.pdf',status='ocr',stage_detail='解析中…')
        Document.objects.filter(id=stuck.id).update(updated_at=timezone.now()-datetime.timedelta(minutes=40))
        body=self.client.get('/health/queue/').json()
        self.assertGreaterEqual(body['current']['stage_age_s'],2390)   # 一眼看出这份卡了 40 分钟


from django.test import TransactionTestCase, override_settings
import tempfile
import threading
from pathlib import Path


class HostQueueConcurrencyTests(TransactionTestCase):
    def test_two_workers_share_one_host_lock_and_process_serially(self):
        from kb.ingestion import _loop, _wake
        kb=KnowledgeBase.objects.create(name='host',slug='host')
        first=Document.objects.create(kb=kb,original_name='first.txt')
        second=Document.objects.create(kb=kb,original_name='second.txt')
        entered=threading.Event(); release=threading.Event(); finished=threading.Event(); stop=threading.Event()
        calls=[]; active=0; peak=0; guard=threading.Lock()
        def process(doc_id):
            nonlocal active,peak
            with guard:
                active+=1; peak=max(peak,active); calls.append(doc_id)
            if doc_id==str(first.id):
                entered.set()
                if not release.wait(5):
                    raise AssertionError('test release timed out')
            Document.objects.filter(id=doc_id).update(status='completed')
            with guard: active-=1
            if doc_id==str(second.id): finished.set()
        with tempfile.TemporaryDirectory() as root, override_settings(DATA_DIR=Path(root)), patch('kb.pipeline.process_document',side_effect=process):
            workers=[threading.Thread(target=_loop,args=(stop,),daemon=True) for _ in range(2)]
            try:
                for worker in workers: worker.start()
                self.assertTrue(entered.wait(5))
                self.assertEqual(calls,[str(first.id)])
                release.set()
                self.assertTrue(finished.wait(5))
            finally:
                release.set(); stop.set(); _wake.set()
                for worker in workers: worker.join(5)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(calls,[str(first.id),str(second.id)])
        self.assertEqual(peak,1)

    def test_broken_restart_recovery_does_not_kill_the_worker(self):
        """重启恢复这一步出错只是少做一步，线程不能退出：它一死整条队列停摆，
        处理中的文件永远卡在原阶段，直到有人再上传才可能被重新拉起。"""
        from kb.ingestion import _loop, _wake
        kb=KnowledgeBase.objects.create(name='recover',slug='recover')
        doc=Document.objects.create(kb=kb,original_name='go.txt')
        done=threading.Event(); stop=threading.Event()
        def process(doc_id):
            Document.objects.filter(id=doc_id).update(status='completed')
            done.set()
        with tempfile.TemporaryDirectory() as root, override_settings(DATA_DIR=Path(root)), \
                patch('kb.ingestion.recover_interrupted',side_effect=RuntimeError('db hiccup')), \
                patch('kb.pipeline.process_document',side_effect=process), \
                self.assertLogs('kb.ingestion',level='ERROR'):
            worker=threading.Thread(target=_loop,args=(stop,),daemon=True)
            worker.start()
            try:
                self.assertTrue(done.wait(5))
            finally:
                stop.set(); _wake.set(); worker.join(5)
        self.assertFalse(worker.is_alive())

    def test_group_parse_overlaps_index_with_only_one_writer_and_recovers_from_failure(self):
        from kb.models import KbTracker, TrackerItem
        from kb.ingestion import _loop, _wake
        kb = KnowledgeBase.objects.create(name='Group', slug='group-timing')
        item = TrackerItem.objects.create(tracker=KbTracker.objects.create(kb=kb), name='Group')
        docs = [Document.objects.create(kb=kb, tracker_item=item, original_name=f'{i}.txt',
                                        file=f'documents/{i}.txt', file_type='txt') for i in range(3)]
        first_writer, next_parsed, last_written, stop = (threading.Event() for _ in range(4))
        writers = []
        mutex = threading.Lock()

        def parse(path, file_type, on_progress):
            if path.name == '1.txt':
                if not first_writer.wait(5):
                    raise AssertionError('first index never started')
                next_parsed.set()
            return path.name, {}, None

        def index(md, *args, **kwargs):
            if not mutex.acquire(blocking=False):
                raise AssertionError('concurrent vector writers')
            try:
                writers.append(md)
                if md == '0.txt':
                    first_writer.set()
                    if not next_parsed.wait(5):
                        raise AssertionError('no overlap')
                if md == '1.txt':
                    raise RuntimeError('index unavailable')
                if md == '2.txt':
                    last_written.set()
                return 3
            finally:
                mutex.release()

        with tempfile.TemporaryDirectory() as root, override_settings(DATA_DIR=Path(root)), \
                patch('kb.pipeline.run_ocr_with_images', side_effect=parse), \
                patch('kb.pipeline.run_indexing', side_effect=index), patch('kb.tracker.run_extraction_async'):
            worker = threading.Thread(target=_loop, args=(stop,), daemon=True)
            worker.start()
            try:
                self.assertTrue(last_written.wait(10))
            finally:
                stop.set(); _wake.set(); worker.join(5)
        self.assertEqual(writers, ['0.txt', '1.txt', '2.txt'], list(item.documents.values_list('error_msg',flat=True)))
        self.assertEqual(list(item.documents.order_by('created_at').values_list('status', flat=True)),
                         ['completed','failed','completed'])
        self.assertEqual(Document.objects.get(pk=docs[1].pk).md_content, '1.txt')
