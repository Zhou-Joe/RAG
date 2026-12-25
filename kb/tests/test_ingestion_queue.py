from unittest.mock import MagicMock, patch
import json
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
    def test_a_ready_document_goes_ahead_of_an_older_pdf_waiting_for_its_text(self):
        from datetime import timedelta
        from django.utils import timezone
        pdf = Document.objects.create(kb=self.kb,original_name='older.pdf',file_type='pdf',md_content='')
        Document.objects.filter(pk=pdf.pk).update(created_at=timezone.now()-timedelta(days=1))
        with patch('kb.pipeline.process_document') as process:
            self.assertTrue(run_next())
            self.assertEqual(process.call_args.args,(str(self.doc.id),))
            self.assertTrue(run_next())
            self.assertEqual(process.call_args.args,(str(pdf.id),))
            self.assertFalse(run_next())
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
        response=self.client.get('/health/queue/')
        self.assertEqual(response.status_code,200)
        body=response.json()
        # pending=2：本条新建的 + setUp 里那份默认待处理的
        self.assertEqual(body, {'pending': 2, 'ocr': 1, 'indexing': 0})
        self.client.force_login(self.user)
        body = self.client.get('/health/queue/').json()
        self.assertEqual((body['current']['name'],body['current']['stage']),('b.pdf','解析中…'))
        self.assertGreaterEqual(body['current']['stage_age_s'],0)
        self.assertNotIn('parser',body)   # 没开共享服务模式就不探测解析服务

    def test_queue_health_embeds_a_test_image_on_request(self):
        """&embedding=image：拿一张色块走一遍应用自己的 embedding 客户端，报是否按单一键发图片、维数和报错；
        密钥不回显。不带这个参数时不发任何请求。"""
        self.client.force_login(self.user)
        client = MagicMock()
        client._endpoint.return_value = "http://gate:18086/v1"
        client._single_key_images.return_value = True
        client.model = "embeddinggemma-2"
        client.embed_contents.return_value = [[0.1, 0.2, 0.3]]
        with patch("kb.pipeline._embeddings", return_value=client):
            info = self.client.get("/health/queue/?embedding=image").json()["embedding_image"]
        self.assertEqual((info["ok"], info["dimensions"], info["single_key_images"], info["base"]),
                         (True, 3, True, "http://gate:18086/v1"))
        self.assertEqual([part["type"] for part in client.embed_contents.call_args.args[0][0]], ["image"])
        client.embed_contents.side_effect = RuntimeError("Error code: 400 - key sk-abcdefghijklmnopqrstuvwxyz123 rejected")
        with patch("kb.pipeline._embeddings", return_value=client):
            info = self.client.get("/health/queue/?embedding=image").json()["embedding_image"]
        self.assertEqual((info["ok"], info["error"]), (False, "RuntimeError: Error code: 400 - key sk-… rejected"))
        with patch("kb.pipeline._embeddings") as build:
            build.return_value = MagicMock(model="text-embedding")   # 没有图片入口的客户端：只报不试
            self.assertEqual(self.client.get("/health/queue/?embedding=image").json()["embedding_image"]["ok"], False)
            self.assertNotIn("embedding_image", self.client.get("/health/queue/").json())
        self.assertEqual(build.call_count, 1)

    def test_queue_health_reveals_stalled_document(self):
        self.client.force_login(self.user)
        from django.utils import timezone
        import datetime
        stuck=Document.objects.create(kb=self.kb,original_name='z.pdf',status='ocr',stage_detail='解析中…')
        Document.objects.filter(id=stuck.id).update(updated_at=timezone.now()-datetime.timedelta(minutes=40))
        body=self.client.get('/health/queue/').json()
        self.assertGreaterEqual(body['current']['stage_age_s'],2390)   # 一眼看出这份卡了 40 分钟

    def test_queue_health_shows_why_recent_documents_failed(self):
        """管理员可以从队列诊断查看最近失败的阶段与原因。"""
        self.client.force_login(self.user)
        from django.utils import timezone
        import datetime
        Document.objects.filter(id=self.doc.id).update(status='failed',error_msg='Page 1/3: OvisOCR3 inference failed (HTTP 400)')
        old=Document.objects.create(kb=self.kb,original_name='old.pdf',status='failed',error_msg='上个月的旧失败')
        Document.objects.filter(id=old.id).update(updated_at=timezone.now()-datetime.timedelta(days=3))
        body=self.client.get('/health/queue/').json()
        self.assertEqual(body['failed_24h'],1)   # 三天前那份不算
        self.assertEqual(body['last_failed'][0]['name'],'x.txt')
        self.assertIn('HTTP 400',body['last_failed'][0]['error'])
        self.assertGreaterEqual(body['last_failed'][0]['age_s'],0)
        # 密钥字段不会出现在这里：?parser=1 只报地址和模型名
        with patch('kb.config.ocr_settings',return_value={'api_base':'http://10.0.0.5:8000/v1','api_key':'sk-secret-value','model':'OvisOCR3'}), \
                patch('kb.ocr_client.probe',return_value={'ok':True,'status':200,'model':'OvisOCR3','detail':'可达'}):
            probed=self.client.get('/health/queue/?parser=1').json()
        self.assertEqual(probed['ocr'],{'base':'http://10.0.0.5:8000/v1','model':'OvisOCR3'})
        self.assertNotIn('sk-secret-value',json.dumps(probed))

    def test_queue_health_shows_last_sharepoint_sync_failure(self):
        """管理员能区分 Entra 发令牌失败和工作流拒绝访问。"""
        self.client.force_login(self.user)
        from kb.models import SharePointRun, SharePointSource
        source=SharePointSource.objects.create(kb=self.kb,auth_mode='application',interval_minutes=15,enabled=True)
        SharePointRun.objects.create(source=source,trigger='schedule',status='failed',
                                     error='工作流拒绝访问（HTTP 401）。请检查令牌、触发器允许的身份及租户策略。')
        body=self.client.get('/health/queue/').json()
        row=next(r for r in body['sharepoint'] if r['kb']==self.kb.name)
        self.assertEqual((row['auth'],row['enabled'],row['interval_min']),('application',True,15))
        self.assertEqual(row['run']['status'],'failed')
        self.assertIn('HTTP 401',row['run']['error'])
        # 加密连接配置（流 URL、租户、应用 ID、密钥）不出现在这里
        self.assertNotIn('connection',json.dumps(row))
        # 行的 flows/tenant/app 只放标识符：主机+工作流 GUID，不含签名
        self.assertEqual(row['flows'],[])

    def test_queue_health_sharepoint_live_probe_uses_saved_credentials(self):
        """管理员的连接诊断使用已保存的工作流凭据。"""
        self.client.force_login(self.user)
        from kb.models import SharePointSource
        from kb.sharepoint_client import pack
        kb2=KnowledgeBase.objects.create(name='sp live',slug='sp-live')
        SharePointSource.objects.create(kb=kb2,auth_mode='bearer',folder='docs',connection=pack(
            {'secret':'tok','list_url':'https://x.environment.api.powerplatform.com/workflows/g1/triggers/manual/paths/invoke?api-version=1'}))
        def ok(url,**options):
            return 200,{'content-type':'application/json'},json.dumps(
                {'value':[{'Id':'i1','Name':'a.pdf','Path':'/docs/a.pdf'}]}).encode()
        with patch('kb.sharepoint_client.read_url',side_effect=ok):
            body=self.client.get('/health/queue/?sharepoint=sp-live').json()
        self.assertEqual((body['sharepoint_test']['ok'],body['sharepoint_test']['listed']),(True,1))
        with patch('kb.sharepoint_client.read_url',side_effect=lambda url,**o:(401,{},b'{}')):
            body=self.client.get('/health/queue/?sharepoint=sp-live').json()
        self.assertIn('HTTP 401',body['sharepoint_test']['error'])
        row=next(r for r in body['sharepoint'] if r['slug']=='sp-live')
        self.assertEqual(row['flows'],['x.environment.api.powerplatform.com/g1'])
        self.assertNotIn('tok',json.dumps(body))   # 凭据不回显

    def test_queue_health_sharepoint_probe_reads_a_personal_entra_library_page_by_page(self):
        """个人 Entra 凭据的库：探测要走 runtime_config（直接读已存配置会误报「请填写凭据」），并逐页
        报秒数、行数和是否还有下一页；&pages=N 到上限即停，不把一次诊断拖成几小时。"""
        import uuid
        from django.contrib.auth import get_user_model
        from kb.feed_credentials import _cipher
        from kb.models import PersonalEntraConnection, SharePointSource
        from kb.sharepoint_client import pack
        owner=get_user_model().objects.create_user('sp-owner', is_staff=True)
        self.client.force_login(owner)
        tenant,app=uuid.uuid4(),uuid.uuid4()
        kb2=KnowledgeBase.objects.create(name='sp personal',slug='sp-personal',created_by=owner)
        SharePointSource.objects.create(kb=kb2,auth_mode='application',entra_owner=owner,connection=pack(
            {'layout':'single','tenant_id':str(tenant),'client_id':str(app),
             'list_url':'https://x.environment.api.powerplatform.com/workflows/g1/triggers/manual/paths/invoke?api-version=1'}))
        PersonalEntraConnection.objects.create(user=owner,tenant_id=tenant,client_id=app,
            encrypted_secret=_cipher(create=True).encrypt(b'personal-secret').decode())
        pdf=b'%PDF-1.4 hello'
        token=json.dumps({'access_token':'app-token','expires_in':300}).encode()
        first=json.dumps({'value':[{'Id':'i1','Name':'a.pdf','Path':'a.pdf'}],'nextCursor':'c2'}).encode()
        second=json.dumps({'value':[{'Id':'i2','Name':'b.pdf','Path':'b.pdf'}]}).encode()
        def flow(url,**options):
            body=options.get('json_body')
            if 'login.microsoftonline.com' in url:return 200,{'content-type':'application/json'},token
            if body.get('operation')=='content':return 200,{'content-type':'application/octet-stream'},pdf
            return 200,{'content-type':'application/json'},second if body.get('cursor') else first
        with patch('kb.sharepoint_client.read_url',side_effect=flow):
            body=self.client.get('/health/queue/?sharepoint=sp-personal&content=1').json()
        test=body['sharepoint_test']
        self.assertEqual((test['ok'],test['listed'],test['supported'],test['sample'],test['cut']),(True,2,2,'a.pdf',False))
        self.assertEqual([(page['rows'],page['more']) for page in test['pages']],[(1,True),(1,False)])
        # 清单的列名（不记内容）和没有版本标记的文件数：后者不为 0 时，下一轮要重新读取已同步的文件
        self.assertEqual((test['row_keys'],test['unstamped']),(['Id','Name','Path'],2))
        self.assertEqual((test['content_name'],test['content_bytes']),('a.pdf',len(pdf)))
        self.assertEqual((test['files'][0]['name'],test['files'][0]['bytes'],test['files'][0]['expected_size']),
                         ('a.pdf',len(pdf),None))   # 每个文件一条：名称、正文字节数、清单里的大小
        with patch('kb.sharepoint_client.read_url',side_effect=flow):
            test=self.client.get('/health/queue/?sharepoint=sp-personal&pages=1').json()['sharepoint_test']
        self.assertEqual((test['ok'],test['cut'],len(test['pages'])),(True,True,1))
        with patch('kb.sharepoint_client.read_url',side_effect=flow):
            test=self.client.get('/health/queue/?sharepoint=sp-personal&tree=1').json()['sharepoint_test']
        # &tree=1：前两级文件夹的文件数 / 可入库数，以及清单顺序最前的文件——上限先轮到谁、路径筛选怎么填
        self.assertEqual((test['folders'],test['first']),([['(根目录)',2,2]],['a.pdf','b.pdf']))
        self.assertNotIn('personal-secret',json.dumps(body))   # 凭据不回显
        row=next(r for r in body['sharepoint'] if r['slug']=='sp-personal')
        self.assertEqual((row['busy'],row['queued'],row['files_current'],row['files_pending']),(False,False,0,0))

    def test_queue_health_search_probe_times_each_retrieval_stage(self):
        """管理员可以查看检索各阶段的耗时。"""
        self.client.force_login(self.user)
        kb2=KnowledgeBase.objects.create(name='search probe',slug='search-probe')
        class Collection:
            def count(self):return 7
            def query(self,**kwargs):return {"documents":[["a","b"]]}
        class Store:
            _collection=Collection()
            embeddings=type('E',(),{'embed_query':lambda self,text:[0.1,0.2]})()
            def __enter__(self):return self
            def __exit__(self,*exc):return False
        rerank_cfg={'enabled':True,'base_url':'http://rr.example/v1','model':'rr-m','api_key':'SECRET-RR'}
        emb_cfg={'base_url':'http://emb.example/v1','api_key':'SECRET-EMB','model':'emb-m','dimensions':2}
        with patch('kb.retriever.kb_vectorstore',lambda slug,opener=None:Store()), \
                patch('kb.keyword_index.search',lambda slug,q,limit=20,**kw:[{'text':'t'}]), \
                patch('kb.config.rerank_settings',lambda:rerank_cfg), \
                patch('kb.config.embedding_settings',lambda:emb_cfg), \
                patch('kb.rerank.sanity_check',lambda:{'ok':True,'detail':'期望 top1=index0'}):
            body=self.client.get('/health/queue/?search=search-probe&q=门').json()
        test=body['search_test']
        self.assertTrue(test['ok'])
        self.assertEqual((test['kb'],test['chunks'],test['vector_rows'],test['keyword_rows']),
                         ('search-probe',7,2,1))
        self.assertEqual(test['rerank']['model'],'rr-m')
        self.assertIn('sanity_ms',test['rerank'])
        self.assertIn('open_ms',test)              # 逐段都有毫秒
        self.assertGreaterEqual(test['asgi_sync_workers'],1)
        self.assertNotIn('SECRET',json.dumps(body))  # 密钥不回显
        self.assertFalse(self.client.get('/health/queue/?search=no-such-kb').json()['search_test']['ok'])

    def test_asgi_sync_views_get_a_thread_pool(self):
        """asgiref 3.9 把所有 thread_sensitive 视图钉在同一根线程上，daphne 下整站一次只
        处理一个请求（一次慢检索能把所有人排到分钟外）；这个入口把它换回线程池。"""
        from asgiref.sync import SyncToAsync
        from fos_rag.asgi_threads import allow_parallel_sync_views
        original=SyncToAsync.single_thread_executor
        try:
            self.assertEqual(allow_parallel_sync_views(3),3)
            self.assertEqual(SyncToAsync.single_thread_executor._max_workers,3)
        finally:
            SyncToAsync.single_thread_executor=original


