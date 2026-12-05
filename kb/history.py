"""Durable conversation messages, including tool calls and their results."""
import json


def field_visibility_scope(user):
    """Server-only visibility stamp; never add the stored schema to model input.

    Preview tool results are not published evidence, so citation validation alone
    cannot detect an older transcript that still contains now-hidden fields.
    An explicit selection change makes that transcript require a fresh query.
    """
    from django.db.models import Q
    from .access import kb_q
    from .models import KnowledgeBase
    if user is not None and not hasattr(user, 'is_authenticated'):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.filter(pk=user, is_active=True).first()
    if user is None:
        return {}
    rows = KnowledgeBase.objects.filter(kb_q(user)).filter(
        Q(category='business') | Q(table_query=True), active_fields__isnull=False,
    ).order_by('slug').values_list('slug', 'active_fields')
    return {slug: fields for slug, fields in rows}


def field_visibility_current(context, user, *, scope=None):
    """Legacy history is reusable only when no field selection can hide data."""
    current = field_visibility_scope(user) if scope is None else scope
    saved = context.get('field_visibility') if isinstance(context, dict) else None
    return not current if saved is None else isinstance(saved, dict) and saved == current


def recent_history(messages, *, enhanced=False, visible, max_chars=None, max_pairs=None, memory_revisions=None):
    """Bootstrap older chats that do not yet have a complete model transcript."""
    pairs = []
    question = None
    question_message = None
    for item in messages:
        if item.role == 'user':
            if getattr(item, 'memory_command', False):
                if hasattr(item, 'attachments'):
                    ids = [str(attachment.pk) for attachment in item.attachments.all()]
                    if ids:
                        # Replay the user's files independently of the superseded alias.
                        prompt = "Please review the attached files."
                        pairs.append((prompt, None, {'role': 'user', 'content': prompt,
                                                     'additional_kwargs': {'chat_attachment_ids': ids}}))
                question = question_message = None
                continue
            question = item.content
            question_message = {'role': 'user', 'content': question}
            if hasattr(item, 'attachments'):
                ids = [str(attachment.pk) for attachment in item.attachments.all()]
                if ids:
                    question_message['additional_kwargs'] = {'chat_attachment_ids': ids}
            continue
        if item.role != 'ai' or question is None:
            continue
        refs = getattr(item, 'personal_memory_refs', {})
        stale_memory = bool(refs) and (not isinstance(refs, dict) or any(
            (memory_revisions or {}).get(pk) != version for pk, version in refs.items()))
        if getattr(item, "completion_status", "complete") != "complete" or stale_memory:
            if question_message.get('additional_kwargs'):
                # Retry a failed turn with its user-provided source, without
                # replaying the failed assistant draft or any tool actions.
                pairs.append((question, None, question_message))
            question = None
            question_message = None
            continue
        if item.citations and not visible(item.citations):
            question = None
            question_message = None
            pairs = []
            continue
        pairs.append((question, item.content, question_message))
        question = None
        question_message = None
    if question_message and question_message.get('additional_kwargs'):
        pairs.append((question, None, question_message))
    chosen = []
    size = 0
    for question, answer, question_message in reversed(pairs[-max_pairs:] if max_pairs else pairs):
        length = len(question) + len(answer or '')
        if max_chars is not None and size + length > max_chars:
            break  # Do not truncate facts halfway through a sentence/table row.
        chosen.insert(0, [question_message] + ([{'role':'assistant','content':answer}] if answer is not None else []))
        size += length
    return [message for pair in chosen for message in pair]


