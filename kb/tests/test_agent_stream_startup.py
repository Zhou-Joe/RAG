"""Exercise the real streaming entry point without external model/network I/O."""
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage, messages_to_dict
from langgraph.constants import TAG_NOSTREAM

from kb.agent import run_agent_stream
from kb.agent_budget import RetrievalBudget
from kb.answer_text import TOOL_CALL_TEXT


def immediate_sync_to_async(function, **options):
    async def call(*args, **kwargs):
        return function(*args, **kwargs)
    return call


def reply(content, tokens=(0, 0), **extra):
    return AIMessage(content=content, response_metadata={'finish_reason': 'tool_calls' if extra.get('tool_calls') else 'stop'},
                     usage_metadata={'input_tokens': tokens[0], 'output_tokens': tokens[1],
                                     'total_tokens': sum(tokens)}, **extra)


class FakeStreamingAgent:
    def __init__(self):
        self.inputs = []

    async def astream_events(self, inputs, **options):
        self.inputs.append(inputs)
        answer = AIMessage(content='Ready.', response_metadata={'finish_reason': 'stop'})
        yield {'event': 'on_chat_model_start', 'data': {}}
        yield {'event': 'on_chat_model_stream', 'data': {'chunk': AIMessageChunk(content='Ready.')}}
        yield {'event': 'on_chat_model_end', 'data': {'output': answer}}
        yield {'event': 'on_chain_end', 'parent_ids': [],
               'data': {'output': {'messages': inputs['messages'] + [answer]}}}


class ScriptedAgent:
    """Every model call is wrapped the way the real middleware does it; the replies come from a script."""
    def __init__(self, build, script):
        self.build, self.script, self.requests, self.last = build, list(script), [], None

    async def call(self, request):
        self.requests.append(request)
        answer, self.last = self.script[len(self.requests) - 1], None
        run = str(len(self.requests) - 1)
        yield {'event': 'on_chat_model_start', 'run_id': run, 'data': {}}
        for piece in (answer.content[:6], answer.content[6:]):
            if piece:
                yield {'event': 'on_chat_model_stream', 'run_id': run,
                       'data': {'chunk': AIMessageChunk(content=piece)}}
        yield {'event': 'on_chat_model_end', 'run_id': run, 'data': {'output': answer}}
        self.last = answer

    async def astream_events(self, inputs, **options):
        budget = RetrievalBudget(answer_retry=self.build().call_args.kwargs['answer_retry'])
        messages = list(inputs['messages'])
        while True:
            request = ModelRequest(model=None, messages=messages, tools=[], system_message=SystemMessage(content='原规则'))
            prepared = budget.prepare(request)
            # The stream sees each call before the middleware decides on the next one.
            for follow in (budget.answer_retry_request, budget.recovery_request):
                async for event in self.call(prepared):
                    yield event
                prepared = follow(prepared, self.last)
                if prepared is None:
                    break
            else:
                async for event in self.call(prepared):
                    yield event
            answer = self.last
            messages.append(answer)
            if not answer.tool_calls:
                break
            for call in answer.tool_calls:
                yield {'event': 'on_tool_start', 'name': call['name'], 'run_id': call['id'], 'data': {'input': call['args']}}
                yield {'event': 'on_tool_end', 'name': call['name'], 'run_id': call['id'], 'data': {'output': '已读取'}}
                messages.append(ToolMessage(content='已读取', tool_call_id=call['id']))
        yield {'event': 'on_chain_end', 'parent_ids': [], 'data': {'output': {'messages': messages}}}


