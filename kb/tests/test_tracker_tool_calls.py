"""The record research offers the model real tools and finishes when it calls save_record; the rounds form one conversation.
A model that writes a call its own way (arguments nested under args or arguments, "name" for "tool") is read the same."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from django.test import TestCase
from openai import BadRequestError
from langchain_core.messages import AIMessageChunk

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
        self.assertEqual(flat_call({"source": "R", "tool": "query_tracker", "args": {}}), {"tool": "query_tracker", "source": "R"})
        self.assertEqual(flat_call({"tool":"query_image","source":"R","query":"seal","pages":[1]}),
                         {"tool":"query_image","source":"R","query":"seal","pages":[1]})
        self.assertEqual(flat_call({"source": "R", "query": "P27"}), {"source": "R", "query": "P27", "tool": None})
        self.assertEqual(flat_call(["search"]), ["search"])

    def test_the_model_is_offered_every_tool_and_its_calls_come_back_flat(self):
        names = [tool["function"]["name"] for tool in TOOLS]
        self.assertEqual(names, ["save_record", "search", "query_tracker", "query_image"])
        # Streamed as the chat's replies are: a call's name and arguments arrive in pieces.
        def piece(index, name, args, ident=None):
            return {"index": index, "name": name, "args": args, "id": ident}
        parts = [AIMessageChunk(content="", tool_call_chunks=[piece(0, "sea", '{"source":', "call_1")]),
                 AIMessageChunk(content="", tool_call_chunks=[piece(0, "rch", '"R","query":"P27"}'),
                                                          piece(1, "query_tracker", '{"source":"D1"}', "call_2")]),
                 AIMessageChunk(content="", response_metadata={"finish_reason": "tool_calls"})]
        bound = {}

        def bind(**options):
            bound.update(options)
            return SimpleNamespace(stream=lambda messages: iter(parts))

        with patch("kb.agent._get_llm", return_value=SimpleNamespace(bind=bind)):
            self.assertEqual(invoke(SYSTEM, {"a": 1}, tools=TOOLS, max_tokens=NO_LIMIT, streamed=True),
                             [{"source": "R", "query": "P27", "tool": "search"}, {"source": "D1", "tool": "query_tracker"}])
        self.assertEqual(bound["tools"], list(TOOLS))
        self.assertEqual(bound["tool_choice"], "required")
        self.assertNotIn("max_tokens", bound)   # no output limit of our own

    def test_saving_the_record_ends_the_research_and_other_calls_run(self):
        seen = []

        def model(system, data, **kwargs):
            seen.append(kwargs)
            if len(seen) == 1:
                return [{"tool": "search", "source": "R", "query": "P27"}]
            return [{"tool": "query_tracker", "source": "R"}, {"tool": "save_record", "updates": [{"field": "Level", "value": "High", "evidence": ["E1"]}]}]

        with patch("kb.tracker_record_research.invoke", side_effect=model):
            self.assertEqual(research.bounded_invoke(SYSTEM, {"a": 1}), {"calls":[{"tool":"search","source":"R","query":"P27"}]})
            combined = research.bounded_invoke(SYSTEM, {"a": 1})
            self.assertEqual([c["tool"] for c in combined["calls"]], ["query_tracker", "save_record"])
            self.assertEqual(combined["calls"][1]["updates"][0]["value"], "High")
        self.assertEqual(seen[0]["tools"], TOOLS)
        self.assertNotIn("max_tokens", seen[0])   # the tracker's output limit, as invoke sets it by default
        self.assertTrue(seen[0]["streamed"])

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

    def test_a_conversation_is_sent_as_tool_calls_and_what_each_returned(self):
        """The research grows as a chat does: the model's calls and the returns stay in the request the service receives."""
        from kb.models import SiteConfig
        from kb.tests.test_personal_services import inference_server
        conversation = [{"role": "user", "content": '{"record": "Pump A"}'},
                        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_1", "name": "search", "args": {"source": "R", "query": "P27"}}]},
                        {"role": "tool", "tool_call_id": "call_1", "content": '{"passages": [{"id": "E1", "text": "P27"}]}'}]
        with inference_server("no JSON in this reply") as server:
            SiteConfig.objects.create(llm_base_url=server.base + "/v1", llm_model="wire-test")
            self.assertEqual(invoke(SYSTEM, conversation, tools=TOOLS, max_tokens=NO_LIMIT, streamed=True), [])
        self.assertTrue(server.calls[-1][2]["stream"])   # streamed, as the chat asks for its replies
        sent = server.calls[-1][2]["messages"]
        self.assertEqual([message["role"] for message in sent], ["system", "user", "assistant", "tool"])
        self.assertEqual(sent[1]["content"], conversation[0]["content"])
        self.assertIn(sent[2]["content"], ("", None))
        call = sent[2]["tool_calls"][0]
        self.assertEqual((call["id"], call["type"], call["function"]["name"]), ("call_1", "function", "search"))
        self.assertEqual(json.loads(call["function"]["arguments"]), {"source": "R", "query": "P27"})
        self.assertEqual(sent[3], {"role": "tool", "tool_call_id": "call_1", "content": conversation[2]["content"]})

    def test_a_streamed_reply_cut_by_the_output_limit_is_refused_and_not_used(self):
        # Reasoning counts against the output limit: half a tool call is no decision.
        parts = [AIMessageChunk(content="", tool_call_chunks=[{"index": 0, "name": "search", "args": '{"source":', "id": "call_1"}]),
                 AIMessageChunk(content="", tool_call_chunks=[{"index": 0, "name": "", "args": '"R"'}],
                                response_metadata={"finish_reason": "length",
                                                   "token_usage": {"prompt_tokens": 20, "completion_tokens": 4096}})]
        model = SimpleNamespace(bind=lambda **options: SimpleNamespace(stream=lambda messages: iter(parts)), max_tokens=1)
        seen = {}
        with patch("kb.agent._get_llm", return_value=model):
            with self.assertRaises(ValueError) as stopped:
                invoke(SYSTEM, {"a": 1}, tools=TOOLS, max_tokens=4096, streamed=True, usage=seen)
        self.assertIn("4096", str(stopped.exception))
        self.assertEqual(seen, {"prompt_tokens": 20, "completion_tokens": 4096})

    def test_record_rounds_send_affinity_header_and_keep_the_actual_http_prefix(self):
        """Capture the serialized client request without opening a network connection."""
        from kb.clocked_chat import ClockedChatOpenAI
        wire = []
        def capture(request):
            wire.append((request.headers.get("x-session-id"),json.loads(request.content)["messages"]))
            chunk={"id":"fixture","object":"chat.completion.chunk","model":"model",
                   "choices":[{"index":0,"delta":{"content":"{}"},"finish_reason":"stop"}]}
            return httpx.Response(200,headers={"Content-Type":"text/event-stream"},
                                  text="data: "+json.dumps(chunk)+"\n\ndata: [DONE]\n\n")
        with httpx.Client(transport=httpx.MockTransport(capture)) as client:
            def make(cfg):
                return ClockedChatOpenAI(model="model",api_key="fixture",base_url="https://unused.invalid/v1",
                                         http_client=client,max_retries=0,clock_in_record_state=cfg.get("clock_in_record_state",False))
            task = {"role":"user","content":json.dumps({"documents":[{"title":"report.txt","ocr_text":"Full text"}],"state":{"server_clock":"08:00"}})}
            next_state = {"role":"user","content":json.dumps({"state":{"server_clock":"08:05"}})}
            calls = {"role":"assistant","content":"","tool_calls":[{"id":"call_1","name":"query_tracker","args":{"source":"R"}}]}
            tool = {"role":"tool","tool_call_id":"call_1","content":'{"result":{"rows":[]}}'}
            with patch("kb.agent._get_llm",side_effect=make):
                invoke(SYSTEM,[task],tools=TOOLS,streamed=True,session_id="record-a")
                invoke(SYSTEM,[task,calls,tool,next_state],tools=TOOLS,streamed=True,session_id="record-a")
                invoke(SYSTEM,[task],tools=TOOLS,streamed=True,session_id="record-b")
        self.assertEqual([header for header,_ in wire],["record-a","record-a","record-b"])
        self.assertEqual(wire[1][1][:len(wire[0][1])],wire[0][1])
        self.assertNotIn("EnGenie runtime clock",wire[1][1][0]["content"])
        self.assertEqual(json.loads(wire[1][1][-1]["content"])["state"]["server_clock"],"08:05")

    def test_requested_original_page_is_in_the_vision_message_only(self):
        sent = []
        def bind(**kwargs):
            return SimpleNamespace(invoke=lambda messages: (sent.append(messages) or SimpleNamespace(content='{"pages":[]}')))
        with patch("kb.agent._get_llm",return_value=SimpleNamespace(bind=bind)), patch("kb.config.llm_settings",return_value={"vision":True}):
            invoke("Inspect",{"pages":[3]},images=[(3,"fixture-image")])
        parts=sent[0][-1][1]
        self.assertEqual([part["type"] for part in parts],["text","text","image_url"])
        self.assertEqual(parts[-1]["image_url"]["url"],"data:image/jpeg;base64,fixture-image")