def load_context(conversation, user, *, field_scope=None):
    """Reuse the exact transcript only while its source material remains visible."""
    from .publication import visible_citations
    context = conversation.agent_context
    if not isinstance(context, dict) or context.get('version') != 1:
        return {}
    from .personal_memory import refs_current
    if not refs_current(user.pk, context.get('personal_memory_refs', {})):
        return {}
    if not field_visibility_current(context, user, scope=field_scope):
        return {}
    from langchain_core.messages import messages_from_dict
    try:
        messages_from_dict(context.get('messages', []))
        sources = list(context.get('citations', []))
        checked_documents = {(str(c.get('doc_id')), c.get('document_digest')) for c in sources if c.get('doc_id')}
        def add_document(snapshot):
            identity = (str(snapshot['doc_id']), snapshot['document_digest'])
            if snapshot.get('outline_source'):
                sources.append({'doc_id': identity[0], 'document_digest': identity[1],
                                'page_sources': [snapshot['outline_source']], 'record_excerpt': snapshot.get('record_excerpt')})
                return
            if identity not in checked_documents:
                sources.append({'doc_id': identity[0], 'document_digest': identity[1]})
                checked_documents.add(identity)
        for cid,item in context.get('rag', {}).get('candidates', {}).items():
            snapshot=item['snapshot']
            if snapshot.get('kind')=='image' and cid in context.get('rag',{}).get('loaded',[]) and not snapshot.get('image_digest'):return {}
            if snapshot.get('kind')=='image' and snapshot.get('image_digest'):
                from .publication import image_snapshot_current
                if not image_snapshot_current(snapshot,user):return {}
            add_document(snapshot)
        for snapshot in context.get('evidence', []):
            if snapshot.get('kind') == 'chat_attachment':
                from .chat_attachments import snapshot_current
                if str(snapshot.get('conversation_id')) != str(conversation.pk) or not snapshot_current(snapshot, user.pk):
                    return {}
            elif snapshot.get('kind') == 'graph':
                sources.append({'kind': 'graph', 'relation_id': snapshot['relation_id'],
                                'fact_digest': snapshot['fact_digest'], 'graph_snapshot': snapshot})
            elif snapshot.get('kind') == 'tracker':
                sources.append({'kind': 'tracker', 'result_digest': snapshot['result_digest'],
                                'kb_slug': snapshot['query']['kb_slug'], 'tracker_snapshot': snapshot})
            elif snapshot.get('doc_id'):
                add_document(snapshot)
        if not visible_citations(sources, user):
            return {}
    except (KeyError, ValueError, TypeError):
        return {}
    return context


def conversation_history(conversation, user, *, enhanced=False):
    """Choose model context without reviving prose from a stale field policy."""
    from .publication import visible_citations
    from .personal_memory import current_revisions
    scope = field_visibility_scope(user)
    context = load_context(conversation, user, field_scope=scope)
    if context or not field_visibility_current(conversation.agent_context, user, scope=scope):
        return context, []
    messages = list(conversation.messages.prefetch_related('attachments').order_by('created_at', 'pk'))
    memory_ids = {pk for item in messages if isinstance(item.personal_memory_refs, dict) for pk in item.personal_memory_refs}
    published = recent_history(
        messages, memory_revisions=current_revisions(user.pk, memory_ids),
        enhanced=enhanced, visible=lambda citations: visible_citations(citations, user),
    )
    return context, published


def _only_image_verdicts(prefix):
    """Recognize complete, optionally fenced verdicts at the start of an old saved answer."""
    remaining = prefix.strip()
    if not remaining or '"confidence"' not in remaining:
        return False
    decoder = json.JSONDecoder()
    while remaining:
        fenced = remaining.startswith('```')
        if fenced:
            opening, _, remaining = remaining.partition('\n')
            if opening.strip().lower() not in ('```', '```json'):
                return False
            remaining = remaining.lstrip()
        try:
            verdict, end = decoder.raw_decode(remaining)
        except (ValueError, RecursionError):
            return False
        if (not isinstance(verdict, dict) or set(verdict) != {'match', 'confidence', 'caption', 'reason'}
                or type(verdict['match']) is not bool or type(verdict['confidence']) not in (int, float)
                or not isinstance(verdict['caption'], str) or not isinstance(verdict['reason'], str)):
            return False
        remaining = remaining[end:].lstrip()
        if fenced:
            if not remaining.startswith('```'):
                return False
            remaining = remaining[3:].lstrip()
    return True