from kb import ocr_queue


class OcrOutageTests(TestCase):
    """OCR 服务连不上是服务的问题，不是文件的：文件留在服务器上，文档回到队列，等服务恢复后自动重试。"""
    def setUp(self):
        from kb.ovisocr import ServiceUnavailable
        ocr_queue.reset()
        self.addCleanup(ocr_queue.reset)
        self.down = ServiceUnavailable('Page 1/2: Cannot connect to the configured OvisOCR3 API')
        self.user = get_user_model().objects.create_user('outage-admin')
        self.kb = KnowledgeBase.objects.create(name='outage', slug='outage', created_by=self.user)
        self.pdf = Document.objects.create(kb=self.kb, original_name='scan.pdf', file='documents/scan.pdf', file_type='pdf')

    def later(self):
        """Pretend the wait before the next attempt has passed."""
        ocr_queue._until = 0.0

    def test_the_file_stays_and_is_read_again_when_the_service_answers(self):
        with patch('kb.pipeline.run_ocr_with_images', side_effect=self.down) as parse:
            self.assertTrue(run_next())
        self.pdf.refresh_from_db()
        self.assertEqual((self.pdf.status, self.pdf.stage_detail, self.pdf.file.name),
                         ('pending', ocr_queue.WAITING, 'documents/scan.pdf'))   # 不判失败：文件原样保留
        self.assertIn('Cannot connect', self.pdf.error_msg)
        self.assertEqual(self.pdf.waiting_reason, ocr_queue.WAITING)
        self.assertTrue(ocr_queue.waiting())
        self.client.force_login(get_user_model().objects.create_user('outage-operator', is_staff=True))
        health = self.client.get('/health/queue/').json()['ocr_service']
        self.assertEqual((health['waiting'], health['pdfs_waiting'], health['pdfs'][0]['name']), (True, 1, 'scan.pdf'))
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse('kb:manage_detail', args=[self.kb.slug])), ocr_queue.WAITING)
        with patch('kb.pipeline.process_document') as process:
            self.assertFalse(run_next())                    # 服务还没恢复：不再派发任何 PDF
            process.assert_not_called()
        self.later()
        with patch('kb.pipeline.run_ocr_with_images', return_value=('read text', {}, None)) as parse, \
                patch('kb.provenance.persist_content_list'), patch('kb.pipeline._finish_document'):
            self.assertTrue(run_next())                     # 等待结束：读的还是服务器上那份文件，不用重新上传
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(parse.call_args.args[0].name, 'scan.pdf')
        self.pdf.refresh_from_db()
        self.assertEqual((self.pdf.status, self.pdf.md_content), ('indexing', 'read text'))
        self.assertFalse(ocr_queue.waiting())

    def test_other_documents_go_on_while_pdfs_wait(self):
        with patch('kb.pipeline.run_ocr_with_images', side_effect=self.down):
            self.assertTrue(run_next())
        notes = Document.objects.create(kb=self.kb, original_name='notes.txt', file_type='txt')
        with patch('kb.pipeline.process_document') as process:
            self.assertTrue(run_next())
            process.assert_called_once_with(str(notes.pk))
            self.assertFalse(run_next())

    def test_each_waiting_pdf_gets_its_turn(self):
        """下一次试的是排在后面的 PDF，不是每次都卡在第一个：都轮过一遍才从头再来。"""
        Document.objects.create(kb=self.kb, original_name='second.pdf', file='documents/second.pdf', file_type='pdf')
        with patch('kb.pipeline.run_ocr_with_images', side_effect=self.down) as parse:
            self.assertTrue(run_next())
            self.later()
            self.assertTrue(run_next())
            self.assertEqual([call.args[0].name for call in parse.call_args_list], ['scan.pdf', 'second.pdf'])
            with patch('kb.pipeline.process_document') as process:
                self.assertFalse(run_next())                # 每份都轮过了：等服务
                process.assert_not_called()
            self.later()
            self.assertTrue(run_next())                     # 都轮过一遍：从头再来，最前面的 PDF 再来一次
            self.assertEqual([call.args[0].name for call in parse.call_args_list], ['scan.pdf', 'second.pdf', 'scan.pdf'])

    def test_a_pdf_the_working_service_keeps_refusing_is_the_documents_problem(self):
        for _ in range(ocr_queue.BLAME_LIMIT + 1):
            with patch('kb.pipeline.run_ocr_with_images', side_effect=self.down):
                self.assertTrue(run_next())
            self.pdf.refresh_from_db()
            ocr_queue.succeeded(object())                   # 期间别的 PDF 入库了：服务是通的
            ocr_queue.new_round()
            self.later()
        self.assertEqual(self.pdf.status, 'failed')
        self.assertIn(ocr_queue.DOC_PROBLEM, self.pdf.error_msg)
        self.assertEqual(self.pdf.waiting_reason, '')
        self.assertNotIn(self.pdf.pk, ocr_queue.tried())

    def test_restart_requeues_only_documents_failed_by_the_outage(self):
        from kb.ingestion import requeue_ocr_outages
        def failed(name, error):
            return Document.objects.create(kb=self.kb, original_name=name, file_type='pdf', status='failed',
                                           error_msg=error)
        outage = failed('a.pdf', 'Page 1/38: Cannot connect to the configured OvisOCR3 API')
        failed('b.pdf', 'Page 1/2: OvisOCR3 inference failed (HTTP 503)')
        failed('c.pdf', 'Page 1/2: 其他 PDF 能正常识别，这份文件重试 3 次仍未成功：'
                        'Page 1/2: Cannot connect to the configured OvisOCR3 API')
        failed('d.pdf', 'Page 1/2: OvisOCR3 returned an invalid JSON fence')
        self.assertEqual(requeue_ocr_outages(), 2)
        outage.refresh_from_db()
        self.assertEqual((outage.status, outage.error_msg, outage.stage_detail), ('pending', '', ocr_queue.WAITING))
        self.assertCountEqual(Document.objects.filter(status='failed').values_list('original_name', flat=True),
                              ['c.pdf', 'd.pdf'])
        self.assertEqual(requeue_ocr_outages(), 0)          # 只放回一次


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
