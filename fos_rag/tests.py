import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from django.test import SimpleTestCase

from .isolated_model import AnalysisError, call_model


class IsolatedModelEncodingTests(SimpleTestCase):
    def test_real_worker_round_trips_unicode_under_legacy_parent_encoding(self):
        received = []
        question = '采集日期、运营时长？🕒'
        answer = '今日共 3 场，持续 8 小时。✅'

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                raw = json.dumps({'choices':[{'message':{'content':answer}}]}, ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            config = {'base_url':f'http://127.0.0.1:{server.server_port}/v1', 'api_key':'fixture',
                      'model':'fixture', 'temperature':0, 'max_tokens':100}
            try:
                with patch.dict('os.environ', {'PYTHONUTF8':'0', 'PYTHONIOENCODING':'gbk'}):
                    result = call_model(config, [{'role':'user', 'content':question}])
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(result, answer)
        user_messages = [m['content'] for m in received[0]['messages'] if m['role'] == 'user']
        self.assertEqual(user_messages, [question])

    def test_unicode_worker_errors_are_reported_as_analysis_errors(self):
        config = {'base_url':'http://127.0.0.1:1/v1', 'api_key':'fixture',
                  'model':'fixture', 'temperature':0, 'max_tokens':100}
        with self.assertRaises(AnalysisError) as caught:
            call_model(config, [{'role':'user','content':'中文问题'}])
        self.assertEqual(caught.exception.status, 503)
        self.assertIn('未能从当前回答模型', str(caught.exception))


class SiteNavigationTests(SimpleTestCase):
    def test_operations_workbench_is_mounted_again(self):
        from django.urls import resolve

        self.assertEqual(resolve('/tools/operations/').url_name, 'index')
        self.assertEqual(resolve('/tools/operations/api/query/').url_name, 'query')

    def test_archived_tools_have_no_public_routes(self):
        from django.urls import Resolver404, resolve

        for url in (
            '/tools/equipment-models/', '/tools/equipment-models/api/catalog/',
            '/tools/equipment-models/sdmt/', '/tools/vehicle-tracker', '/tools/vehicle-tracker/',
            '/tools/vehicle-tracker/api/ai/analyze',
        ):
            with self.subTest(url=url), self.assertRaises(Resolver404):
                resolve(url)

    def test_sidebar_keeps_active_tools_only(self):
        from django.template.loader import render_to_string

        page = render_to_string('kb/_base.html', {'user_is_staff': True, 'user': {'is_authenticated': True}})
        self.assertIn('class="fos-sidebar"', page)
        self.assertIn('id="navToggle"', page)
        self.assertIn('data-rag-chat-open', page)
        for entry in ('/kb/manage/', '/kb/search/', '/kb/graph/', '/kb/settings/', '/tools/operations/'):
            self.assertIn(f'href="{entry}"', page)
        for entry in ('id="siteMenu"', '/tools/equipment-models/', '/tools/vehicle-tracker'):
            self.assertNotIn(entry, page)
        embedded = render_to_string('kb/_base.html', {'chat_embedded': True})
        self.assertNotIn('class="fos-sidebar"', embedded)
