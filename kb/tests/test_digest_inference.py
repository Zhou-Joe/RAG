"""Exercise the real chat client and the isolated Digest client against the same HTTP server."""
from django.conf import settings
from django.test import TestCase, override_settings

from kb.agent import _get_llm
from kb.config import llm_settings
from kb.models import SiteConfig
from kb.personal_services import Route, use_routes
from kb.report_digest import infer_digest
from kb.tests.test_personal_services import inference_server


@override_settings(LLM_MAX_OUTPUT_TOKENS=9753, LLM_EXTRA_BODY={'enable_thinking': False})
class DigestInferenceTests(TestCase):
    def setUp(self):
        self.site = self.enterContext(inference_server('site reply'))
        self.config = SiteConfig.objects.create(llm_model='gpt-5-test', llm_base_url=self.site.base + '/custom/v1/',
                                                llm_api_key='site-token', llm_temperature=0.23)
        self.messages = [{'role':'system', 'content':'Return JSON.'}, {'role':'user', 'content':'Totals'}]

    def test_structured_digest_matches_actual_chat_wire_parameters(self):
        for model in ('gpt-5-test', 'local-answer'):
            with self.subTest(model=model):
                self.config.llm_model = model
                self.config.save()
                chat = _get_llm(llm_settings())
                try:
                    list(chat.stream(self.messages))
                finally:
                    chat.http_client.close()
                self.assertEqual(infer_digest(self.messages, structured_rows=True), ('site reply', model))
                chat_request, digest_request = self.site.calls[-2:]
                self.assertEqual(chat_request[:2], digest_request[:2])
                self.assertEqual(chat_request[0], '/custom/v1/chat/completions')
                self.assertEqual({k: v for k,v in digest_request[2].items() if k not in ('messages', 'max_completion_tokens')},
                                 {k: v for k,v in chat_request[2].items() if k not in ('messages', 'max_completion_tokens')})
                self.assertEqual(chat_request[2]['max_completion_tokens'], 9753)
                self.assertEqual(digest_request[2]['max_completion_tokens'], settings.DIGEST_MAX_OUTPUT_TOKENS)
                self.assertNotIn('max_tokens', digest_request[2])

    def test_summary_and_structured_calls_share_the_independent_digest_limit(self):
        for limit in (16384, 10001):
            with self.subTest(limit=limit), override_settings(DIGEST_MAX_OUTPUT_TOKENS=limit):
                for structured in (False, True):
                    infer_digest(self.messages, structured_rows=structured)
                    body = self.site.calls[-1][2]
                    self.assertEqual(body['max_completion_tokens'], limit)
                    self.assertNotIn('max_tokens', body)

    def test_personal_route_uses_own_credentials_then_falls_back_to_site(self):
        with inference_server('personal reply') as personal:
            route = Route('llm', personal.base + '/v1', 'private-model', 'personal-token', True)
            with use_routes({'llm': route}):
                self.assertEqual(infer_digest(self.messages, structured_rows=True), ('personal reply', 'private-model'))
                self.assertEqual(len(self.site.calls), 0)
                path, credential, payload = personal.calls[0]
                self.assertEqual((path, credential), ('/v1/chat/completions', 'Bearer personal-token'))
                self.assertEqual(payload['max_completion_tokens'], settings.DIGEST_MAX_OUTPUT_TOKENS)
                self.assertNotIn('enable_thinking', payload)
                self.assertNotIn('site-token', str(payload))
                personal.failure = 'unavailable'
                self.assertEqual(infer_digest(self.messages, structured_rows=True), ('site reply', self.config.llm_model))
                self.assertEqual(self.site.calls[0][1], 'Bearer site-token')
                self.assertEqual(len(personal.calls), 2)

    def test_stream_interruption_and_server_outage_are_distinguishable(self):
        for failure, expected in (('partial', '响应流中断'), ('unavailable', 'HTTP 503')):
            with self.subTest(failure=failure):
                self.site.failure = failure
                with self.assertRaisesRegex(ValueError, expected) as raised:
                    infer_digest(self.messages, structured_rows=True)
                self.assertNotIn('site-token', str(raised.exception))
                self.assertNotIn('offline', str(raised.exception))
