"""The record research offers the model real tools and finishes when it calls save_record.
A model that writes a call its own way (arguments nested under args or arguments, "name" for "tool") is read the same."""
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from django.test import TestCase
from openai import BadRequestError

from kb import tracker_record_research as research
from kb.tracker_record_research import TOOLS, SYSTEM, flat_call
from kb.tracker_sheets import NO_LIMIT, invoke


def refused():
    return BadRequestError("tools are not supported", response=httpx.Response(400, request=httpx.Request("POST", "http://model/v1")), body=None)


class ToolCallShapeTests(TestCase):
    def setUp(self):
        research.refused_tools.clear()

    def test_calls_written_other_ways_read_the_same(self):
        self.assertEqual(flat_call({"tool": "search", "args": {"source": "R", "query": "P27"}}), {"tool": "search", "source": "R", "query": "P27"})
        self.assertEqual(flat_call({"name": "search", "arguments": {"source": "R", "query": "P27"}}), {"tool": "search", "source": "R", "query": "P27"})
        self.assertEqual(flat_call({"source": "R", "tool": "list_files", "args": {}}), {"tool": "list_files", "source": "R"})
        self.assertEqual(flat_call({"tool": "read", "source": "R", "ids": ["C1"]}), {"tool": "read", "source": "R", "ids": ["C1"]})
        self.assertEqual(flat_call({"source": "R", "query": "P27"}), {"source": "R", "query": "P27", "tool": None})
        self.assertEqual(flat_call(["search"]), ["search"])

    def test_the_model_is_offered_every_tool_and_its_calls_come_back_flat(self):
        names = [tool["function"]["name"] for tool in TOOLS]
        self.assertEqual(names[:1], ["save_record"])
        self.assertIn("recall", names)
        reply = SimpleNamespace(content="", tool_calls=[
            {"name": "search", "args": {"source": "R", "query": "P27"}, "id": "call_1", "type": "tool_call"},
            {"name": "list_files", "args": {"source": "D1"}, "id": "call_2", "type": "tool_call"}],
            response_metadata={"finish_reason": "tool_calls"}, additional_kwargs={})
        bound = {}

        def bind(**options):
            bound.update(options)
            return SimpleNamespace(invoke=lambda messages: reply)

        with patch("kb.agent._get_llm", return_value=SimpleNamespace(bind=bind)):
            self.assertEqual(invoke(SYSTEM, {"a": 1}, tools=TOOLS, max_tokens=NO_LIMIT), [{"source": "R", "query": "P27", "tool": "search"},
                                                                                           {"source": "D1", "tool": "list_files"}])
        self.assertEqual(bound["tools"], list(TOOLS))
        self.assertEqual(bound["tool_choice"], "required")
        self.assertNotIn("max_tokens", bound)   # no output limit of our own

    def test_saving_the_record_ends_the_research_and_other_calls_run(self):
        seen = []

        def model(system, data, **kwargs):
            seen.append(kwargs)
            if len(seen) == 1:
                return [{"tool": "search", "source": "R", "query": "P27"}]
            return [{"tool": "list_files", "source": "R"}, {"tool": "save_record", "updates": [{"field": "Level", "value": "High", "evidence": ["E1"]}]}]

        with patch("kb.tracker_record_research.invoke", side_effect=model):
            self.assertEqual(research.bounded_invoke(SYSTEM, {"a": 1}), {"calls": [{"tool": "search", "source": "R", "query": "P27"}]})
            self.assertEqual(research.bounded_invoke(SYSTEM, {"a": 1}), {"done": True, "updates": [{"field": "Level", "value": "High", "evidence": ["E1"]}]})
        self.assertEqual(seen[0]["tools"], TOOLS)
        self.assertEqual(seen[0]["max_tokens"], NO_LIMIT)

    def test_a_model_that_calls_nothing_is_asked_again(self):
        with patch("kb.tracker_record_research.invoke", return_value=[]):
            self.assertEqual(research.bounded_invoke(SYSTEM, {"a": 1}), {"calls": []})

    def test_a_service_that_refuses_tools_gets_json_calls_from_then_on(self):
        calls = []

        def model(system, data, **kwargs):
            calls.append(kwargs.get("tools"))
            if kwargs.get("tools"):
                raise refused()
            return {"calls": [{"tool": "search", "source": "R", "query": "P27"}]}

        with patch("kb.tracker_record_research.invoke", side_effect=model):
            self.assertEqual(research.bounded_invoke(SYSTEM, {"a": 1}), {"calls": [{"tool": "search", "source": "R", "query": "P27"}]})
            research.bounded_invoke(SYSTEM, {"a": 1})
        self.assertEqual([bool(tools) for tools in calls], [True, False, False])