def mark_legacy_visuals(messages, context):
    """Reconcile older image replies and citations with the saved answer-model transcript."""
    from .publication import citation_key

    def visual(c):
        return (c.get('images'), c.get('value_cards'), (c.get('tracker_snapshot') or {}).get('chart'))

    if not any(m['role'] == 'ai' and ('"confidence"' in m['content'] or
               any('show_visuals' not in c and any(visual(c)) for c in m['citations'])) for m in messages):
        return
    pairs = []
    question = None
    for message in messages:
        if message['role'] == 'user':
            question = message['content']
        elif message['role'] == 'ai' and question is not None:
            if message['completion_status'] == 'complete':
                pairs.append((question, message))
            question = None
    transcript = context.get('messages') if isinstance(context, dict) else None
    if not isinstance(transcript, list):
        return
    turns = []
    for item in transcript:
        if not isinstance(item, dict) or not isinstance(item.get('data'), dict):
            return
        data = item['data']
        if item.get('type') == 'human':
            turns.append([data.get('content'), None, set(), False])
        elif turns and item.get('type') == 'ai':
            turns[-1][1] = data.get('content')
            turns[-1][2].update(call.get('name') for call in data.get('tool_calls') or [] if isinstance(call, dict))
            if data.get('tool_calls') and data.get('content'):
                turns[-1][3] = True  # Preserve text the answer model emitted alongside a tool call.
    if not turns or len(turns) > len(pairs):
        return
    previous = {}
    for (question, message), (prompt, answer, tools, has_preface) in zip(pairs[-len(turns):], turns, strict=True):
        if not (isinstance(prompt, str) and (prompt == question or prompt.startswith(question + '\n\n'))
                and isinstance(answer, str)):
            previous = {}
            continue
        answer = answer.strip()
        displayed = message['content'].strip()
        if ('kb_image_search' in tools and not has_preface and answer and displayed != answer
                and displayed.endswith(answer) and _only_image_verdicts(displayed[:-len(answer)])):
            message['content'] = displayed = answer
        if answer != displayed:
            previous = {}
            continue
        for citation in message['citations']:
            key = citation_key(citation)
            assets = visual(citation)
            if 'show_visuals' in citation or not any(assets) or assets != previous.get(key):
                continue
            selectors = ({'tracker_visualize', 'tracker_lookup', 'tracker_analyze', 'tracker_show_value'}
                         if citation.get('kind') == 'tracker' else {'kb_select_evidence', 'kb_image_search', 'kb_show_value'})
            if not tools.intersection(selectors):
                citation['show_visuals'] = False
        previous = {citation_key(c): visual(c) for c in message['citations']}


def remove_legacy_kb_defaults(messages):
    """Remove only the old injected first line, preserving user text and tool data."""
    import re
    from langchain_core.messages import HumanMessage
    prefix=re.compile(r'^【当前默认知识库：[^\r\n】]*】\r?\n')
    cleaned=[]
    for message in messages:
        if isinstance(message,HumanMessage) and isinstance(message.content,str):
            text=prefix.sub('',message.content,count=1)
            if text!=message.content:message=message.model_copy(update={'content':text})
        cleaned.append(message)
    return cleaned


def remove_retired_chat_tools(messages):
    """续聊不重放已退役的选库和事实查询工具，保留同批其它工具及已发表的对话。"""
    from langchain_core.messages import AIMessage, FunctionMessage, ToolMessage

    catalog = "list_knowledge_bases"
    retired = (catalog, "kb_graph_search")
    old_guides = (
        f"需要选库时调用 {catalog}。", f"请用 {catalog} 查看可选项。", f"请用{catalog}查看可选项。",
        f"请先用 {catalog} 找到其下的文档库 slug，再用该 slug 调用本工具。",
    )
    cleaned = []
    retired_ids = set()

    def keep_call(call):
        if not isinstance(call, dict):
            return True
        function = call.get("function")
        nested_name = function.get("name") if isinstance(function, dict) else None
        if call.get("name") not in retired and nested_name not in retired:
            return True
        for key in ("id", "call_id"):
            if call.get(key):
                retired_ids.add(call[key])
        return False

    for message in messages:
        if isinstance(message, AIMessage):
            retired_ids.clear()
            calls = [c for c in message.tool_calls if keep_call(c)]
            invalid = [c for c in message.invalid_tool_calls if keep_call(c)]
            extra = dict(message.additional_kwargs)
            if isinstance(extra.get("tool_calls"), list):
                extra["tool_calls"] = [c for c in extra["tool_calls"] if keep_call(c)]
            if extra.get("function_call") and not keep_call(extra["function_call"]):
                del extra["function_call"]
            content = message.content
            if isinstance(content, list):
                content = [part for part in content if not isinstance(part, dict)
                           or part.get("type") not in ("tool_use", "tool_call", "function_call")
                           or keep_call(part)]
            if (calls != message.tool_calls or invalid != message.invalid_tool_calls
                    or extra != message.additional_kwargs or content != message.content):
                if not extra.get("tool_calls"):
                    extra.pop("tool_calls", None)
                if not (content or calls or invalid or extra.get("tool_calls") or extra.get("function_call")):
                    continue
                message = message.model_copy(update={"tool_calls": calls, "invalid_tool_calls": invalid,
                                                     "additional_kwargs": extra, "content": content})
        elif isinstance(message, (ToolMessage, FunctionMessage)):
            if message.name in retired or getattr(message, "tool_call_id", None) in retired_ids:
                continue
            # 旧检索工具的参数错误中也可能带有当时的选库指引。
            text = message.content
            if isinstance(text, str) and catalog in text and text.startswith(("请明确提供", "知识库", "「")):
                for guide in old_guides:
                    if text.endswith(guide):
                        message = message.model_copy(update={"content": text.removesuffix(guide) + "请从当前知识库清单选择来源。"})
                        break
        else:
            retired_ids.clear()
        cleaned.append(message)
    return cleaned