class AgentStreamStartupTests(SimpleTestCase):
    def stream(self, config, *, scope=None, agent=None):
        agent = agent or FakeStreamingAgent()
        planner = AsyncMock(return_value=('', {'input_tokens': 0, 'output_tokens': 0}))
        verifier = AsyncMock(return_value=({'verdict': 'pass'}, {'input_tokens': 0, 'output_tokens': 0}))

        async def collect():
            return [event async for event in run_agent_stream('Hello', 'startup-regression', '', config)]

        with patch('kb.agent.sync_to_async', immediate_sync_to_async, create=True), \
             patch('kb.history.field_visibility_scope', return_value=scope or {}), \
             patch('kb.agent._build_agent', return_value=agent) as build, \
             patch('kb.qa_steps.plan_query', planner), patch('kb.qa_steps.verify_answer', verifier), \
             patch('kb.publication.validate_sources', return_value=True):
            self.build = build
            # All dependencies complete immediately. Driving the coroutine also
            # works on hosts where an asyncio loop's localhost socket is blocked.
            coroutine = collect()
            try:
                pending = coroutine.send(None)
            except StopIteration as complete:
                events = complete.value
            else:
                coroutine.close()
                self.fail(f'Unexpected external asynchronous work: {pending!r}')
        return events, agent, planner

    def test_detached_image_reviews_never_enter_the_answer_or_tool_preview(self):
        verdict = '{"match":true,"confidence":88,"caption":"PRIVATE CAPTION","reason":"PRIVATE REVIEW"}'
        public = '{"match":false,"confidence":7,"caption":"requested JSON","reason":"user format"}'
        class Trace:
            async def astream_events(self, inputs, **options):
                yield {'event': 'on_tool_start', 'name': 'kb_image_search', 'run_id': 'search'}
                yield {'event': 'on_chat_model_start', 'run_id': 'answer'}
                yield {'event': 'on_chat_model_stream', 'run_id': 'answer',
                       'data': {'chunk': AIMessageChunk(content=public[:5])}}
                # Some event adapters preserve the tag or graph node only on start.
                for run, origin in [('first', {'tags': [TAG_NOSTREAM]}), ('retry', {'metadata': {'langgraph_node': 'tools'}})]:
                    yield {'event': 'on_chat_model_start', 'run_id': run, **origin}
                    for fragment in (verdict[:14], verdict[14:] + '\n\n'):
                        yield {'event': 'on_chat_model_stream', 'run_id': run,
                               'data': {'chunk': AIMessageChunk(content=fragment)}}
                    yield {'event': 'on_chat_model_end', 'run_id': run, 'data': {'output': AIMessage(
                        content=verdict, response_metadata={'finish_reason': 'length'},
                        usage_metadata={'input_tokens': 20, 'output_tokens': 5, 'total_tokens': 25})}}
                yield {'event': 'on_tool_end', 'name': 'kb_image_search', 'run_id': 'search', 'data': {'output': verdict}}
                yield {'event': 'on_chat_model_stream', 'run_id': 'answer',
                       'data': {'chunk': AIMessageChunk(content=public[5:])}}
                yield {'event': 'on_chat_model_end', 'run_id': 'answer', 'data': {'output': AIMessage(content=public)}}
        for enhanced in (False, True):
            with self.subTest(enhanced=enhanced):
                config = {'llm': {'qa_enhance': enhanced}, 'top_k': 5}
                events, _, _ = self.stream(config, agent=Trace())
                self.assertNotIn('PRIVATE', repr(events))
                self.assertFalse(any(kind == 'error' for kind, _ in events), events)
                self.assertEqual(''.join(data['text'] for kind, data in events if kind == 'token'), public)
                self.assertEqual(next(data['output_preview'] for kind, data in events if kind == 'tool_end'), '')
                self.assertEqual(next(data['total_tokens'] for kind, data in events if kind == 'usage'), 50)
                self.assertEqual(config['next_context']['messages'][-1]['data']['content'], public)

    def test_first_reply_streams_and_saves_context_after_loading_field_visibility(self):
        config = {'llm': {'qa_enhance': False}, 'top_k': 5}
        scope = {'operations': ['Name', 'Count']}
        events, agent, _ = self.stream(config, scope=scope)
        self.assertFalse([data for kind, data in events if kind == 'error'], events)
        self.assertEqual(''.join(data['text'] for kind, data in events if kind == 'token'), 'Ready.')
        self.assertEqual(len(agent.inputs), 1)
        self.assertEqual(config['next_context']['field_visibility'], scope)
        self.assertEqual(config['next_context']['messages'][-1]['data']['content'], 'Ready.')

    def test_enhanced_reply_completes_without_a_local_import_shadowing_the_async_helper(self):
        config = {'llm': {'qa_enhance': True}, 'top_k': 5}
        events, _, planner = self.stream(config)
        self.assertFalse([data for kind, data in events if kind == 'error'], events)
        self.assertTrue(any(kind == 'verify' and data['ok'] for kind, data in events), events)
        self.assertTrue(any(kind == 'token' and data['text'] == 'Ready.' for kind, data in events))
        planner.assert_awaited_once()
        self.assertIn('next_context', config)

    def test_stale_hidden_field_history_is_omitted_from_both_model_and_planner(self):
        previous = [HumanMessage(content='OLD_HIDDEN_INPUT'), AIMessage(content='OLD_HIDDEN_VALUE')]
        config = {'llm': {'qa_enhance': True}, 'top_k': 5,
                  'conversation_context': {'version': 1, 'messages': messages_to_dict(previous),
                                           'field_visibility': {}, 'evidence': [], 'citations': []},
                  'published_history': [{'role': 'assistant', 'content': 'OLD_HIDDEN_VALUE'}]}
        events, agent, planner = self.stream(config, scope={'operations': ['Name']})
        self.assertFalse([data for kind, data in events if kind == 'error'], events)
        self.assertNotIn('OLD_HIDDEN', repr(agent.inputs))
        self.assertEqual(planner.call_args.kwargs['history'], [])

    def scripted(self, script, enhanced=False):
        agent = ScriptedAgent(lambda: self.build, script)
        events, _, _ = self.stream({'llm': {'qa_enhance': enhanced}, 'top_k': 5}, agent=agent)
        return agent, events, self.build.call_args.kwargs['answer_retry']

    def tokens(self, events):
        return ''.join(data['text'] for kind, data in events if kind == 'token')

    def test_a_reply_that_was_a_serialized_tool_call_is_asked_for_again_and_the_answer_is_published(self):
        markup = '<tool_call>\n{"name": "kb_fetch_doc", "args": {"contains": "周期"}}\n</tool_call>'
        for enhanced in (False, True):
            with self.subTest(enhanced=enhanced):
                agent, events, retry = self.scripted([reply(markup, (30, 5)), reply('每季度检查一次。', (10, 2))], enhanced)
                self.assertFalse([data for kind, data in events if kind == 'error'], events)
                self.assertNotIn('tool_call', repr(events))
                self.assertEqual(self.tokens(events), '每季度检查一次。')
                self.assertEqual(len(agent.requests), 2)
                self.assertIn('不要输出任何工具调用标记', agent.requests[1].system_message.content)
                self.assertEqual(retry, {'discard': False, 'repairs': 1})
                usage = next(data for kind, data in events if kind == 'usage')
                self.assertEqual((usage['input_tokens'], usage['output_tokens']), (40, 7))

    def test_a_second_serialized_tool_call_fails_with_the_notice(self):
        agent, events, retry = self.scripted([reply('<function=kb_fetch_doc>'), reply('<parameter=contains>')])
        self.assertEqual([data['message'] for kind, data in events if kind == 'error'], [TOOL_CALL_TEXT])
        self.assertEqual(self.tokens(events), '')
        self.assertEqual(len(agent.requests), 2)
        self.assertEqual(retry['repairs'], 1)

    def test_text_already_shown_before_the_markup_cannot_be_replaced(self):
        agent, events, retry = self.scripted([reply('第一段。\n\n<tool_call>{"name":"search"}</tool_call>'), reply('不应出现。')])
        self.assertEqual(self.tokens(events), '第一段。\n\n')
        self.assertEqual([data['message'] for kind, data in events if kind == 'error'], [TOOL_CALL_TEXT])
        self.assertEqual(len(agent.requests), 1)
        self.assertEqual(retry, {})

    def test_markup_beside_a_real_tool_call_is_dropped_and_the_tool_goes_on(self):
        call = {'id': 'c1', 'name': 'kb_fetch_doc', 'args': {'contains': '周期'}}
        agent, events, retry = self.scripted([reply('<tool_call>x</tool_call>', tool_calls=[call]), reply('每季度检查一次。')])
        self.assertFalse([data for kind, data in events if kind == 'error'], events)
        self.assertNotIn('tool_call', repr(events))
        self.assertEqual([data['tool'] for kind, data in events if kind == 'tool_end'], ['kb_fetch_doc'])
        self.assertEqual(self.tokens(events), '每季度检查一次。')
        self.assertEqual(len(agent.requests), 2)
        self.assertEqual(retry, {'discard': False})
