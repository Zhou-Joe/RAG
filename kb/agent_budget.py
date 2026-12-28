"""Reserve a final model call instead of exhausting the graph on retrieval loops."""
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

DEFAULT_MAX_ROUNDS = 12
PRESENTATION_RESERVE_ROUNDS = 3
MAX_IDENTICAL_ROUNDS = 3
PRESENTATION_TOOLS = frozenset({
    'tracker_visualize', 'tracker_analyze', 'tracker_show_value', 'kb_show_value', 'drawing_views',
    'write_analysis', 'check_analysis', 'request_verified_export',
})
GRAPH_RECURSION_LIMIT = DEFAULT_MAX_ROUNDS * 2 + 12
# Said once when the model wrote its tool call as answer text.
ANSWER_RETRY = ('上一条回复把工具调用写成了正文，已作废。需要工具时使用真正的工具调用；'
                '工具不可用或已有资料足够时，直接用自然语言写出完整回答，不要输出任何工具调用标记。')


def _tool_name(tool):
    if isinstance(tool, dict):
        return tool.get('name') or tool.get('function', {}).get('name')
    return getattr(tool, 'name', getattr(tool, '__name__', ''))


class RetrievalBudget(AgentMiddleware):
    """Reserve presentation and selection within the current turn's tool allowance."""
    def __init__(self, max_rounds=DEFAULT_MAX_ROUNDS, selection=None, *, first_tracker="", answer_retry=None):
        self.max_rounds = max_rounds
        self.selection = selection
        self.first_tracker = first_tracker
        self.repairs = 0
        # Shared with the answer stream: it marks a reply that was a serialized tool call and
        # was never shown; the reply is then asked for again, once per turn.
        self.answer_retry = answer_retry

    def prepare(self, request):
        rounds = 0
        last_signature = None
        identical_rounds = 0
        import json
        for message in request.messages:
            if isinstance(message, HumanMessage):
                rounds = 0
                last_signature = None
                identical_rounds = 0
            elif isinstance(message, AIMessage) and message.tool_calls:
                rounds += 1
                signature = tuple(sorted((call['name'],json.dumps(call.get('args',{}),sort_keys=True,ensure_ascii=False))
                    for call in message.tool_calls))
                identical_rounds = identical_rounds + 1 if signature == last_signature else 1
                last_signature = signature
        repeated = identical_rounds >= MAX_IDENTICAL_ROUNDS
        repeated_names = {name for name, _ in last_signature} if repeated else set()
        remaining = self.max_rounds - rounds
        has_presentation = any(_tool_name(tool) in PRESENTATION_TOOLS for tool in request.tools)
        needs_selection = self.selection is not None and (self.selection.pending or
            self.selection.state.get('used') and not self.selection.state.get('finalized'))
        reserve = PRESENTATION_RESERVE_ROUNDS if has_presentation else int(bool(needs_selection))
        retrieval_finished = remaining <= reserve or bool(repeated_names - PRESENTATION_TOOLS)
        presentation_finished = bool(repeated_names & PRESENTATION_TOOLS)
        original = request.system_message.content if request.system_message else ''
        if self.first_tracker and not rounds and not retrieval_finished and not needs_selection:
            # Only the first tool choice is narrowed. An empty table, missing field or mixed
            # question can still lead to a document read within this same user turn.
            tracker_tools = [tool for tool in request.tools if _tool_name(tool) in {
                "tracker_lookup", "tracker_analyze", "tracker_preview", "tracker_visualize"}]
            if tracker_tools:
                target = json.dumps({"kb_slug": self.first_tracker}, ensure_ascii=False)
                return request.override(tools=tracker_tools, tool_choice="required",
                    system_message=SystemMessage(content=str(original) +
                        "\n本轮问题与可见追踪表匹配。先按真实字段查询该表，字段不足才预览。"
                        "没有足够依据时继续核对其他授权来源。目标库（JSON）\n" + target))
        if remaining > 0 and needs_selection and retrieval_finished:
            tools = [tool for tool in request.tools if _tool_name(tool)=='kb_select_evidence']
            if tools:
                return request.override(tools=tools,
                    tool_choice={'type':'function','function':{'name':'kb_select_evidence'}},
                    system_message=SystemMessage(content=str(original)+'\n先确认最终采用的已读证据编号，再回答。'
                        '只允许选择已读编号；不足时选空数组后澄清，不把候选短预览当作事实。'))
        tools = [tool for tool in request.tools if remaining > 0
                 if not (presentation_finished if _tool_name(tool) in PRESENTATION_TOOLS else retrieval_finished)]
        if tools:
            instructions = []
            if retrieval_finished:
                instructions.append(f'还余{remaining}轮。用可用的呈现工具完成本次所需卡片、图表或文件，再回答。')
            if presentation_finished:
                instructions.append('呈现请求连续重复且无进展；只继续必要的检索和证据确认，基于实际已生成的图表与原文回答。')
            if self.selection is not None and self.selection.pending:
                instructions.append('可在本轮授权及用户限定的范围内继续取数。回答前用 kb_select_evidence '
                                    '一次选择实际采用的已读编号。')
            if not instructions:
                return request
            return request.override(tools=tools, tool_choice=None,
                system_message=SystemMessage(content=str(original)+'\n'+'\n'.join(instructions)))
        reason = '本轮工具调用预算已用完。' if remaining <= 0 else '连续重复请求已停止。'
        instruction = ('\n'+reason+'用已有原文、附件或追踪表结果回答。跨库比较须有各方依据。'
                       '对象不明确时请用户确认，资料不足时列出缺失项。')
        return request.override(tools=[], tool_choice=None,
                                system_message=SystemMessage(content=str(original) + instruction))

    def recovery_request(self, request, response):
        if self.selection is None or self.repairs>=1 or not self.selection.state.get('used') or self.selection.state.get('finalized'):
            return None
        final=next((message for message in reversed(response.result) if isinstance(message,AIMessage)),None)
        if final is None or final.tool_calls or (final.response_metadata or {}).get('finish_reason') in ('length','content_filter'):
            return None
        self.repairs+=1
        def name(tool):
            return (tool.get('name') or tool.get('function',{}).get('name')) if isinstance(tool,dict) else getattr(tool,'name',getattr(tool,'__name__',''))
        allowed={'kb_select_evidence'}
        if not self.selection.loaded:allowed.add('kb_read_chunks')
        tools=[tool for tool in request.tools if name(tool) in allowed]
        if not tools:return None
        instruction=('当前回答尚未通过证据选择，草稿不会发布。仅恢复一次收尾步骤，不重新搜索。'
            '需要事实时先读取对应候选；已有已读图像/原文则选择实际采用的编号。'
            '没有适用依据时选空数组并如实澄清，不能复述未读候选中的事实。'
            '已读编号：'+str(sorted(self.selection.loaded))+'；候选编号：'+str(sorted(self.selection.presented)))
        original=request.system_message.content if request.system_message else ''
        return request.override(tools=tools,tool_choice='required',
            system_message=SystemMessage(content=str(original)+'\n'+instruction))

    def answer_retry_request(self, request, response):
        """Ask once more when the reply was a serialized tool call that nobody has seen.

        The answer stream marks such a reply only while none of its text was shown. A reply
        that also calls a tool goes on to the tool; a second one in this turn is left alone.
        """
        retry=self.answer_retry
        if retry is None or not retry.get('discard'):
            return None
        retry['discard']=False
        if getattr(response,'tool_calls',None) or retry.get('repairs',0)>=1:
            return None
        retry['repairs']=retry.get('repairs',0)+1
        original=request.system_message.content if request.system_message else ''
        return request.override(system_message=SystemMessage(content=str(original)+'\n'+ANSWER_RETRY))

    def wrap_model_call(self, request, handler):
        prepared=self.prepare(request)
        response=handler(prepared)
        retry=self.answer_retry_request(prepared,response)
        if retry is not None:
            response=handler(retry)
        recovery=self.recovery_request(prepared,response)
        return handler(recovery) if recovery is not None else response

    async def awrap_model_call(self, request, handler):
        prepared=self.prepare(request)
        response=await handler(prepared)
        retry=self.answer_retry_request(prepared,response)
        if retry is not None:
            response=await handler(retry)
        recovery=self.recovery_request(prepared,response)
        return await handler(recovery) if recovery is not None else response
