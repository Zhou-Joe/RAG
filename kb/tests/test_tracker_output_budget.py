"""Tracker extraction asks every model call for the whole output budget: a thinking model spends it on reasoning first."""
from unittest.mock import patch

from django.test import TestCase, override_settings


@override_settings(TRACKER_MAX_OUTPUT_TOKENS=24576)
class TrackerOutputBudgetTests(TestCase):
    def test_extraction_and_reference_calls_send_the_whole_output_budget(self):
        from kb.models import SiteConfig
        from kb.tests.test_personal_services import inference_server
        from kb.tracker import _llm_invoke
        from kb.tracker_sheets import invoke
        with inference_server('{"done":true}') as endpoint:
            SiteConfig.objects.create(llm_base_url=endpoint.base + "/v1", llm_model="budget-test")
            self.assertEqual(_llm_invoke("Reply"), '{"done":true}')
            self.assertEqual(invoke("Reply with JSON", {"sources": []}), {"done": True})
        # The client names the budget max_completion_tokens on the wire, as it does for chat answers.
        budgets = [payload.get("max_completion_tokens", payload.get("max_tokens")) for _, _, payload in endpoint.calls]
        self.assertEqual(budgets, [24576, 24576])

    def test_reference_calls_wait_as_long_as_the_extraction_unless_the_caller_says_otherwise(self):
        from kb.tracker import _LLM_TIMEOUT, _llm_invoke
        from kb.tracker_sheets import invoke

        class Model:
            options = None

            def bind(self, **options):
                self.options = options
                return self

            def invoke(self, messages):
                return type("Reply", (), {"content": '{"done":true}'})()

        with patch("langchain_openai.ChatOpenAI") as factory:
            factory.return_value.invoke.return_value.content = '{"done":true}'
            self.assertEqual(_llm_invoke("Reply"), '{"done":true}')
        extraction = factory.call_args.kwargs
        self.assertEqual((extraction["max_tokens"], extraction["timeout"]), (24576, _LLM_TIMEOUT))

        model = Model()
        with patch("kb.agent._get_llm", return_value=model):
            self.assertEqual(invoke("Reply with JSON", {}), {"done": True})
            self.assertEqual(model.options, {"max_tokens": 24576, "timeout": _LLM_TIMEOUT})
            invoke("Reply with JSON", {}, max_tokens=4096, timeout=30)
            self.assertEqual(model.options, {"max_tokens": 4096, "timeout": 30})
