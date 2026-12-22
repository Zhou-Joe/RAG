import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from kb import pipeline
from kb.agent import _get_llm
from kb.config import llm_settings
from kb.models import ConfigPreset, Document, KnowledgeBase, PersonalService, SiteConfig
from kb.personal_services import current, load_routes, use_routes
from kb.tests.pdf_samples import build_pdf


@contextmanager
def inference_server(name, *, keep_alive=False, tool_reply=None):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1" if keep_alive else "HTTP/1.0"

        def log_message(self, *args):
            pass

        def reply(self, data, status=200, mime='application/json'):
            encoded = data.encode() if isinstance(data, str) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):
            if self.path.endswith('/v1/ocr/prompts'):
                self.reply({'prompts': ['document_markdown']})
                return
            self.reply({'tasks': ['document_markdown']})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, self.headers.get('Authorization'), data))
            self.server.session_ids.append(self.headers.get('X-Session-Id'))
            self.server.peers.append(self.client_address)
            if self.server.failure == 'unavailable':
                self.reply({'error': 'offline'}, 503)
            elif self.path.endswith('/embeddings'):
                vector = [1.0] if self.server.failure == 'dimension' else [0.5, 0.8]
                self.reply({'model':'common-embed', 'data':[{'embedding':vector, 'index':i,
                            'object':'embedding'} for i in range(len(data['input']))]})
            elif self.path.endswith('/v1/ocr/batch'):
                self.reply({'results': [{'status': 'ok', 'markdown': name + ' page'} for _ in data['items']]})
            elif self.path.endswith('/ocr_batch'):
                self.reply({'texts':[name + ' page'] * len(data['pages'])})
            elif data.get('stream'):
                delta, finish = {'role':'assistant','content':name}, 'stop'
                if tool_reply:
                    tool, args = tool_reply(data)
                    delta = {'role':'assistant', 'tool_calls':[{'index':0, 'id':'test-call', 'type':'function',
                             'function':{'name':tool, 'arguments':json.dumps(args)}}]}
                    finish = 'tool_calls'
                frame = {'id':'chat-test', 'model':data['model'], 'object':'chat.completion.chunk',
                         'choices':[{'index':0,'delta':delta,'finish_reason':None}]}
                content = 'data: ' + json.dumps(frame) + '\n\n'
                if self.server.failure != 'partial':
                    frame['choices'][0].update(delta={}, finish_reason=finish)
                    content += 'data: ' + json.dumps(frame) + '\n\ndata: [DONE]\n\n'
                self.reply(content, mime='text/event-stream')
            else:
                self.reply({'id':'chat-test','model':data['model'],'object':'chat.completion',
                            'choices':[{'index':0,'message':{'role':'assistant','content':name},'finish_reason':'stop'}]})
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.failure = ''
    server.base = 'http://127.0.0.1:' + str(server.server_port)
    server.calls = calls
    server.session_ids = []
    server.peers = []
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval':0.03}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class PersonalServiceTests(TransactionTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root))
        self.site = self.enterContext(inference_server('system'))
        self.own = self.enterContext(inference_server('personal'))
        self.user = get_user_model().objects.create_user('owner')
        self.other = get_user_model().objects.create_user('other')
        self.client.force_login(self.user)
        config = SiteConfig.get()
        for kind, field in [('llm','llm_base_url'),('embedding','embedding_base_url'),('ocr','ocr_api_base')]:
            suffix = '' if kind == 'ocr' else '/v1'
            setattr(config, field, self.site.base + suffix)
            setattr(config, kind+'_api_key','admin-key')
            setattr(config, kind+'_model','common-embed' if kind=='embedding' else 'default-model')
            ConfigPreset.objects.create(category=kind, name=kind, data={field:self.own.base+suffix})
        config.embedding_dimensions=2
        config.save()

    def save(self, kind, action='save', **extra):
        data={'kind':kind, 'action':action, 'base_url':self.own.base + ('' if kind=='ocr' else '/v1'),
              'model':'my-model', 'api_key':'my-key', **extra}
        return self.client.post(reverse('accounts:services'), data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def test_personal_and_draft_tests_use_paddle_batch_without_overwriting_site(self):
        from kb.config import ocr_settings
        before = ocr_settings()
        self.assertTrue(self.save('ocr', 'test', model='PaddleOCR-VL-1.8').json()['ok'])
        self.user.is_staff = True
        self.user.save()
        result = self.client.post(reverse('kb:settings'), {
            'action': 'ocr_preset_test', 'ocr_api_base': self.own.base + '/v1', 'ocr_api_key': 'draft-key',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest').json()
        self.assertTrue(result['ok'], result)
        self.assertEqual([(path, key, data['prompt_name']) for path, key, data in self.own.calls], [
            ('/v1/ocr/batch', 'Bearer my-key', 'document_markdown'),
            ('/v1/ocr/batch', 'Bearer draft-key', 'document_markdown')])
        self.assertFalse(self.site.calls)
        self.assertFalse(PersonalService.objects.exists())
        self.assertEqual(ocr_settings(), before)

    def test_settings_keys_are_private_and_bound_to_the_saved_url(self):
        self.assertTrue(self.save('llm',user_id=self.other.pk).json()['ok'])
        row=PersonalService.objects.get()
        self.assertEqual(row.user_id,self.user.pk)
        self.assertNotIn('my-key',row.encrypted_key)
        self.assertNotContains(self.client.get(reverse('accounts:services')),'my-key')
        self.assertNotContains(self.client.get(reverse('accounts:services')),'admin-key')
        self.assertTrue(self.save('llm',api_key='').json()['ok'])
        self.assertEqual(load_routes(self.user.pk)['llm'].key,'my-key')
        self.assertTrue(self.save('llm',base_url=self.site.base+'/v1',api_key='').json()['ok'])
        self.assertFalse(load_routes(self.user.pk)['llm'].key)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse('accounts:services')),'个人服务优先')
        self.save('llm','reset',user_id=self.user.pk)
        self.assertTrue(PersonalService.objects.filter(user=self.user).exists())
        self.client.force_login(self.user)
        self.assertTrue(self.save('llm','reset').json()['ok'])
        self.assertEqual(load_routes(self.user.pk),{})

    def test_models_use_separate_credentials_and_replay_incomplete_stream_once(self):
        self.save('llm')
        with use_routes(load_routes(self.user.pk)):
            llm=_get_llm(llm_settings()).bind(extra_headers={'X-Session-Id':'tracker-record-a'})
            self.assertEqual(llm.invoke('hello').content,'personal')
            self.assertEqual(''.join(c.content for c in llm.stream('hello')),'personal')
            self.own.failure='partial'
            async def answer():
                return ''.join([c.content async for c in llm.astream('hello')])
            self.assertEqual(asyncio.run(answer()),'system')
            self.assertIsNone(current('llm'))
        self.assertEqual(len(self.site.calls),1)
        self.assertEqual({call[1] for call in self.own.calls},{'Bearer my-key'})
        self.assertEqual({call[2]['model'] for call in self.own.calls},{'my-model'})
        self.assertEqual(self.site.calls[0][1:2],('Bearer admin-key',))
        self.assertEqual(self.site.calls[0][2]['model'],'default-model')
        self.assertEqual(self.own.session_ids, ['tracker-record-a'] * 3)
        self.assertEqual(self.site.session_ids, ['tracker-record-a'])
        with use_routes(load_routes(self.other.pk)):
            self.assertEqual(_get_llm(llm_settings()).invoke('hello').content,'system')
        self.assertIsNone(self.site.session_ids[-1])

    def test_detached_chat_job_keeps_the_requesting_accounts_service(self):
        self.save('llm')
        self.async_client.cookies = self.client.cookies

        async def answer(message, thread, kb, config):
            model = _get_llm(config['llm'])
            reply = await model.ainvoke(message)
            yield 'token', {'text': reply.content}
            yield 'complete', {'ok': True}

        async def consume():
            response = await self.async_client.post(reverse('kb:stream'), {
                'message': 'hello', 'thread_id': 'personal-service-integration'})
            return b''.join([part async for part in response.streaming_content]).decode()

        with patch('kb.agent.run_agent_stream', side_effect=answer):
            wire = asyncio.run(consume())
        self.assertIn('personal', wire)
        self.assertEqual(len(self.own.calls), 1)
        self.assertEqual(self.site.calls, [])

    def test_embedding_cache_uses_callers_route_and_incompatible_result_falls_back(self):
        self.save('embedding')
        shared=pipeline._embeddings(cached=True)
        with use_routes(load_routes(self.user.pk)):
            self.assertEqual(shared.embed_query('first'),[0.5,0.8])
            self.own.failure='dimension'
            self.assertEqual(shared.embed_documents(['second']),[[0.5,0.8]])
        with use_routes(load_routes(self.other.pk)):
            self.assertEqual(shared.embed_query('third'),[0.5,0.8])
        self.assertEqual([c[2]['input'][0] for c in self.site.calls],['second','third'])
        self.assertEqual([c[2]['input'][0] for c in self.own.calls],['first','second'])
        self.assertEqual(self.own.calls[0][1],'Bearer my-key')
        self.assertEqual(self.site.calls[0][1],'Bearer admin-key')
        config=SiteConfig.get()
        config.embedding_model='replacement-model'
        config.save(update_fields=['embedding_model'])
        self.assertNotIn('embedding',load_routes(self.user.pk))

    def test_queue_uses_uploader_and_retries_failed_ocr_on_site(self):
        self.save('ocr')
        kb=KnowledgeBase.objects.create(name='Shared',slug='shared',created_by=self.other,is_folder=True)
        from kb.views import _create_manual_document
        for expected in ('personal','system'):
            self.own.failure='' if expected=='personal' else 'unavailable'
            doc=_create_manual_document(kb,SimpleUploadedFile(expected+'.pdf',build_pdf([{}])),self.user)
            with patch('kb.pipeline.run_indexing',return_value=1),patch('kb.tracker.run_extraction_async'):
                pipeline.process_document(doc.pk)
            doc.refresh_from_db()
            self.assertEqual(doc.status,Document.Status.COMPLETED,doc.error_msg)
            self.assertIn(expected+' page',doc.md_content)
        self.assertEqual(len(self.site.calls),1)
        self.assertEqual(self.site.calls[0][1],'Bearer admin-key')

    def test_test_button_checks_only_personal_endpoint_and_remote_controls_apply(self):
        for kind in ('ocr','llm','embedding'):
            self.assertTrue(self.save(kind,'test').json()['ok'],kind)
        self.own.failure='unavailable'
        self.assertFalse(self.save('llm','test').json()['ok'])
        self.assertEqual(self.site.calls,[])
        self.assertFalse(PersonalService.objects.exists())
        self.save('llm',base_url='https://example.com/v1')
        self.assertEqual(load_routes(self.user.pk),{})
        self.save('llm',base_url=self.own.base+'/unapproved')
        self.assertEqual(load_routes(self.user.pk),{})
