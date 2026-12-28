"""在当前账号及用户选定的来源范围内构建 EnGenie 问答代理，通过 SSE 返回结果。"""
from __future__ import annotations

import json
import traceback
from functools import lru_cache
from pathlib import Path
from typing import AsyncGenerator, Literal
from uuid import UUID

from asgiref.sync import sync_to_async
from langgraph.constants import TAG_NOSTREAM
from .clocked_chat import ClockedChatOpenAI as ChatOpenAI

from .config import llm_settings, retrieval_settings
from .search_coverage import report_gap, report_limit
from .tracker_tool_schema import TrackerFilter, TrackerGroup, TrackerMetric, TrackerOrder

# SSE 事件类型（与前端约定）
SSE_REASONING = "reasoning"
SSE_TOOL_START = "tool_start"
SSE_TOOL_END = "tool_end"
SSE_TOKEN = "token"
SSE_ERROR = "error"
SSE_CODE_RUN = "code_run"  # 浏览器 Pyodide 沙箱执行的代码
SSE_USAGE = "usage"        # 本轮 token 用量统计
SSE_CITATIONS = "citations"
SSE_STEP = "step"          # 管线阶段（query_plan/hybrid_search/answer_generation/answer_verification）
SSE_VERIFY = "verify"      # 核实结论 {ok, issues}——不过则前端拒答展示
def _pick_anchor(clean_text: str) -> str:
    """从片段正文挑一个「查看页高亮锚点」。

    优先部件名/材质/中文短语（独特、能定位到具体行）；排除报告号/日期型
    「数字-字母-数字」串（如 25Y0457 全文出现几十次，落点会到首页而非目标处）。
    """
    import re as _re
    first_line = clean_text.split("\n", 1)[0].strip()
    cands = _re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{6,40}", first_line)
    for c in cands:
        if _re.fullmatch(r"\d+[A-Za-z]\d+[A-Za-z0-9]*", c):
            continue  # 报告号/日期型，太泛
        return c
    # 全部候选都被排除（整行都是报告号类 token）→ 退而求其次取行首
    return first_line[:30]


# ── 视觉模式：检索命中的图片以多模态内容块随工具结果发给模型 ──
# LangChain 工具返回 list[dict] 内容块（{"type":"image","base64":...}）时，
# 会被转成多模态 ToolMessage，模型下一轮直接「看到」图片本体。
_VISION_MAX_IMAGES = 4   # 每次检索最多附带张数（防 base64 撑爆上下文）
_VISION_MAX_SIDE = 1568  # 缩边上限（主流多模态输入档；与照片入库同规格）

# ── 图片精确检索 kb_image_search：向量召回 → 概率门槛 → 多模态逐张复核 ──
_IMG_LANE_CANDIDATES = 8   # 向量召回候选数
_IMG_PROB_TEMP = 0.05      # softmax 温度（余弦相似度差 0.05 ≈ 概率权重 2.7 倍）
_IMG_REVIEW_PROB = 0.15    # 全部候选或独立照片中的相对概率门槛
_IMG_REVIEW_TOPN = 3       # 每次最多复核 3 张
_IMG_JUDGE_SYS = (
    "你是图片匹配审核员：给定用户的找图需求和一张候选图片，判断图片是否匹配需求。"
    '只输出一个 JSON 对象、不要输出任何其它文字：'
    '{"match": true或false, "confidence": 0-100的整数, '
    '"caption": "20字以内描述图片实际内容", "reason": "20字以内判断依据"}'
)


def _image_content_block(doc_id: str, name: str) -> dict | None:
    """文档插图 → LangChain 图片内容块（base64；超边自动缩放重编码）。

    name 形如 page<N>（视觉文档模式的整页块）时按需渲染原 PDF 第 N 页。
    """
    import base64 as _b64
    import io as _io
    from .pipeline import doc_image_dir

    data: bytes | None = None
    mime = "image/jpeg"
    if name.startswith("page") and name[4:].isdigit():
        # 整页块：渲染原 PDF 页（页面渲染图不落盘，按需生成）
        try:
            from .models import Document
            from .pipeline import _render_page_jpeg
            doc = Document.objects.get(id=doc_id)
            raw = _render_page_jpeg(Path(doc.file.path), int(name[4:]) - 1)
            if raw:
                data, mime = raw, "image/jpeg"
        except Exception:
            data = None
    if data is None:
        p = doc_image_dir(doc_id) / name
        try:
            data = p.read_bytes()
        except OSError:
            return None
        mime = {'.png': 'image/png', '.webp': 'image/webp'}.get(p.suffix.lower(), 'image/jpeg')
    try:
        from PIL import Image
        with Image.open(_io.BytesIO(data)) as im:
            if im.width > _VISION_MAX_SIDE or im.height > _VISION_MAX_SIDE:
                im.thumbnail((_VISION_MAX_SIDE, _VISION_MAX_SIDE))
                buf = _io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=85)
                data, mime = buf.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001 —— 解码失败用原图，交给服务端报错
        pass
    return {"type": "image",
            "base64": _b64.b64encode(data).decode(),
            "mime_type": mime}


def _text_only_tool_history(messages):
    """Keep saved captions while omitting pixels unsupported by this model."""
    from langchain_core.messages import ToolMessage

    def caption_status(text):
        try:
            result = json.loads(text)
        except (TypeError, ValueError):
            return text
        if not isinstance(result, dict) or result.get('kind') != 'rag_chunks':
            return text
        statuses = result.get('image_inputs')
        if not isinstance(statuses, list):
            return text
        changed = False
        for item in statuses:
            if isinstance(item, dict) and item.get('status') in ('delivered', 'already_delivered'):
                item.update(status='caption_only', reason='vision_disabled')
                changed = True
        return json.dumps(result, ensure_ascii=False, separators=(',', ':')) if changed else text

    prepared = []
    for message in messages:
        if not isinstance(message, ToolMessage):
            prepared.append(message)
            continue
        content = message.content
        if isinstance(content, str):
            content = caption_status(content)
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and part.get('type') in ('image', 'image_url', 'input_image'):
                    parts.append({'type': 'text', 'text': 'Image pixels omitted for the current text-only model; only the caption is available.'})
                elif isinstance(part, dict) and part.get('type') == 'text':
                    parts.append({**part, 'text': caption_status(part.get('text', ''))})
                else:
                    parts.append(part)
            content = parts
        prepared.append(message.model_copy(update={'content': content}))
    return prepared


def _softmax_probs(dists: list, temp: float = _IMG_PROB_TEMP) -> list[float]:
    """余弦距离列表 → 相对概率（对相似度 1-distance 做 softmax）。

    相似度本身只有零点几的差异，用较小温度放大成明显的概率集中，
    才符合「概率最高的图优先复核、低概率不浪费复核」的使用直觉。
    """
    import math
    sims = [1.0 - d if d is not None else -1.0 for d in dists]
    top = max(sims)
    exps = [math.exp((s - top) / temp) for s in sims]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


def _image_review_indices(candidates, probs):
    """Keep the strongest matches and use spare reviews for close photo matches."""
    from .tracker_archives import MANUAL_FILE_TYPES

    chosen = [i for i, p in enumerate(probs[:_IMG_REVIEW_TOPN]) if p >= _IMG_REVIEW_PROB] or [0]
    photos = [i for i, row in enumerate(candidates)
              if MANUAL_FILE_TYPES.get(Path(row.get("source") or "").suffix[1:].lower()) == "image"]
    if 0 in photos and len(photos) < len(candidates):
        # In a mixed library, several diagrams can dilute a strong photo match.
        # Apply the same threshold within photos, retaining only those with at
        # least half the leading photo's weight. Never displace an existing pick.
        threshold = max(probs[0] / 2, _IMG_REVIEW_PROB * sum(probs[i] for i in photos))
        for i in photos:
            if len(chosen) >= _IMG_REVIEW_TOPN:
                break
            if i not in chosen and probs[i] >= threshold:
                chosen.append(i)
    return sorted(chosen)


def _parse_img_verdict(text: str) -> dict:
    """解析视觉复核模型输出的 JSON 判定（容忍代码围栏与前后杂文）。"""
    import json as _json
    import re as _re
    m = _re.search(r"\{.*\}", text or "", _re.S)
    if not m:
        return {"match": None, "note": "复核输出无法解析"}
    try:
        obj = _json.loads(m.group(0))
    except ValueError:
        return {"match": None, "note": "复核输出不是合法 JSON"}
    if not isinstance(obj, dict) or not isinstance(obj.get("match"), bool):
        return {"match": None, "note": "复核输出缺少 match 布尔字段"}
    conf = obj.get("confidence")
    return {
        "match": obj["match"],
        "confidence": conf if isinstance(conf, (int, float)) and not isinstance(conf, bool) else None,
        "caption": str(obj.get("caption") or "")[:80],
        "reason": str(obj.get("reason") or "")[:80],
    }


def _judge_candidate(judge, query: str, data_url: str) -> dict:
    """送审一张候选图：system 约束只出 JSON；不合规则重试一次；仍不成按关键词兜底。

    实测 qwen 类模型在无格式约束时会回「匹配。理由：……」的长散文，导致
    解析全失败、一张图都确认不了——所以这里三道防线：
    ①system 消息强制 JSON；②解析失败带提醒重试一次；③仍失败时按开头
    关键词（不匹配/匹配，先查否定）兜底判定，绝不把整段散文丢给主模型。
    """
    from langchain_core.messages import HumanMessage
    msgs = [("system", _IMG_JUDGE_SYS),
            HumanMessage(content=[
                {"type": "text",
                 "text": f"用户想找的图片：{query}\n请判断这张候选图片是否匹配上述需求。"},
                {"type": "image_url", "image_url": {"url": data_url}},
            ])]
    # Keep the verdict available to the tool, including on retry, without
    # inheriting the answer stream's token-by-token callback behavior.
    review_options = {"config": {"tags": [TAG_NOSTREAM]}, "stream": False}
    text = getattr(judge.invoke(msgs, **review_options), "text", "")
    v = _parse_img_verdict(text)
    if v["match"] is None:
        text = getattr(judge.invoke(msgs + [HumanMessage(
            "你上一条回复不是纯 JSON。重新回答：只输出一个 JSON 对象，不要任何其它文字。")], **review_options),
            "text", "")
        v = _parse_img_verdict(text)
    if v["match"] is None:
        head = (text or "")[:80]
        if "不匹配" in head:
            return {"match": False, "confidence": None, "caption": "",
                    "reason": "按关键词判定"}
        if "匹配" in head:
            return {"match": True, "confidence": None, "caption": "",
                    "reason": "按关键词判定"}
    return v

  # 本轮检索的来源出处（含 doc_id/text，供前端渲染链接）

# 进程级持久化 checkpointer（AsyncSqliteSaver，data/checkpoints.sqlite3）。
# 同一 thread_id 跨请求/跨重启共享同一会话上下文。
_CHECKPOINTER = None
_CHECKPOINTER_LOCK = None


async def _get_checkpointer():
    """惰性创建并返回进程级 AsyncSqliteSaver（连接常驻整个进程生命周期）。"""
    global _CHECKPOINTER, _CHECKPOINTER_LOCK
    import asyncio as _asyncio

    if _CHECKPOINTER is not None:
        return _CHECKPOINTER
    if _CHECKPOINTER_LOCK is None:
        _CHECKPOINTER_LOCK = _asyncio.Lock()
    async with _CHECKPOINTER_LOCK:
        if _CHECKPOINTER is None:
            import aiosqlite
            from django.conf import settings as _settings
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

            cp_path = _settings.DATA_DIR / "checkpoints.sqlite3"
            cp_path.parent.mkdir(parents=True, exist_ok=True)
            # 自行打开常驻连接（不在 async with 里，保持存活），交给 saver
            conn = await aiosqlite.connect(str(cp_path))
            saver = AsyncSqliteSaver(conn)
            await saver.setup()
            _CHECKPOINTER = saver
    return _CHECKPOINTER


def _get_llm(llm_cfg: dict) -> ChatOpenAI:
    from .personal_chat import chat_clients
    from django.utils.translation import get_language
    from .config import validate_answer_endpoint, answer_model_options
    validate_answer_endpoint(llm_cfg)
    return ChatOpenAI(
        interface_language=llm_cfg.get("response_language") or get_language() or "zh-hans",
        **({"clock_in_record_state":True} if llm_cfg.get("clock_in_record_state") else {}),
        **answer_model_options(llm_cfg),
        **chat_clients(llm_cfg.get("single_request_connections", False),
                       retain_connection=llm_cfg.get("retain_connection", False)),
    )


def _rows_label(prov_blocks) -> str:
    """溯源块里的表格行区间 → 人读标签（「表第3-9行」）；无行信息返回空。"""
    for b in prov_blocks or []:
        rs = b.get("rows") if isinstance(b, dict) else None
        if isinstance(b, dict) and b.get("kind") == "table" and isinstance(rs, list) and len(rs) == 2:
            return f"表第{rs[0]}行" if rs[0] == rs[1] else f"表第{rs[0]}-{rs[1]}行"
    return ""


def _dept_names(department) -> list[str]:
    """部门参数归一化：兼容旧的单个部门名（str）与新的部门名列表。

    一个账号现在可属多个部门，调用方直接传 access.user_departments(user)
    （里面含「通用」，去重交给下游的集合运算）。
    """
    if not department:
        return []
    names = [department] if isinstance(department, str) else list(department)
    return [n for n in dict.fromkeys((n or "").strip() for n in names) if n]


def _dept_scope(department) -> tuple[bool, list[str]]:
    """返回（是否按部门限定，允许的部门名列表含「通用」）。

    只有**完全没传**部门（内部调用）才是「不过滤」；传了但只含「通用」等于
    “只能看通用”，不是“不限”——把两者混淆等于给全站账号放开全部部门库。
    """
    from .models import DEPARTMENT_GENERAL

    names = _dept_names(department)
    if not names:
        return False, []
    return True, sorted({DEPARTMENT_GENERAL, *(n for n in names if n != DEPARTMENT_GENERAL)})


def _chunk_neighbors(source: str, anchor: str, direction: str, department="",
                     kb_slug: str = "", user=None) -> str:
    """kb_neighbor_chunk 工具正文（模块级便于测试）。

    department 可传单个部门名或部门名列表（一个账号可属多个部门）。

    用文档的 md_content 重建切块序列（与入库同一条切块链路：
    _md_for_embedding → _section_aware_chunk），按 anchor（从检索片段
    原样复制的连续文字）定位所在块，返回相邻块文本。不查向量库、
    不消耗嵌入预算；块设置（chunk_size/overlap）变更后重建序列与
    库内存量块可能不同，但相邻关系仍按原文正确。
    """
    import re as _re

    from .models import DEPARTMENT_GENERAL, Document
    from .pipeline import _document_text_chunks

    from . import access
    q = Document.objects.select_related("kb").filter(original_name=source, status=Document.Status.COMPLETED).filter(access.kb_q(user,"kb__") if user is not None else access.shared_q("kb__"))
    if department:
        q = q.filter(kb__department__in=[DEPARTMENT_GENERAL, *_dept_names(department)])
    if kb_slug:
        q = q.filter(kb__slug=kb_slug)
    doc = q.order_by("created_at").first()
    if doc is None:
        return f"未找到来源文档「{source}」（或不在可见范围内）。"
    if not doc.md_content:
        return f"文档「{source}」无可检索文本。"
    chunks, _ = _document_text_chunks(doc, doc.md_content, source)
    if len(chunks) < 2:
        return f"文档「{source}」只有 1 个片段，没有相邻片段。"

    def _norm(s: str) -> str:
        return _re.sub(r"\s+", "", s or "")

    a = _norm(anchor)
    if len(a) < 6:
        return "anchor 太短：请从检索到的片段正文中原样复制至少 6 个连续字符。"
    idx = next((i for i, c in enumerate(chunks) if a in _norm(c.page_content)), None)
    if idx is None:
        return ("在「%s」中未定位到该片段（anchor 与原文不匹配）。"
                "请从检索结果里原样复制片段中的一段文字再试。" % source)

    seq = {"prev": [idx - 1], "next": [idx + 1], "both": [idx - 1, idx + 1]}.get(
        (direction or "both").lower(), [idx - 1, idx + 1])
    outs = []
    for j in seq:
        if 0 <= j < len(chunks):
            c = chunks[j]
            sec = c.metadata.get("section") or ""
            pos = "上一片段" if j < idx else "下一片段"
            head = f"（{pos} · 来源文档: {source}"
            head += f"（章节: {sec}）" if sec else ""
            head += f" · 全文共 {len(chunks)} 块，当前第 {j + 1} 块）"
            outs.append(head + "\n" + c.page_content)
        else:
            outs.append("（已到文档边界，该方向没有更多片段）")
    return "\n\n".join(outs)


def _image_search_core(query: str, target: str, lane_slugs: list[str],
                       llm_cfg: dict, cite_sink: list, max_out: int, *, selection=None):
    """kb_image_search 工具正文（模块级便于测试）。

    两段式精确找图：①多模态向量召回图片候选（WeMM 图片专用道），按 softmax
    计算相对概率；②选取最多 _IMG_REVIEW_TOPN 张候选（混合库兼顾独立照片）
    逐张送视觉模型「审图」（llm_cfg 未开视觉时跳过复核，降级为仅向量+OCR
    图注）；确认匹配的图片写入 cite_sink（前端引用区自动展示）。返回给模型
    的文本，视觉模式下确认图片以多模态内容块随结果附上（模型可直接描述图中
    细节）。
    """
    no_images = (f"在库「{target}」中未召回图片候选（库内无图片块，或与描述的相似度过低）。"
                 "可换更具体的图片描述重试；若文档确有插图，请检查该文档是否已重新入库。")
    # ── 第一段：多模态向量召回 ──
    try:
        from .retriever import _image_lane, _without_generated_feed_documents
        lane_slugs = _without_generated_feed_documents(lane_slugs)
        if not lane_slugs:
            return no_images
        from .pipeline import _embeddings
        q_emb = _embeddings().embed_query(query)
        if q_emb is None:
            report_gap("图片", *lane_slugs)
        cands = _image_lane(lane_slugs, q_emb, limit=_IMG_LANE_CANDIDATES)
    except Exception as e:
        report_gap("图片", *lane_slugs)
        return f"图片召回失败（库 {target}）：{e}"
    # 同一文档同一张图去重（一张图可能被多行图注引用产生多个块）
    seen: set[tuple[str, str]] = set()
    unique: list[dict] = []
    for c in cands:
        key = (c.get("doc_id") or "", c.get("image") or "")
        if not key[0] or not key[1] or key in seen:
            continue
        seen.add(key)
        unique.append(c)
    if selection is not None:
        unique = [row for row, doc in zip(unique, selection._documents(unique, lane_slugs)) if doc]
    if not unique:
        return no_images
    try:  # 补页码溯源（图片块 chunk_id 规则 img-<doc_id>-<hash>）
        from . import provenance as _prov
        _prov.annotate_results(unique)
    except Exception:
        pass
    probs = _softmax_probs([c.get("distance") for c in unique])
    idx_review = _image_review_indices(unique, probs)

    # ── 第二段：视觉复核（站点 LLM 开启图片输入时逐张「审图」）──
    verdicts: dict[int, dict] = {}
    blocks_cache: dict[int, dict] = {}
    if llm_cfg.get("vision"):
        judge = None
        for i in idx_review:
            c = unique[i]
            blk = _image_content_block(c["doc_id"], c["image"])
            if blk is None:
                verdicts[i] = {"match": None, "note": "图片文件不可读"}
                continue
            blocks_cache[i] = blk
            try:
                if judge is None:
                    judge = _get_llm({**llm_cfg, "temperature": 0.0})
                data_url = f"data:{blk['mime_type']};base64,{blk['base64']}"
                verdicts[i] = _judge_candidate(judge, query, data_url)
            except Exception as e:
                verdicts[i] = {"match": None, "note": f"视觉复核请求失败：{str(e)[:120]}"}
    confirmed = [i for i in idx_review if verdicts.get(i, {}).get("match") is True][:max_out]

    vision_on = bool(llm_cfg.get("vision"))
    if not vision_on:
        shown = list(range(min(max_out, len(unique))))
        head = (f"图片检索完成（模式：仅向量召回——站点未开启「LLM 支持图片输入」，"
                f"无法视觉复核，结果按相似度排序、未经看图确认，图注来自 OCR）。"
                f"召回 {len(unique)} 张候选，概率前列的 {len(shown)} 张已附到回答引用区供用户查看。"
                "回答时只依据图注与来源描述，不要声称已看过图片内容；"
                "如需真正逐张确认匹配，请在站点设置中开启 LLM 图片输入。")
    elif confirmed:
        shown = confirmed
        head = (f"图片检索完成（向量召回 + 逐张视觉复核）：召回 {len(unique)} 张候选，"
                f"复核 {len(idx_review)} 张，确认匹配 {len(confirmed)} 张。"
                "确认匹配的图片已自动附到回答引用区，用户可直接查看。"
                "回答时说明每张匹配图片的来源文档与页码及复核结论；"
                "不要在回答里拼贴图片地址；被复核排除的候选不要当作匹配结果展示。"
                "最终回答用简洁的列表或表格汇总即可，不要逐张长篇复述复核理由。")
    else:
        shown = []
        head = (f"图片检索完成（向量召回 + 逐张视觉复核）：召回 {len(unique)} 张候选，"
                f"复核 {len(idx_review)} 张，均未确认匹配。请如实告知用户没有找到符合描述的图片，"
                "可建议用户换更具体的描述（对象/部件/场景/图类型）后重试。"
                "注意：你没有看到任何图片本体——不要声称已查看图片内容，"
                "也不要凭图注文字想象或脑补图片细节。")

    lines = []
    for n, c in enumerate(unique, 1):
        i = n - 1
        v = verdicts.get(i)
        prob = round(probs[i] * 100)
        src = c.get("source") or "未知来源"
        if c.get("section"):
            src += f"（章节: {c['section']}）"
        if c.get("page_label"):
            src += f" · {c['page_label']}"
        if v is None:
            mark = "○"
            note = "未复核（未进概率前 3，或概率低于 15%）" if vision_on else "未复核（站点未开启 LLM 图片输入）"
            cap = c.get("text", "")
        elif v.get("match") is True:
            mark = "✓"
            conf = v.get("confidence")
            note = "视觉复核：匹配" + (f"（置信 {conf}%）" if conf is not None else "")
            if v.get("reason"):
                note += f"，{v['reason']}"
            cap = v.get("caption") or c.get("text", "")
        elif v.get("match") is False:
            mark = "✗"
            note = "视觉复核：不匹配"
            if v.get("reason"):
                note += f"（{v['reason']}）"
            cap = v.get("caption") or ""
        else:
            mark = "？"
            note = f"复核未完成（{v.get('note', '未知原因')}）"
            cap = c.get("text", "")
        lines.append(f"[{n}] {mark} 向量概率 {prob}% · {note}\n"
                     f"    (来源文档: {src})\n    图片内容: {cap}")
    text_out = head + "\n\n" + "\n\n".join(lines)

    if selection is not None:
        # These images/captions have actually been returned by the tool. Register
        # them as read evidence; selection still belongs to the agent.
        shown=shown[:16]
        rows=[dict(unique[i],type='image',visual_confirmed=bool(verdicts.get(i,{}).get('match'))) for i in shown]
        if rows:
            directory=json.loads(selection.discover(rows,lane_slugs,query=query,limit=len(rows)))
            ids=[item['candidate_id'] for item in directory.get('candidates',[])]
            loaded=selection.read(ids,include_images=vision_on) if ids else json.dumps(directory,ensure_ascii=False)
            read_parts=loaded if isinstance(loaded,list) else [{'type':'text','text':loaded}]
            ready={(selection.candidates[cid]['row']['doc_id'],selection.candidates[cid]['row'].get('image'))
                   for cid in ids if cid in selection.loaded}
            shown=[i for i in shown if (str(unique[i]['doc_id']),unique[i]['image']) in ready]
            confirmed=[i for i in confirmed if i in shown]
            text_out=(('已载入图片来源与完整图注，视觉复核状态见下。' if shown else '没有载入可用图片依据，见读取结果。')+
                '\n'+head.replace('已自动附到回答引用区','将在选定依据后附到回答引用区').replace('已附到回答引用区供用户查看','将在选定依据后附到引用区供用户查看'))
            notice=('以 image_inputs 的 delivered/already_delivered 判断是否已收到图片本体；caption_only 只读到图注，不能声称看过图片。'
                '\n调用 kb_select_evidence 选择实际采用的已读 candidate_id，然后回答；不采用的文本候选无需读取。')
            # Use the shared reader for delivery, identity labels and the per-turn
            # image cap. A relevance judge seeing pixels is not the answer model
            # receiving those pixels, and must not mark them as delivered.
            return [{'type':'text','text':text_out}]+read_parts+[{'type':'text','text':notice}]
        else:text_out=head
    # Legacy callers can still collect citations; agent calls use final selection.
    for i in shown if selection is None else []:
        c = unique[i]
        if str(c.get("image", "")).startswith("page") and c.get("chunk_id"):
            img_url = f"/kb/evidence/{c['chunk_id']}/page.png"
        else:
            img_url = f"/kb/doc/{c['doc_id']}/img/{c['image']}"
        ex = next((x for x in cite_sink if x.get("doc_id") == c["doc_id"]), None)
        if ex is None:
            cite_sink.append({
                "doc_id": c["doc_id"], "source": c.get("source", ""),
                "highlights": [], "images": [img_url], "chunks": [],
            })
        else:
            ex.setdefault("images", [])
            if img_url not in ex["images"]:
                ex["images"].append(img_url)

    if vision_on and confirmed:
        parts = [{"type": "text",
                  "text": text_out + "\n\n（下方附确认匹配的图片本体，请依据图片内容本身向用户描述图中细节）"}]
        for i in confirmed:
            blk = blocks_cache.get(i) or _image_content_block(unique[i]["doc_id"], unique[i]["image"])
            if blk:
                parts.append(blk)
        if len(parts) > 1:
            return parts
    return text_out


def _build_agent(kb_slug: str, thread_id: str, llm_cfg: dict, top_k: int, checkpointer,
                 citations: list | None = None, department="",
                 evidence: list | None = None, allowed_kb_slugs: list | None = None,
                 overview: bool = False, retrieval_state: dict | None = None,
                 relationship_conversation_id=None, relationship_user_id=None,
                 conversation_context: dict | None = None, memory_tools=(), search_scope=None,
                 personal_context: str = "", catalog_question: str = "", has_attachments: bool = False,
                 answer_retry: dict | None = None):
    """构建无默认检索来源的会话代理；kb_slug 仅用于显式手册概览。

    llm_cfg / top_k / department 由调用方在同步上下文中解析后传入，避免在 async
    上下文里访问数据库（Django 默认禁止）。

    department: 当前用户部门，单个部门名或部门名列表。空 = 不过滤（兼容旧调用）；
    非空则系统目录仅含可读范围中的库，kb_search / kb_fetch_doc
    对不可访问的库返回不存在（不泄露存在性）。

    citations: 输出实际采用的文档和台账来源，可从上一轮完成的来源快照开始。

    evidence: 可选的可变列表；检索工具把带页码的证据片段（供答案核实步
    对照）追加进去，可包含会话中已取得的原文依据。
    """
    from langchain.agents import create_agent


    overview_kb_slug = kb_slug  # Only an explicitly named manual overview may preload evidence.
    cite_sink = citations if citations is not None else []
    evidence_sink = evidence if evidence is not None else []

    from . import access
    from django.contrib.auth import get_user_model

    dept_scoped, dept_allowed = _dept_scope(department)
    # 只要传了部门范围（哪怕只有「通用」）就要卡；完全没传才是内部调用不过滤。
    dept_scope = set(dept_allowed)
    actor=None
    if relationship_user_id is not None:
        try:actor=get_user_model().objects.filter(pk=relationship_user_id,is_active=True).first()
        except (ValueError,TypeError):pass
    allowed_scope=set(allowed_kb_slugs) if allowed_kb_slugs is not None else None
    if actor is not None:
        visible=access.accessible_doc_slugs(actor)
        allowed_scope=visible if allowed_scope is None else allowed_scope&visible
    elif relationship_user_id is not None:allowed_scope=set()
    # Internal callers without a user identity never acquire individual access.
    _dept_filter={} if actor is not None else {'visibility':'shared',**({'department__in':dept_allowed} if dept_scoped else {})}
    if allowed_scope is not None:_dept_filter['slug__in']=allowed_scope

    def _dept_allowed(kb_obj):
        if allowed_scope is not None and kb_obj.slug not in allowed_scope:return False
        if actor is not None:return access.kb_accessible(actor,kb_obj)
        if access.root_kb(kb_obj).visibility=='individual':return False
        return not dept_scoped or kb_obj.department in dept_scope

    from .active_fields import field_selection_owner
    from functools import lru_cache
    from .spreadsheet_rows import SPREADSHEET_TYPES, is_table_query_kb, row_documents_q, uses_rows

    @lru_cache(maxsize=1)
    def spreadsheet_scopes():
        from .models import Document
        from django.db.models import Q
        docs = Document.objects.filter(kb__in=_readable_libraries(KnowledgeBase.objects.all()), status='completed')
        def scopes(queryset):
            return {key for pair in queryset.order_by().values_list('kb_id', 'kb__parent_id').distinct()
                    for key in pair if key is not None}
        rows = scopes(docs.filter(row_documents_q()))
        vector_scope = Q(file_type__in=SPREADSHEET_TYPES) & (Q(kb__table_query=True) | Q(kb__parent__table_query=True))
        if rows:
            vector_scope |= Q(kb_id__in=rows) | Q(kb__parent_id__in=rows)
        return rows, scopes(docs.filter(vector_scope).exclude(row_documents_q()))

    def _structured_target(kb_obj):
        owner = field_selection_owner(kb_obj)
        if owner and owner.active_fields is not None:
            return owner
        rows, vectors = spreadsheet_scopes()
        if (is_table_query_kb(kb_obj) or kb_obj.pk in rows) and kb_obj.pk not in vectors:
            return kb_obj.parent if kb_obj.parent_id else kb_obj
        return None

    def _structured_notice(target):
        return json.dumps({'query_mode': 'table', 'kb_slug': target.slug,
            'notice': 'Query this library using tracker_preview, tracker_lookup or tracker_analyze. '
                      'Only selected fields are available. Raw source documents are not returned '
                      'to EnGenie while fields are hidden.'}, ensure_ascii=False)

    def _document_allowed(kb_obj):
        return _dept_allowed(kb_obj) and _structured_target(kb_obj) is None

    def _readable_libraries(queryset):
        readable = access.kb_q(actor) if actor is not None else access.shared_q()
        libraries = queryset.filter(readable, **_dept_filter)
        return libraries if actor is not None else access.model_source_libraries(libraries)

    def _child_slugs(folder, *, documents_only=True):
        children = _readable_libraries(folder.children.filter(is_folder=False))
        if not documents_only:
            return list(children.values_list('slug', flat=True))
        return [child.slug for child in children.select_related('parent') if _structured_target(child) is None]

    from .rag_selection import RagSelection
    from .kb_links import RelationshipScope
    record_scope = bool(search_scope and search_scope.get("row"))
    relationship_scope = (RelationshipScope(lambda kb: False) if record_scope else
                          RelationshipScope(_dept_allowed, relationship_conversation_id, relationship_user_id))
    def allowed_document(doc):
        return not uses_rows(doc)
    if record_scope:
        from .chat_scope import contains_source
        def allowed_document(doc):
            return not uses_rows(doc) and contains_source(actor, search_scope["row"], doc)
    rag_selection = RagSelection(_document_allowed,evidence_sink,cite_sink,retrieval_state,
        image_reader=_image_content_block if llm_cfg.get('vision') else None, relationship_scope=relationship_scope,
        saved=(conversation_context or {}).get('rag'), allowed_document=allowed_document)
    if retrieval_state is not None:
        retrieval_state['session'] = rag_selection

    def kb_relationships(kb_slug: str = "", offset: int = 0) -> str:
        """查看本会话起点库的直接关联、方向、备注和可见目标 kb_slug。首次读到文档或台账记录后才能展开。
        kb_slug 留空即固定起点，子文档沿用父库。has_more 时传 next_offset；目标库仍需另查原文或记录。
        """
        from .models import KnowledgeBase
        target = KnowledgeBase.objects.select_related('parent').filter(slug=kb_slug).first() if kb_slug else None
        if kb_slug and (target is None or not _dept_allowed(target)):
            return '知识库不存在。请从当前知识库清单选择来源。'
        try:
            return json.dumps(relationship_scope.describe(target, offset=offset), ensure_ascii=False, separators=(',', ':'))
        except ValueError as exc:
            return json.dumps({'error': str(exc)}, ensure_ascii=False)

    search_cap = 80 if llm_cfg.get("wechat_chat") else 40

    def kb_search(query: str, k: int = 0, kb_slug: str = "", document_ids: list[str] | None = None) -> str:
        """检索候选目录，不把全部命中正文发送给模型。

        返回各知识库/文档的候选数量、短预览和candidate_id。数量仅针对本次有界召回，
        不是全库精确命中总数。先确认正确文档/版本，再用kb_read_chunks读取所选候选。
        query 为问题或术语，kb_slug 指定库或文件夹。可传目录中几个文件的 document_ids 限定范围。k 默认20，常规上限40。
        """
        from .retriever import search as _search, search_folder as _search_folder
        from .models import Document, KnowledgeBase
        from .search_timing import search_timing, stage
        if not isinstance(query,str) or not 1<=len(query.strip())<=1000:
            return json.dumps({"error":"请提供1至1000字符的检索词。"},ensure_ascii=False)
        if isinstance(k,bool) or not isinstance(k,int) or not 0<=k<=search_cap:
            return json.dumps({"error":f"k使用0（默认）或1至{search_cap}。"},ensure_ascii=False)
        k = k or min(max(top_k,20),40)
        target = kb_slug
        if not target:return "请从当前知识库清单选择来源并明确提供 kb_slug。"
        target_kb = KnowledgeBase.objects.filter(slug=target).first()
        if target_kb is None or not _dept_allowed(target_kb):
            return f"知识库「{target}」不存在。请从当前知识库清单选择来源。"
        structured = _structured_target(target_kb)
        if structured is not None:
            return _structured_notice(structured)
        with search_timing(retrieval_state) as trace:
            with stage("scope"):
                scopes = _child_slugs(target_kb) if target_kb.is_folder else [target]
                selection = {}
                if document_ids is not None:
                    try:
                        ids = {UUID(value) for value in document_ids}
                    except (ValueError, TypeError, AttributeError):
                        ids = set()
                    docs = Document.objects.filter(kb__slug__in=scopes, status=Document.Status.COMPLETED).exclude(row_documents_q())
                    selected = list(docs.filter(pk__in=ids).values_list("kb__slug", "original_name", "pk"))
                    if not ids or len(selected) != len(ids):
                        return json.dumps({"error": "请选择此库目录中可读的已完成文档。"}, ensure_ascii=False)
                    # Names only narrow the index query. Keep the exact requested UUIDs
                    # even when several selected files share a display name.
                    selected_rows = {(slug, name, str(pk)) for slug, name, pk in selected}
                    from .deletion_visibility import selected_sources
                    selection = selected_sources(selected_rows)
                    scopes = list(selection)
                trace["documents"] = (len(ids) if selection else
                    Document.objects.filter(kb__slug__in=scopes, status=Document.Status.COMPLETED).exclude(row_documents_q()).count())
            try:
                if selection:
                    results = _search_folder(scopes, query, k=k, selected_documents=selection)
                elif target_kb.is_folder:
                    results = _search_folder(scopes,query,k=k,graph_scope_slugs=[target]) if scopes else []
                else:
                    results = _search(target,query,k=k)
            except Exception as exc:
                report_gap("文档", *scopes)
                return json.dumps({"error":f"检索失败：{str(exc)[:200]}"},ensure_ascii=False)
            # A full top-k page is expected even for a narrow query. Keep the
            # page size in the tool result, not as a turn-wide budget warning.
            with stage("previews"):
                try:
                    from .provenance import annotate_results
                    annotate_results(results)
                except Exception:
                    pass
                if selection:
                    results = [row for row in results if
                               (row.get("kb_slug"), row.get("source"), str(row.get("doc_id"))) in selected_rows]
                return rag_selection.discover(results, scopes, query=query, limit=k, wide=k > 40)

    def kb_read_chunks(candidate_ids: list[str]):
        """读取所选candidate_id的完整文字或图片，最多16个，受本轮预算限制。

        先按KB、文档和版本选对来源；不要批量读取所有候选。正文不截断，装不下的候选列入not_loaded。
        文字的linked_images列出关联图片candidate_id；按问题需要再次调用本工具读取图片本体。
        image_inputs.status为delivered/already_delivered才表示已收到本体，caption_only不能支持视觉描述。
        读取后用kb_select_evidence选择实际使用的文字和图片编号；所选图片显示为对话中的来源图片卡片。
        """
        return rag_selection.read(candidate_ids)

    def kb_select_evidence(candidate_ids: list[str], quotes: dict[str, str] | None = None) -> str:
        """确认本次回答真正采用的已读片段；只有这些片段会进入引用和答案核对。

        candidate_ids最多16个，可复用本会话此前已通过kb_read_chunks读取的编号。此选择替换此前选择，
        目录来源可提供 quotes（candidate_id 到支持答案的原句）以在原页标出对应段落。补读后重新选择。资料不足/需澄清时可用空数组。
        """
        return rag_selection.select(candidate_ids, quotes)

    def kb_show_value(candidate_id: str, title: str, value: float, quote: str, unit: str = '') -> str:
        """Display an exact numeric answer from a selected document passage as a value card.

        Use for simple manual/specification questions too, not only business data.
        First read the passage and select it with kb_select_evidence. Copy quote
        exactly (up to400 characters); value and its original unit must appear
        together in it. No calculation, unit conversion or unsourced values.
        title is a short, clear business label. The card appears above the answer.
        Once shown, answer a simple exact query with only the assigned [N] citation;
        do not repeat the number or add insights, caveats, or boilerplate.
        """
        return rag_selection.show_value(candidate_id, title=title, value=value, unit=unit, quote=quote)

    def kb_image_search(query: str, kb_slug: str = "", top: int = 0):
        """按描述在指定库或文件夹找图片，筛选并视觉复核候选，top=0 默认最多返回三项匹配。
        用 kb_select_evidence 选择已读编号，界面会展示图片和来源。只有 image_inputs 为 delivered/already_delivered 才可描述画面，caption_only 仅有图注。无确认匹配时如实说明。
        """
        from .models import KnowledgeBase
        target = kb_slug
        if not target:return "请从当前知识库清单选择来源并明确提供 kb_slug。"
        try:
            target_kb = KnowledgeBase.objects.get(slug=target)
        except KnowledgeBase.DoesNotExist:
            return f"知识库「{target}」不存在。请从当前知识库清单选择来源。"
        if not _dept_allowed(target_kb):
            return f"知识库「{target}」不存在。请从当前知识库清单选择来源。"
        structured = _structured_target(target_kb)
        if structured is not None:
            return _structured_notice(structured)
        if target_kb.is_folder:
            lane_slugs = _child_slugs(target_kb)
        else:
            lane_slugs = [target]
        return _image_search_core(query, target, lane_slugs, llm_cfg,
                                  cite_sink, top if top > 0 else 3, selection=rag_selection)

    def _fetch_doc_context(
        kb_slug: str = "", source: str = "", section: str = "",
        contains: str = "", limit: int = 40, overview: bool = False,
    ) -> str:
        """按文档/章节/关键词列出片段候选目录（不做相似度检索，按文档顺序返回）。

        正常查询返回短预览与candidate_id；用kb_read_chunks读取所选正文，最后kb_select_evidence选引用。

        用途：当用户想要【完整的】某张表/某个清单/导出全部行时，kb_search 的相似度检索
        只返回 top_k 片段，会漏掉同一张表被切到其它块里的行。本工具按 文档名/章节/关键词
        一次性取出全部命中片段，按入库（原文）顺序拼接，便于拼回完整内容。

        与 kb_search 的区别：
        - kb_search：按问题语义检索最相关的少数片段（适合「问某个点」）。
        - kb_fetch_doc：按条件提取全部匹配片段（适合「要完整表格/列表」「导出全部」，
          或 kb_search 返回的表明显不完整时改用它补全）。

        参数:
            kb_slug: 文档库标识（必须是文档库，不能是文件夹）。必须明确提供本次选择的库。
            source: 限定文档文件名（不传则该库下所有文档）。
            section: 限定章节名（切块时按 ## 标题提取；不传则所有章节）。
            contains: 只保留正文含该子串的片段。例如 contains='受力部件' 可抓全一张
                      散落多块的表（即便某些块的 section 元数据缺失也能命中）。
            limit: 最多返回片段数（控制 token 用量，默认 40）。
            overview: 整本手册概览时按章节均衡取证，避免只读取开头或相似度命中。
        """
        from .retriever import fetch_doc as _fetch_doc
        if isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=80:
            return 'limit使用1至80；候选正文需要再用kb_read_chunks选择读取。'
        target = kb_slug
        if not target:return "请从当前知识库清单选择来源并明确提供 kb_slug。"

        from .models import KnowledgeBase
        try:
            target_kb = KnowledgeBase.objects.get(slug=target)
        except KnowledgeBase.DoesNotExist:
            return f"知识库「{target}」不存在。请从当前知识库清单选择来源。"
        if not _dept_allowed(target_kb):
            return f"知识库「{target}」不存在。请从当前知识库清单选择来源。"
        structured = _structured_target(target_kb)
        if structured is not None:
            return _structured_notice(structured)
        if target_kb.is_folder:
            return (f"「{target}」是文件夹，本工具只能提取单个文档库的片段。"
                    "请使用清单中的子库 kb_slug，或用 kb_search 在此文件夹内检索。")

        try:
            coverage = []
            if overview:
                from .keyword_index import get_chunks
                from .manual_overview import select_overview
                from .models import Document, FeedRecord
                results = []
                generated = FeedRecord.objects.filter(
                    kb=target_kb, feed__adapter_spec__ingest_mode='documents',
                ).first()
                from .feeds import _is_managed_feed_document
                for doc in (Document.objects.filter(kb=target_kb, status=Document.Status.COMPLETED)
                            .exclude(row_documents_q())):
                    if source and doc.original_name != source:
                        continue
                    if generated and doc.pk == generated.document_id:
                        # Current cron source has no search chunks, but its
                        # saved Markdown remains available for explicit reading.
                        rows = (_fetch_doc(target, source=doc.original_name, limit=80)
                                if not generated.deleted else [])
                    elif generated and _is_managed_feed_document(doc):
                        # Never revive an old generated version through a
                        # leftover legacy keyword entry.
                        continue
                    else:
                        rows = [dict(row, source=doc.original_name, doc_id=str(doc.pk))
                                for row in get_chunks(target, doc.original_name, document_id=doc.pk)]
                    if not rows:
                        continue
                    selected, headings = select_overview(rows)
                    results.extend(selected)
                    import re as _re
                    original_headings = _re.findall(r'^#{1,6}\s+(.+)$', doc.md_content or '', _re.M)
                    coverage.append(doc.original_name + '：' + ' / '.join(dict.fromkeys(original_headings or headings)))
            else:
                probe = int(bool(llm_cfg.get("wechat_chat")))
                results = _fetch_doc(target, source=source, section=section,
                                     contains=contains, limit=limit + probe)
                if len(results) > limit:
                    report_limit("原文提取")
                    results = results[:limit]
        except Exception as e:
            report_gap("原文", target)
            return f"提取失败（库 {target}）：{e}"
        if not results:
            cond = []
            if source: cond.append(f"文档={source}")
            if section: cond.append(f"章节={section}")
            if contains: cond.append(f"含关键词={contains}")
            return f"在文档库「{target}」中未找到匹配片段（{', '.join(cond) or '无条件'}）。"
        # 溯源标注（页码/行号）+ 证据收集（供核实步）
        try:
            from . import provenance as _prov
            _prov.annotate_results(results)
        except Exception:
            pass
        if not overview:
            return rag_selection.discover(results,[target],query=contains or section,limit=limit)
        from .publication import bind_evidence
        bound = bind_evidence(results, target)
        if len(bound) != len(results):
            return "来源已变化，请重新检索后读取。"
        for item in bound:
            if item not in evidence_sink:
                evidence_sink.append(item)

        # 记录来源出处（与 kb_search 同一 cite_sink 逻辑：按文档去重，合并 highlights）
        import re as _re
        by_doc: dict[str, dict] = {}
        for r, item in zip(results, bound):
            doc_id = item["doc_id"]
            txt = r.get("text") or ""
            clean = _re.sub(r"^【[^】]*】\s*\n?", "", txt)
            clean = _re.sub(r"<[^>]+>", "", clean).strip()
            snippet = _pick_anchor(clean)
            if snippet.lower() in ("rowspan", "colspan", "cellspacing", "cellpadding", "valign"):
                snippet = ""
            chunk_meta = None
            if r.get("chunk_id") and r.get("page_label"):
                chunk_meta = {"chunk_id": r["chunk_id"], "page": r["page_label"],
                              "is_image": False}
            entry = by_doc.get(doc_id)
            if entry is None:
                by_doc[doc_id] = {"doc_id": doc_id, "source": r.get("source", ""),
                                  "highlights": [snippet] if snippet else [],
                                  "best_score": 1.0,
                                  "chunks": [chunk_meta] if chunk_meta else []}
            else:
                if snippet and snippet not in entry["highlights"]:
                    entry["highlights"].append(snippet)
                if chunk_meta and len(entry.get("chunks", [])) < 8:
                    entry["chunks"].append(chunk_meta)
        for entry in by_doc.values():
            existing = next((c for c in cite_sink if c.get("doc_id") == entry["doc_id"]), None)
            if existing is None:
                cite_sink.append({"doc_id": entry["doc_id"], "source": entry["source"],
                                  "highlights": list(entry["highlights"]),
                                  "chunks": [c for c in entry.get("chunks", []) if c]})
            else:
                for h in entry["highlights"]:
                    if h not in existing["highlights"]:
                        existing["highlights"].append(h)
                for ch in entry.get("chunks", []):
                    if ch and ch not in existing.get("chunks", []):
                        existing.setdefault("chunks", []).append(ch)

        blocks = []
        for i, r in enumerate(results, 1):
            src = r.get("source") or "未知来源"
            sec = r.get("section") or ""
            src_full = f"{src}（章节: {sec}）" if sec else src
            if r.get("page_label"):
                src_full += f" · {r['page_label']}"
            rows_txt = _rows_label(r.get("prov_blocks"))
            if rows_txt:
                src_full += f" · {rows_txt}"
            blocks.append(f"[{i}] (来源文档: {src_full})\n{r['text']}")
        cond = []
        if source: cond.append(f"文档={source}")
        if section: cond.append(f"章节={section}")
        if contains: cond.append(f"含关键词={contains}")
        header = (
            f"已从文档库「{target}」按条件取出 {len(results)} 条片段"
            f"（整段提取，非相似度排序；按文档原序拼接，可能含 OCR 噪声）。"
            f"\n筛选: {', '.join(cond) or '全部'}"
        )
        if overview:
            header += ('\n章节索引（仅标题，不能据此推断具体要求）：\n' + '\n'.join(coverage) +
                       '\n这是目录与章节代表片段，不是全文。逐章介绍涵盖内容，不罗列未经核对的数值；'
                       '不得把分别适用于不同对象的上限改写成通用范围。未覆盖章节只列标题并说明未展开。')
        return header + "\n\n" + "\n\n".join(blocks)

    def kb_fetch_doc(kb_slug: str = "", source: str = "", section: str = "",
                     contains: str = "", limit: int = 40) -> str:
        """按已知文档、章节、正文关键词列出候选片段；不按向量相似度排序。

        kb_slug 必须是具体文档库，source 可限定文件名，section 限定章节，contains 限定正文子串。
        limit 为1至80。返回目录与短预览，不返回全文；随后kb_read_chunks选择正文，kb_select_evidence确认引用。
        """
        return _fetch_doc_context(kb_slug,source,section,contains,limit,overview=False)

    from .tracker_query import TrackerQuery
    def publish_tracker(snapshot):
        entry = {'kind': 'tracker', 'kb_slug': snapshot['query']['kb_slug'],
                 'source': snapshot.get('source', '追踪表查询'), 'result_digest': snapshot['result_digest'],
                 'tracker_snapshot': snapshot, 'show_visuals': True}
        for citation in cite_sink:
            if citation.get('kind') == 'tracker' and citation.get('result_digest') == snapshot['result_digest']:
                citation.update(entry)
                return
        cite_sink.append(entry)

    from .models import KnowledgeBase
    tracker_query = TrackerQuery(_dept_allowed, evidence_sink, relationship_scope=relationship_scope,
                                 on_snapshot=publish_tracker,
                                 source_libraries=_readable_libraries(KnowledgeBase.objects.all()))

    def tracker_preview(kb_slug: str = "", offset: int = 0, field_offset: int = 0, subtable: str = "") -> str:
        """查看追踪表字段、数据类型、两条小样例、真实条数和更新时间覆盖范围；尚不清楚结构时使用。

        subtable 传明细子表名称可查看明细列和继承字段。kb_slug 必须指定所选库；文件夹可列出子库表。offset 按 next_offset 翻表，
        field_offset 按 next_field_offset 翻字段。已有结构可复用，不必每轮重查；样例不能用于全量统计。
        """
        if not kb_slug:return '请从当前知识库清单选择来源并明确提供 kb_slug。'
        return tracker_query.call('preview', kb_slug=kb_slug, offset=offset, field_offset=field_offset,
                                  **({'subtable': subtable} if subtable else {}))

    def tracker_analyze(kb_slug: str, mode: Literal['options', 'summary', 'trend'] = 'summary',
                        operation: Literal['count', 'sum', 'avg', 'min', 'max'] = 'count',
                        group: str = '', measure: str = '', date_from: str = '', date_to: str = '',
                        object_field: str = '', object_values: list[str] | None = None,
                        period: Literal['minute', 'hour', 'day', 'week', 'month', 'year'] = 'day',
                        span: int = 1, output: Literal['auto', 'preview', 'excel', 'plot', 'both'] = 'auto',
                        chart_metric: Literal['value', 'change', 'change_pct'] = 'value',
                        chart_type: Literal['auto', 'metric', 'line', 'bar', 'pie', 'combo', 'area', 'scatter', 'doughnut'] = 'auto',
                        feed_id: str = '', query: str = '', filters: list[TrackerFilter] | None = None,
                        subtable: str = '', date_field: str = '') -> str:
        """在完整匹配记录上做汇总、周期比较，生成内联图表或 Excel。options 查看实际字段和对象。
        subtable 传明细子表名称，date_field 可指定业务日期。数值趋势选 measure 和 avg/min/max，按人员、单位过滤，多年可按月或年。
        summary 可按 group 分组，空为总体；operation 除 count 外需要 measure。trend 用 period/span 分桶，object_values 最多选 8 个，chart_metric 可显示变化量或变化率。
        query/filters 语义同 tracker_lookup。date_from/date_to 为 ISO 日期或时间，结束日期包含当天，结束时间不含该时刻。按设计表业务日期或原表记录时间计算，不能混用。
        output=auto 仅无分组 summary 出卡，其余返回预览；plot 画图，excel 下载，both 同时交付。条形图比较分组，折线图看趋势；pie/doughnut 只用于单个非负系列，combo 需多个系列。导出使用 files 的原始 URL。
        """
        from .analysis_exports import agent_analysis
        if not kb_slug:
            return '请明确提供本次选择的 kb_slug。'
        if output == 'auto':
            output = 'plot' if mode == 'summary' and not group else 'preview'
        params = {'kind': mode, 'op': operation, 'group': group, 'measure': measure,
                  'from': date_from, 'to': date_to, 'object_field': object_field,
                  'object_value': object_values or [], 'period': period, 'span': str(span),
                  'chart_metric': chart_metric, 'chart_type': chart_type, 'feed': feed_id, 'analysis_search': query,
                  'analysis_filters': json.dumps(filters or [], ensure_ascii=False)}
        try:
            if subtable or date_field:
                params.update(subtable=subtable, date_field=date_field)
            text = agent_analysis(actor, _dept_allowed, tracker_query, kb_slug, params, output)
        except (TypeError, ValueError, OverflowError) as exc:
            return tracker_query.error(exc, presentation=output != 'preview')
        return text

    def tracker_visualize(kb_slug: str,
                          kind: Literal['progress', 'sparkline', 'heatmap', 'pareto', 'timeline', 'table'],
                          title: str = '', operation: Literal['count', 'sum', 'avg', 'min', 'max'] = 'count',
                          measure: str = '', x_field: str = '', y_field: str = '', label_field: str = '',
                          start_field: str = '', end_field: str = '', group_field: str = '',
                          columns: list[str] | None = None, filters: list[TrackerFilter] | None = None,
                          query: str = '', target: float | None = None, unit: str = '',
                          period: Literal['day', 'month', 'year'] = 'day', limit: int = 100,
                          subtable: str = '') -> str:
        """用真实可见字段在数据库取数并直接显示交互视图。非 count 聚合需要 measure。
        subtable 按明细子表名称查询。progress 对比有依据的正数 target；sparkline 按业务日期 x_field 聚合；heatmap 按 x_field、y_field 分组；pareto 按 x_field 对非负 count/sum 排序。
        timeline 需要实际 label_field、start_field、end_field，可选 group_field；table 选最多 12 列、1–500 行，仅在已载入行内筛选排序。query、filters 同 tracker_lookup。
        """
        from .tracker_visualizations import agent_visualization
        if not kb_slug:
            return tracker_query.error('Please select a knowledge base before creating a visualization.')
        params = dict(kind=kind, title=title, operation=operation, measure=measure,
                      x_field=x_field, y_field=y_field, label_field=label_field,
                      start_field=start_field, end_field=end_field, group_field=group_field,
                      columns=columns, filters=filters, query=query, target=target,
                      unit=unit, period=period, limit=limit)
        try:
            if subtable:
                params['subtable'] = subtable
            text = agent_visualization(actor, _dept_allowed, tracker_query, kb_slug, params)
        except (TypeError, ValueError, OverflowError) as exc:
            return tracker_query.error(exc, presentation=True)
        return text

    def tracker_lookup(query: str = "", kb_slug: str = "", columns: list[str] | None = None,
                       filters: list[TrackerFilter] | None = None, order_by: list[TrackerOrder] | None = None,
                       metrics: list[TrackerMetric] | None = None, group_by: list[TrackerGroup] | None = None,
                       limit: int = 20, offset: int = 0, status: str = "done", cell_chars: int = 800,
                       presentation: Literal['auto', 'text'] = 'auto', card_title: str = '', unit: str = '',
                       card_field: str = '', card_row_id: int | None = None, sheet_id: int | None = None,
                       subtable: str = '') -> str:
        """在指定库的完整匹配记录上查明细或做统计，默认 status=done，sheet_id 省略即使用当前表。仅显式查旧设计时传其 ID。
        subtable 传明细子表名称，不能与 sheet_id 同用。columns 仅选明细列和继承的主表字段。可过滤主表字段及 $parent_id（父记录 ID），$row_id 是明细 ID。
        columns 选最多 12 个可见字段。query 查关键词；filters 最多 12 个 AND 条件，按真实业务日期过滤。order_by 最多 3 项，求最新值按业务日期倒序。$row_id、$updated_at、$status、$document_name 可用于定位。
        metrics 支持 count、distinct_count、sum、avg、min、max，非 count 传 field，可用 as 命名。group_by 最多 3 层，可按日期分日/月/年。数值统计排除非数值；设计表日期/时间的 min/max 可取最早/最晚值。
        一页 1–100 项，继续取数用 next_offset。truncated 的长文本可按行、列缩小范围并调 cell_chars（80–8000）。
        单值用 card_field 指向返回字段或指标别名，必要时用 card_row_id 定位。presentation=text 可先看多列再用 result_id 选卡；用户只要文字时直接用 text。
        """
        if not kb_slug:return '请从当前知识库清单选择来源并明确提供 kb_slug。'
        text = tracker_query.call('lookup', kb_slug=kb_slug, query=query, columns=columns,
            filters=filters, order_by=order_by, metrics=metrics, group_by=group_by, limit=limit, offset=offset,
            status=status, cell_chars=cell_chars, presentation=presentation, card_title=card_title, unit=unit,
            card_field=card_field, card_row_id=card_row_id, presentation_version=2,
            **({'subtable': subtable} if subtable else {}),
            **({'sheet_id': sheet_id} if sheet_id is not None else {}))
        return text

    def tracker_show_value(field: str, row_id: int | None = None, title: str = '', unit: str = '',
                           result_id: str = '', group: dict | None = None) -> str:
        """从 tracker_lookup 已返回的 result_id 选择精确答案，省略则用最近查询。field 为真实字段或指标别名。
        多行用 row_id 定位请求的对象和日期，分组指标将原样 by 值传给 group。可显示数值、状态或时间等简短原文；title 用业务名称，unit 只用来源明确且未重复的单位。
        """
        text = tracker_query.show_value(field=field, row_id=row_id, title=title, unit=unit,
                                        result_id=result_id, group=group)
        return text

    def write_analysis(code: str, filename: str = "analysis.xlsx") -> str:
        """将完整 Python 脚本发送到浏览器 Pyodide。使用已读取的有界数据字面量，沙箱无法读取本地文件。
        支持 pandas、numpy、scipy 和 matplotlib。to_excel/to_csv 的文件名与 filename 一致，无需 openpyxl；matplotlib 标准图直接内联，engenie_metric(title,value,unit='') 显示数值。仅在需要图片文件或特殊图型时 savefig。
        随即调用 check_analysis 并使用返回的 aid，收到成功回执后再报告结果。
        """
        import os as _os

        from . import analysis_runs
        aid = "an" + _os.urandom(4).hex()
        analysis_runs.register(aid)
        return (f"已生成分析脚本 A-{aid}（{filename}），已发往用户浏览器沙箱。"
                f"现在必须调用 check_analysis(aid=\"{aid}\") 等待执行结果。")

    async def check_analysis(aid: str = "") -> str:
        """用 write_analysis 给出的 aid 等待浏览器执行回执。成功才报告输出；收到 traceback 时可修正重试最多两次，超时说明本次未收到结果。
        """
        import asyncio as _aio
        from django.conf import settings as _dj_settings

        from . import analysis_runs
        if not aid:
            return "缺少编号：请传 write_analysis 返回的 A-xxxx。"
        timeout = float(getattr(_dj_settings, "ANALYSIS_REPORT_TIMEOUT", 180))
        res = await _aio.to_thread(analysis_runs.wait, aid, timeout)
        if res is None:
            return ("等待超时：未收到浏览器执行回报（用户可能已离开页面或执行被中断）。"
                    "请向用户说明可刷新页面后重试，不要继续重复生成脚本。")
        if res["ok"]:
            out = (res.get("stdout") or "").strip()
            return "沙箱执行成功 ✓ 文件已生成并交付用户。" + (
                f"\nstdout 摘要：\n{out[:2000]}" if out else "")
        return ("沙箱执行失败 ✗ —— traceback：\n" + (res.get("error") or "（无详情）")
                + "\n请根据报错修复代码后重新调用 write_analysis（同一任务最多重试 2 次）。"
                  "常见错误：KeyError=字典键名与定义处不一致；SyntaxError=字符串引号未配对；"
                  "NameError=变量名拼写不一致。")

    def request_verified_export(filename: str = "verified.csv") -> str:
        """请求导出已核对表格为 CSV。先在最终回答中写一个完整 Markdown 表格。

        只登记导出意图，核对通过后由固定模板生成文件。无需也不接受 Python 代码。
        """
        return "已登记导出请求。请在最终回答给出一个完整表格；仅核对通过后才能生成 CSV。"

    def kb_neighbor_chunk(source: str, anchor: str, direction: str = "both", kb_slug: str = "") -> str:
        """取某个已检索片段在原文中的相邻片段（上一个/下一个 chunk）。

        kb_search 的片段被切断、缺上下文时调用（表格缺行、句子断头、
        承上启下关系不明）：传该片段的来源文档名（命中行「来源文档:」的内容）
        + 从片段正文原样复制的一小段连续文字（anchor），
        返回其在原文中的前后片段。
        direction: prev=上一片段 / next=下一片段 / both=两者（默认）。
        """
        from .models import Document,KnowledgeBase
        from .keyword_index import get_chunks
        if direction not in ('prev','next','both') or not isinstance(anchor,str) or len(anchor.strip())<6:
            return 'direction使用prev/next/both；anchor复制已读正文中至少6个连续字符。'
        if not kb_slug:return '请从当前知识库清单选择来源并明确提供 kb_slug。'
        target = KnowledgeBase.objects.filter(slug=kb_slug).first()
        if target is None or not _dept_allowed(target):
            return '知识库不存在。请从当前知识库清单选择来源。'
        structured = _structured_target(target)
        if structured is not None:
            return _structured_notice(structured)
        scopes = _child_slugs(target) if target.is_folder else [target.slug]
        docs = list(Document.objects.select_related('kb').filter(kb__slug__in=scopes,
            original_name=source, status='completed').exclude(row_documents_q()).only('pk', 'kb__slug', 'original_name')[:2])
        if len(docs)!=1:
            return '来源文档不存在或不唯一，请用准确的文档库kb_slug限定范围。'
        doc = docs[0]
        if Document.objects.filter(kb_id=doc.kb_id, original_name=source, status=Document.Status.DISABLED).exists():
            return '无法可靠区分同名文件的片段，请使用文档目录按编号读取。'
        rows = get_chunks(doc.kb.slug, doc.original_name, document_id=doc.pk)
        norm = lambda text: ''.join((text or '').split())
        index = next((i for i,row in enumerate(rows) if norm(anchor) in norm(row['text'])),None)
        if index is None:
            return '未定位到anchor，请复制已读正文中的连续原文。'
        indexes = {'prev':[index-1],'next':[index+1],'both':[index-1,index+1]}[direction]
        results = [dict(rows[i],doc_id=str(doc.pk),source=doc.original_name,kb_slug=doc.kb.slug)
                   for i in indexes if 0<=i<len(rows)]
        from .provenance import annotate_results
        annotate_results(results)
        return rag_selection.discover(results,[doc.kb.slug],limit=2)

    # The caller supplies the completed transcript; graph runs remain independent.
    from .agent_budget import RetrievalBudget
    if overview and overview_kb_slug:
        from .models import KnowledgeBase
        target = KnowledgeBase.objects.get(slug=overview_kb_slug)
        slugs = []
        if _dept_allowed(target):
            slugs = _child_slugs(target, documents_only=False) if target.is_folder else [target.slug]
        # A folder may contain many manuals; do not silently exceed model
        # context. Ask for a particular document instead of a partial overview.
        overview_context = ('本轮请求手册概览，但当前文件夹有多份资料。先列出可见文档名，请用户指定一本；不要混合生成一本手册的总结。'
                            if len(slugs) > 1 else '')
        preload = [_fetch_doc_context(kb_slug=slug, overview=True) for slug in slugs if len(slugs) == 1
                   if allowed_scope is None or slug in allowed_scope]
        overview_context += ('\n本轮为整本手册概览，以下由后端预取的原文证据已计入出处及核对。'
                          '回答聚焦“手册包含哪些内容”，按主题简要介绍，覆盖前后章节，约500字。'
                          '不要罗列具体设备参数、使用年限、维护频率或厂家地址联系方式；'
                          '这些需要专项问题逐项核对，OCR错位数字不可用于概览。'
                          '只按所列目录与原文介绍主题，不自行展开未获取的条款，禁止用其他手册替代：\n' + '\n'.join(preload))
        if retrieval_state is not None:
            retrieval_state['input_context'] = overview_context
    from .citation_numbers import CitationGuide
    citation_names = dict(_readable_libraries(KnowledgeBase.objects.all()).values_list('slug', 'name'))
    text_only = llm_cfg.get("teams_chat", False) or llm_cfg.get("wechat_chat", False)
    citation_guide = CitationGuide(cite_sink, citation_names)
    if retrieval_state is not None:
        retrieval_state['citation_guide'] = citation_guide
    from .prompt_context import chat_instructions, knowledge_prompt
    system_prompt = chat_instructions(search_scope, enhanced=llm_cfg.get("qa_enhance", False), text_only=text_only,
                                      memory=llm_cfg.get("teams_memory"), wechat=llm_cfg.get("wechat_chat", False))
    if llm_cfg.get("wechat_chat"):
        system_prompt += (
            f"\n日常查询使用默认候选数。用户要求全面核对多份资料时，可将 kb_search 的 k 提高到 {search_cap}，"
            "按来源分批读取原文。若候选达到上限，按文档或子库补查。未核对全部资料时，说明覆盖范围，避免声称已经查全。"
            "追问中的序号、代词按上轮已展示的顺序和来源理解。核对具体事实时重新读取对应原文。"
            "limit_reached 仅说明本次结果数达到请求数量，不代表阅读或模型预算用完。"
        )
    catalog = ""
    first_tracker = ""
    if record_scope:
        from .chat_scope import record_tools
        tools = record_tools(search_scope, actor, tracker_query, rag_selection, _document_allowed)
        tools.extend([kb_read_chunks, kb_select_evidence, tracker_show_value])
    else:
        tools = [kb_relationships, kb_search, kb_read_chunks, kb_select_evidence, kb_show_value,
                 kb_image_search, kb_fetch_doc, kb_neighbor_chunk, tracker_preview, tracker_lookup,
                 tracker_show_value, tracker_analyze, tracker_visualize]
        if text_only:
            tools = [fn for fn in tools if fn not in (kb_show_value, tracker_show_value, tracker_visualize)]
        else:
            if not llm_cfg.get("qa_enhance"):
                tools.extend([write_analysis, check_analysis])
            tools.append(request_verified_export)
        if dept_scoped:
            system_prompt += "\n可用部门范围（JSON）\n" + json.dumps(dept_allowed, ensure_ascii=False)
        from .tracker_prompt import SelectedTrackerHeaders
        library_scope = _readable_libraries(KnowledgeBase.objects.all())
        archive_enabled = library_scope.filter(archive_policy__isnull=False).exists()
        if archive_enabled:
            from .archive_tools import lookup_tool as archive_lookup_tool
            tools.append(archive_lookup_tool(library_scope, _document_allowed, rag_selection))
            system_prompt += (
                "\n手册库可用 archive_lookup 按已归档项目和资料类型查预读取值。结果为 AI 摘录，"
                "需核对原文和适用范围，不据此作验收判断。needs_selection 为真时须另选来源。"
            )
        if archive_enabled or library_scope.filter(purpose="drawings").exists():
            from .drawing_catalog import lookup_tool
            from .drawing_tools import direct_tools
            tools.append(lookup_tool(library_scope, _child_slugs, _document_allowed, rag_selection))
            drawing_tools = direct_tools(library_scope, _child_slugs, _document_allowed, rag_selection,
                                         (search_scope or {}).get("kb") or (overview_kb_slug if overview else ""))
            tools.extend(tool for tool in drawing_tools if not text_only or tool.__name__ != 'drawing_views')
            if not text_only:
                system_prompt += (
                    "\n用户要看、展示或获取工程图纸的视图图片（含剖面、详图、无标签视图）时，优先用 drawing_views。"
                    "可沿用上文图号或 sheet_id。只展示所问视图，找不到时按 available_views 的序号重查。"
                    "选定后由聊天自动展示可用图片，简短说明并引用图页，不拼接图片链接，不声称已目视核对。"
                    "只问参数、BOM 或列举视图名称时不展示图片。"
                )
            system_prompt += (
                "\n工程图纸有完整编号时直接用 drawing_info 查图框、材料、涂层、上下级装配，"
                "用 fields 仅指定提问涉及的字段，如 material、finish、next_assembly、final_assembly。"
                "同一来源的同一图页共用一个 [N]，连续信息或整张 BOM 在段末或表题标注一次即可，"
                "避免逐项逐行重复标注。不同图页、版本或来源分别引用。"
                "用 drawing_bom 查物料清单、项号、零件、数量。drawing_sheets 查页次、缺页和重复来源，"
                "drawing_revisions 查收录版本和修订表，drawing_compare 比较同图号两版字段。"
                "使用 versions 中的分版汇总，partial_read 时仅代表本批图页，检查 next_sheet_offset 和 next_offset。"
                "缺页只代表当前可见范围未收录，冲突值并列标明来源。修订表不代表已有该版本原件。"
                "上述工具直接返回已读取的结构化数据和来源，"
                "needs_selection=false 时已选定依据，直接回答。true 时再用 kb_select_evidence 选择采用的已读编号。"
                "图纸识别后立即可用，reviewed 仅记录历史人工复核，不要求用户确认。"
                "assembly_status 为 blank 表示原栏空白，uncertain 或 conflict 标明不确定或冲突，不猜测编号。"
                "保留前导零。分清不同版本、图页和副本，不把重复明细相加。明细分页未读完时说明范围。"
                "模糊检索、反查装配可用 drawing_lookup。"
                "核对图号、版本、页码、原图及引用。区分供应商编号、组件和总成，不要推测未列出的技术参数。"
                "直接回答图纸和 BOM 查询。识别结果不能证明放行、适用性、安全性或检验结论。"
            )
        if llm_cfg.get("wechat_chat"):
            mailboxes = library_scope.filter(is_folder=True, sharepoint_source__provider="outlook")
            if mailboxes.exists():
                from .outlook_search import day_tool
                tools.append(day_tool(mailboxes, _document_allowed, _child_slugs, rag_selection))
                system_prompt += (
                    "\n按日查询 Outlook 邮件（例如今天有什么邮件）优先用 outlook_day，今天留空日期。"
                    "用 synced_messages 核对已同步的邮件数，按 next_offset 翻页。"
                    "若只问某封邮件的内容，按上轮来源定位，必要时再用 kb_fetch_doc 补读。"
                    "要求查看原文时先读取并选定唯一对应的邮件来源，由系统直接显示正文。"
                    "不得根据模板、记忆或其他邮件补写收件人、联系人、署名和引文。缺失字段说明未提供。"
                )
        headers = SelectedTrackerHeaders(library_scope)
        selected_slug = (search_scope or {}).get("kb") or (overview_kb_slug if overview else "")
        catalog = knowledge_prompt(library_scope, _structured_target, catalog_question,
                                   row_scopes=spreadsheet_scopes()[0], selected_slug=selected_slug, headers=headers)
        if not overview and not has_attachments:
            first_tracker = headers.first_tracker
    from .outline_tools import outline_tools
    if not (record_scope and search_scope.get("report_number")):
        tools.extend(outline_tools(_document_allowed, rag_selection, allowed_document=allowed_document,
                                   record_id=search_scope["row"] if record_scope else None))
        system_prompt += "\n查修订版、适用范围、附录或跨页表格，用 kb_document_outline 和 kb_section_passages 定位原文。"
    if not record_scope:
        # Keep tool names, schemas and results intact. Add headers only after the
        # user or the agent actually selects an authorized library this turn.
        selecting_tools = {"kb_search", "kb_image_search", "kb_fetch_doc", "kb_neighbor_chunk",
                           "kb_document_outline", "kb_section_passages", "tracker_lookup",
                           "tracker_analyze", "tracker_visualize"}
        tools = [headers.on_tool(fn) if fn.__name__ in selecting_tools else fn for fn in tools]
    if memory_tools and actor is not None:
        from .memory_tools import MEMORY_INSTRUCTIONS, MEMORY_READ_INSTRUCTIONS
        if any(t.name == "search_personal_memory" for t in memory_tools):
            system_prompt += MEMORY_READ_INSTRUCTIONS   # it speaks of a search that only the reader can run
        if any(t.name == "save_personal_memory" for t in memory_tools):
            system_prompt += MEMORY_INSTRUCTIONS
        tools.extend(memory_tools)
    if not text_only and actor is not None and not record_scope and retrieval_state is not None and access.can_use_kbs(actor):
        from .chat_automation import proposal_tool
        tools.append(proposal_tool(retrieval_state))
        system_prompt += "\n用户明确要求创建自动采集、投递提醒或跨库追踪表时调用 propose_automation。采集后再提醒选 collect_deliver。仅提供入口，需用户预览并确认。"
    system_prompt += catalog
    if actor is not None:
        system_prompt += personal_context
    return create_agent(
        middleware=[citation_guide, RetrievalBudget(selection=rag_selection, first_tracker=first_tracker,
                                                     answer_retry=answer_retry)],
        model=_get_llm(llm_cfg),
        tools=tools,
        system_prompt=system_prompt,
        checkpointer=checkpointer,
        name="engenie",
    )


class _SourceChanged(Exception):
    """A document disappeared after a tool selected it and before publication."""


async def run_agent_stream(
    message: str, thread_id: str, kb_slug: str, config: dict | None = None,
) -> AsyncGenerator[tuple[str, dict], None]:
    """运行 Agent 并以 SSE 事件流形式产出。

    config: 已在同步上下文解析好的配置 {"llm": {...}, "top_k": int}。
    若为 None，则回退到同步读取（仅适用于同步调用场景）。
    """
    try:
        if config is None:
            cfg = llm_settings()
            top_k = retrieval_settings()["top_k"]
            department = ""
        else:
            cfg = config["llm"]
            top_k = config["top_k"]
            department = config.get("department") or ""
        # Replay the last completed transcript explicitly. Failed graph runs are
        # never resumed, while successful tool results keep their original order.
        checkpointer = None
        context = (config or {}).get('conversation_context') or {}
        from .history import field_visibility_scope, field_visibility_current
        field_scope = await sync_to_async(field_visibility_scope)((config or {}).get('user_id'))
        history_allowed = not context or field_visibility_current(context, None, scope=field_scope)
        from .personal_memory import previous_teaching, refs_current
        from .prompt_context import memory_context, memory_prompt
        user_id = (config or {}).get('user_id')
        if history_allowed and context.get('personal_memory_refs'):
            history_allowed = await sync_to_async(refs_current)(user_id, context['personal_memory_refs'])
        if not history_allowed:
            context = {}
        from copy import deepcopy
        from langchain_core.messages import AIMessage, HumanMessage, convert_to_messages, messages_from_dict, messages_to_dict
        history_messages = (messages_from_dict(context['messages']) if context.get('messages')
                            else convert_to_messages((config or {}).get('published_history', []) if history_allowed else []))
        from .history import remove_legacy_kb_defaults, remove_retired_chat_tools
        history_messages = remove_retired_chat_tools(remove_legacy_kb_defaults(history_messages))
        from . import chat_delivery, chat_intent
        collection_request = chat_intent.candidate(config, context)
        delivery_request = chat_delivery.request_context(config, history_messages)
        delivery_usage = {}
        if collection_request or delivery_request:
            yield SSE_STEP, {"stage": "query_plan", "status": "start"}
            receipt = await chat_intent.reply(config, context, delivery_usage) if collection_request else None
            if config.get("classified_delivery"):
                delivery_request = chat_delivery.request_context(config, history_messages)
            if not receipt and delivery_request and not config.get("classified_qa"):
                receipt = await chat_delivery.reply(config, delivery_request, delivery_usage)
            yield SSE_STEP, {"stage": "query_plan", "status": "done" if receipt else "skip",
                             "detail": "自动任务" if receipt else "继续问答"}
            if receipt:
                transcript = history_messages + [HumanMessage(content=message), AIMessage(content=receipt)]
                config["next_context"] = {**context, "version": 1, "messages": messages_to_dict(transcript),
                                          "field_visibility": field_scope}
                if config.get("inline_card") or config.get("inline_question"):
                    config["next_context"]["collection_answer"] = config["answer_id"]
                elif not config.get("keep_collection"):
                    config["next_context"].pop("collection_answer", None)
                # Receipts are built by the task services and have no RAG citations.
                if cfg.get("qa_enhance"):
                    yield SSE_VERIFY, {"ok": True, "issues": []}
                yield SSE_TOKEN, {"text": receipt}
                yield SSE_CITATIONS, {"citations": [], "replace": True}
                inp, out = delivery_usage.get("input_tokens", 0), delivery_usage.get("output_tokens", 0)
                yield SSE_USAGE, {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out,
                                  "max_input_tokens": delivery_usage.get("max_input_tokens", inp),
                                  "max_output_tokens": delivery_usage.get("max_output_tokens", out)}
                return
        recent_notes = context.get('recent_personal_memories', []) + (config or {}).get('recent_memory_ids', [])
        from .memory_address import declines_storage
        memory_tools = ()
        personal, memory_complete, memory_total = [], False, 0
        previous_teaching_ids = set()
        # A chat other people can read on the bot channel gets no memory tools at all. A channel that keeps no
        # copy of its messages (Teams or WeChat) names its turn by memory_external instead of a stored message.
        using_memory = bool(user_id and (config or {}).get('use_personal_memory'))
        stored_turn = bool(config and config.get('conversation_id') and config.get('user_message_id'))
        if using_memory and stored_turn:
            previous = await sync_to_async(previous_teaching)(user_id, config['conversation_id'], config['user_message_id'])
            previous_teaching_ids = {note['entry_id'] for note in previous}
            recent_notes.extend(previous_teaching_ids)
        if using_memory:
            personal, memory_complete, memory_total = await sync_to_async(memory_context)(user_id, message, recent_notes)
        if using_memory and (stored_turn or (config or {}).get('memory_external')):
            from .memory_tools import make_memory_tools
            typed = config.get('memory_input') or ''
            read, write = make_memory_tools(user_id, config.get('conversation_id'), config.get('user_message_id'), typed, personal,
                                             catalog_complete=memory_complete,
                                             external=bool((config or {}).get('memory_external')))
            memory_tools = (read, write) if typed and not declines_storage(typed) else (read,)
        if not cfg.get('vision'):
            history_messages = _text_only_tool_history(history_messages)
        from .manual_overview import is_manual_overview
        overview_target=(config or {}).get('overview_kb_slug') or kb_slug
        overview = bool(overview_target) and is_manual_overview(message) and not history_messages
        # First-turn manual overviews still verify their chapter evidence.
        enhance = bool(cfg.get("qa_enhance")) or overview
        # 最终选定的来源快照；引用事件替换旧快照，不累积未采用的候选。
        citations: list[dict] = deepcopy(context.get('citations', []))
        for citation in citations:
            citation['show_visuals'] = False  # Retained for follow-up facts and access checks.
        # 本轮检索证据累积器（带页码的命中片段；答案核实步对照用）
        evidence: list[dict] = deepcopy(context.get('evidence', []))
        retrieval_state: dict = {}
        from .citation_numbers import annotate_citations, citation_marker_issues, numbered_evidence
        async def check_document_access():
            from .publication import documents_readable
            ids = {str(row['doc_id']) for row in citations if row.get('doc_id')}
            if ids and not await sync_to_async(documents_readable)(ids, user_id):
                raise _SourceChanged('文档来源或权限已变化，请重新检索。')

        async def public_citations():
            await check_document_access()
            for citation in citations:
                citation.setdefault('show_visuals', True)
            guide = retrieval_state.get('citation_guide')
            return list(annotate_citations(citations,
                registry=guide.registry if guide else None, kb_names=guide.kb_names if guide else None))
        # 本轮 token 用量累计（每次 LLM 调用的 usage_metadata 相加）
        usage_in = delivery_usage.get("input_tokens", 0)
        usage_out = delivery_usage.get("output_tokens", 0)
        # 本轮单次 LLM 调用的最大 input/output token（用于估测模型所需上下文窗口）
        max_in = delivery_usage.get("max_input_tokens", usage_in)
        max_out = delivery_usage.get("max_output_tokens", usage_out)

        # ---- 管线增强 · 问题规划（query_plan）----
        # 改写/拆解问题注入 agent 输入；闲聊或规划失败 → 跳过，不影响主流程
        agent_input = message
        if enhance and not overview and not history_messages and not (config or {}).get('attachment_ids'):
            yield SSE_STEP, {"stage": "query_plan", "status": "start"}
            from .qa_steps import plan_query
            plan_text, p_usage = await plan_query(cfg, message, history=(config or {}).get("published_history", []) if history_allowed else [])
            usage_in += p_usage["input_tokens"]
            usage_out += p_usage["output_tokens"]
            max_in = max(max_in, p_usage["input_tokens"])
            max_out = max(max_out, p_usage["output_tokens"])
            if plan_text:
                agent_input = (f"【问题理解与检索规划（仅供查找资料，不扩大回答范围）】\n{plan_text}\n\n"
                               f"【用户问题】\n{message}")
                yield SSE_STEP, {"stage": "query_plan", "status": "done",
                                 "detail": "问题规划完成"}
            else:
                yield SSE_STEP, {"stage": "query_plan", "status": "skip",
                                 "detail": "无需规划（闲聊）或规划不可用"}

        # Set by the stream below when a reply is a serialized tool call that nobody has seen;
        # the agent's model middleware then asks for that reply once more.
        answer_retry: dict = {}
        agent = await sync_to_async(_build_agent)(overview_target if overview else "", thread_id, cfg, top_k, checkpointer,
                             citations=citations, department=department,
                             evidence=evidence, allowed_kb_slugs=(config or {}).get("allowed_kb_slugs"),
                             overview=overview,retrieval_state=retrieval_state,
                             relationship_conversation_id=(config or {}).get('conversation_id'),
                             relationship_user_id=(config or {}).get('user_id'),
                             conversation_context=context, memory_tools=memory_tools, search_scope=(config or {}).get("search_scope"),
                             catalog_question=(config or {}).get("question") or message,
                             has_attachments=bool((config or {}).get("attachment_ids")),
                             answer_retry=answer_retry,
                             personal_context=(memory_prompt(personal, memory_complete, memory_total, previous_teaching_ids)
                                               if user_id and (config or {}).get('use_personal_memory') else ""))
        if retrieval_state.get('input_context'):
            # Keep overview material in its original turn, rather than changing
            # the system prefix or prefetching it again on every follow-up.
            agent_input += '\n\n' + retrieval_state['input_context']
        attachment_ids = (config or {}).get('attachment_ids') or []
        current_message = HumanMessage(content=agent_input, additional_kwargs=(
            {'chat_attachment_ids': attachment_ids} if attachment_ids else {}))
        from .chat_attachments import hydrate_messages, evidence_for_attachments, compact_messages
        input_messages = await sync_to_async(hydrate_messages)(
            history_messages + [current_message], user_id=(config or {}).get('user_id'),
            conversation_id=(config or {}).get('conversation_id'), vision=bool(cfg.get('vision')))
        all_attachment_ids = list(dict.fromkeys(
            str(identity) for item in input_messages if isinstance(item, HumanMessage)
            for identity in item.additional_kwargs.get('chat_attachment_ids', [])))
        if all_attachment_ids:
            snapshots = await sync_to_async(evidence_for_attachments)(
                all_attachment_ids, user_id=(config or {}).get('user_id'),
                conversation_id=(config or {}).get('conversation_id'))
            known = {item.get('attachment_id') for item in evidence if item.get('kind') == 'chat_attachment'}
            evidence.extend(item for item in snapshots if item['attachment_id'] not in known)
        completed_messages = None
        # Leave enough graph steps for the retrieval allowance and final selection.
        from .agent_budget import GRAPH_RECURSION_LIMIT
        thread_config = {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": GRAPH_RECURSION_LIMIT,
        }

        from .answer_text import TOOL_CALL_TEXT, AnswerText, ToolCallText
        public_text = AnswerText()
        pending_reasoning: list[str] = []
        emitted_reasoning = False
        # run_id -> {"code":..., "filename":...}，捕获 write_analysis 工具的入参
        pending_code: dict[str, dict] = {}
        export_filename = None
        # 完整回答文本（核实步用）与管线阶段翻转标记
        full_text: list[str] = []
        final_complete = False
        search_step_on = False
        answer_step_on = False
        private_runs: set[str] = set()
        announced_memories = set()
        memory_review = False
        superseded_memory_refs = {}
        # A reply that was a serialized tool call is dropped here and asked for again by the
        # model middleware. The turn fails only when no later reply brings the answer.
        discarded_runs: set[str] = set()
        discarded_final = False
        shown_in_call = False
        call_text_start = 0

        async for event in agent.astream_events(
            {"messages": input_messages},
            config=thread_config,
            version="v2",
        ):
            etype = event.get("event")
            data = event.get("data", {})
            run_id = event.get("run_id", "")
            name = event.get("name", "")

            # A provider may omit ancestry or tags on individual chunks. Track
            # private calls by run ID so parallel reviews cannot reset the answer.
            if etype in ("on_chat_model_start", "on_chat_model_stream", "on_chat_model_end"):
                private_model = (run_id in private_runs or TAG_NOSTREAM in (event.get("tags") or ())
                                 or (event.get("metadata") or {}).get("langgraph_node") == "tools"
                                 or any(parent in private_runs for parent in event.get("parent_ids") or ()))
                if private_model:
                    if run_id:
                        private_runs.add(run_id)
                    if etype != "on_chat_model_end":
                        continue

            if etype == 'on_chain_end' and not event.get('parent_ids'):
                result = data.get('output')
                if isinstance(result, dict) and isinstance(result.get('messages'), list):
                    completed_messages = result['messages']

            if etype == "on_chat_model_start":
                public_text = AnswerText()
                pending_reasoning = []
                shown_in_call = False
                call_text_start = len(full_text)

            elif etype == "on_chat_model_stream":
                chunk = data.get("chunk")
                if chunk:
                    content = getattr(chunk, "content", None)
                    if isinstance(content, str) and content:
                        if run_id in discarded_runs:
                            continue
                        pending_reasoning.append(content)
                        selection_pending = retrieval_state.get('used') and not retrieval_state.get('finalized')
                        if not enhance and not selection_pending and len(pending_reasoning)==1:
                            image_evidence=[item for item in evidence if item.get('kind') in ('image', 'chat_attachment')]
                            if image_evidence:
                                from .publication import validate_sources
                                if not await sync_to_async(validate_sources)(image_evidence,(config or {}).get('user_id')):
                                    raise _SourceChanged('图片来源权限或文件已变化，请重新检索。')
                        if not enhance and not selection_pending and len(pending_reasoning) == 1 and citations:
                            # Publish source identity with visible text so an interrupted
                            # answer keeps its access checks when reopened.
                            yield SSE_CITATIONS, {"citations": await public_citations(),"replace":True}
                        if not enhance and not selection_pending:
                            full_text.append(content)
                        if not answer_step_on:
                            answer_step_on = True
                            if search_step_on:
                                yield SSE_STEP, {"stage": "hybrid_search", "status": "done"}
                            yield SSE_STEP, {"stage": "answer_generation", "status": "start"}
                        if not selection_pending:
                            try:
                                ready = public_text.feed(content)
                            except ToolCallText:
                                # None of this reply reached the user, so it is dropped and the model is asked
                                # once more. Text already shown cannot be taken back: that fails as before.
                                if shown_in_call:
                                    raise
                                discarded_runs.add(run_id)
                                del full_text[call_text_start:]
                                answer_retry['discard'] = True
                                continue
                            if ready:
                                if not enhance:
                                    shown_in_call = True
                                    # AnswerText releases paragraphs. Access can change while the
                                    # model is streaming or while the client consumes earlier events.
                                    await check_document_access()
                                    yield SSE_TOKEN, {"text": ready}

            elif etype == "on_chat_model_end":
                output = data.get("output")
                # 累计本轮 LLM token 用量（每次模型调用的 usage_metadata）
                um = getattr(output, "usage_metadata", None) or {}
                call_in = int(um.get("input_tokens") or 0)
                call_out = int(um.get("output_tokens") or 0)
                usage_in += call_in
                usage_out += call_out
                if call_in > max_in:
                    max_in = call_in
                if call_out > max_out:
                    max_out = call_out
                if private_model:
                    continue
                if run_id in discarded_runs:
                    # Its text was a serialized tool call. The middleware asks once more; the turn
                    # fails only when no later reply brings the answer.
                    discarded_final = not (getattr(output, "tool_calls", None) or [])
                    pending_reasoning = []
                    continue
                tool_calls = getattr(output, "tool_calls", None) or []
                if not tool_calls and retrieval_state.get('used') and not retrieval_state.get('finalized'):
                    # Middleware may retry this premature final response once.
                    # Never publish the draft, and wait for the actual graph end.
                    continue
                finish_reason = (getattr(output, "response_metadata", None) or {}).get("finish_reason")
                final_complete = not tool_calls and finish_reason not in ('length', 'content_filter')
                if not tool_calls:
                    discarded_final = False
                if finish_reason in ("length", "content_filter"):
                    if enhance:
                        yield SSE_VERIFY, {"ok": False, "issues": ["输出截断，未发布草稿。"]}
                    yield SSE_ERROR, {"message": "模型输出被截断，回答未完成；已显示的内容不能作为完整表格。请缩小范围后重试。", "code": "incomplete_output"}
                    return
                if not enhance and not tool_calls:
                    ready = public_text.feed('', final=True)
                    if ready:
                        await check_document_access()
                        yield SSE_TOKEN, {"text": ready}
                if enhance:
                    full_text = [] if tool_calls else [getattr(output, "content", "") or "" ]
                    final_complete = not tool_calls and (getattr(output, "response_metadata", None) or {}).get("finish_reason") not in ("length", "content_filter")
                if tool_calls and not emitted_reasoning and not enhance:
                    emitted_reasoning = True
                    reason = _reason_from_tool_calls(tool_calls)
                    if pending_reasoning and not (retrieval_state.get('used') and not retrieval_state.get('finalized')):
                        preface = "".join(pending_reasoning).strip()
                        if preface:
                            reason = preface + ("\n\n" + reason if reason else "")
                    if reason:
                        await check_document_access()
                        yield SSE_REASONING, {"text": reason}
                pending_reasoning = []
                emitted_reasoning = False

            elif etype == "on_tool_start":
                if run_id:
                    private_runs.add(run_id)
                if name == "request_verified_export" and not enhance:
                    # Verification is explicit for verified exports. A graph
                    # lookup is an optional source tool and does not change modes.
                    enhance = True
                    cfg = dict(cfg, qa_enhance=True)
                    full_text = []
                    public_text = AnswerText()
                if not search_step_on and name not in ("search_personal_memory", "save_personal_memory"):
                    search_step_on = True
                    yield SSE_STEP, {"stage": "hybrid_search", "status": "start"}
                if enhance and name == "request_verified_export":
                    export_args = data.get("input") or {}
                    export_filename = export_args.get("filename", "verified.csv") if isinstance(export_args, dict) else "verified.csv"
                # 捕获 write_analysis 的入参，供 on_tool_end 发出 code_run
                if name == "write_analysis":
                    serial = data.get("serializable_input") or {}
                    args = serial.get("args") or data.get("input") or {}
                    if isinstance(args, str):
                        try:
                            import json as _json
                            args = _json.loads(args)
                        except Exception:
                            args = {}
                    pending_code[run_id] = {
                        "code": args.get("code", ""),
                        "filename": args.get("filename", "analysis.xlsx"),
                    }
                yield SSE_TOOL_START, {
                    "tool": name,
                    "label": _tool_label(name),
                    "run_id": run_id,
                }

            elif etype == "on_tool_end":
                output = data.get("output")
                tool_status = "done"
                if name in ("search_personal_memory", "save_personal_memory") and memory_tools:
                    artifact = getattr(output, "artifact", None)
                    if artifact is None:
                        tool_status = "error"
                    else:
                        memory_review |= bool(artifact.get("memory_review"))
                        saved = artifact.get("kind") == "personal_memory" and name == "save_personal_memory"
                        maintenance = artifact.get("kind") == "memory_maintenance"
                        if maintenance:
                            invalidated = artifact["invalidated"]
                            superseded_memory_refs.update(invalidated)
                            personal = [item for item in personal if item['entry_id'] not in invalidated]
                            for identity in invalidated:
                                config.get('written_memory_refs', {}).pop(identity, None)
                            matches = [artifact["kept"]] if artifact["kept"] else []
                        else:
                            matches = [artifact] if saved else artifact.get("memory_matches", [])
                        for note in reversed(matches):
                            if superseded_memory_refs.get(note['entry_id']) == note['revision']:
                                continue
                            for item in personal:
                                if item['entry_id'] == note['entry_id'] and item['revision'] != note['revision']:
                                    superseded_memory_refs[item['entry_id']] = item['revision']
                            personal = [note, *(item for item in personal if item['entry_id'] != note['entry_id'])]
                        if saved and artifact['revision'] not in announced_memories:
                            announced_memories.add(artifact['revision'])
                            config.setdefault('written_memory_refs', {})[artifact['entry_id']] = artifact['revision']
                            prefix = "Saved to your personal memory" if config.get('memory_english') else "已记入你的个人记忆"
                            yield SSE_TOKEN, {"text": f"{prefix}\n\n{artifact['text']}\n\n", "memory_receipt": True}
                        if maintenance:
                            from .memory_tools import maintenance_receipt
                            config['memory_maintained'] = True
                            if kept := artifact["kept"]:
                                config.setdefault('written_memory_refs', {})[kept['entry_id']] = kept['revision']
                            yield SSE_TOKEN, {"text": maintenance_receipt(artifact, config.get('memory_english')) + "\n\n",
                                              "memory_receipt": True}
                if name in ('kb_read_chunks', 'kb_select_evidence', 'kb_show_value', 'tracker_show_value',
                            'drawing_info', 'drawing_bom', 'drawing_sheets', 'drawing_views', 'drawing_revisions', 'drawing_compare', 'archive_lookup'):
                    yield SSE_CITATIONS, {'citations':await public_citations(),'replace':True}
                # write_analysis 结束 → 发出 code_run，前端在 Pyodide 沙箱执行
                if name == "write_analysis" and run_id in pending_code:
                    pc = pending_code.pop(run_id)
                    if pc.get("code") and not enhance:
                        # 从工具返回文本解析执行编号 A-xxxx，随 code_run 发给前端回传用
                        import re as _re_aid
                        m_aid = _re_aid.search(r"A-(an[0-9a-f]{8})", str(output or ""))
                        yield SSE_CODE_RUN, {
                            "code": pc["code"],
                            "filename": pc["filename"],
                            "aid": m_aid.group(1) if m_aid else "",
                        }
                timing = retrieval_state.get("search_timings", {}).pop(str(run_id), None) if name == "kb_search" else None
                yield SSE_TOOL_END, {
                    "tool": name,
                    "run_id": run_id,
                    "status": tool_status,
                    **({"search_timing": timing, "seconds": timing["total_ms"] / 1000} if timing else {}),
                    "output_preview": "" if enhance or name in ("kb_image_search", "search_personal_memory", "save_personal_memory") else _preview(output),
                }

        if discarded_final:
            # Asked once more and still a serialized tool call, or nothing could ask again.
            raise ToolCallText(TOOL_CALL_TEXT)

        if retrieval_state.get('used') and not retrieval_state.get('finalized'):
            yield SSE_CITATIONS, {'citations':await public_citations(),'replace':True}
            yield SSE_ERROR, {'message':'尚未选择已读原文依据，未发布回答；候选预览不能代替原文。',
                             'code':'evidence_not_selected'}
            return

        # 生成阶段收尾（无 token 输出的异常路径不补 done）
        if answer_step_on:
            yield SSE_STEP, {"stage": "answer_generation", "status": "done"}

        # Enhanced answers are private drafts until verification AND source checks pass.
        if enhance:
            from .qa_steps import personal_verifier_context, verify_answer
            from .publication import validate_sources
            answer_text = "".join(t for t in full_text if isinstance(t, str)).strip()
            await public_citations()
            marker_issues = citation_marker_issues(answer_text, citations)
            sources_to_verify = evidence + personal
            verifier_evidence = numbered_evidence(evidence, citations) + personal_verifier_context(evidence, personal)
            AnswerText().feed(answer_text, final=True)
            yield SSE_STEP, {"stage": "answer_verification", "status": "start"}
            verdict = None
            source_ok = await sync_to_async(validate_sources)(sources_to_verify, user_id)
            if final_complete and source_ok and answer_text and not marker_issues:
                if any(item.get('kind') == 'chat_attachment' for item in evidence):
                    verdict, v_usage = await verify_answer(cfg, message, answer_text, verifier_evidence,
                                                         user_id=(config or {}).get('user_id'))
                else:
                    verdict, v_usage = await verify_answer(cfg, message, answer_text, verifier_evidence)
                usage_in += v_usage["input_tokens"]
                usage_out += v_usage["output_tokens"]
                max_in = max(max_in, v_usage["input_tokens"])
                max_out = max(max_out, v_usage["output_tokens"])
            source_ok = source_ok and await sync_to_async(validate_sources)(sources_to_verify, user_id)
            ok = source_ok and verdict is not None and verdict.get("verdict") == "pass"
            if overview and source_ok and not ok:
                # A rejected semantic draft is never published. A useful,
                # deterministic chapter inventory can still be sourced exactly
                # from the currently visible manual, without model inference.
                from .manual_overview import outline_answer
                fallback = await sync_to_async(outline_answer)(evidence)
                if fallback:
                    answer_text = fallback
                    ok = True
            yield SSE_STEP, {"stage": "answer_verification", "status": "done", "ok": ok}
            # Never return verifier prose: it may repeat the rejected parameter.
            yield SSE_VERIFY, {"ok": ok, "issues": [] if ok else ["证据不足、来源已变化或核对未通过，未发布草稿。"]}
            if ok:
                # SSE progress events yield control; recheck immediately before text release.
                source_ok = await sync_to_async(validate_sources)(sources_to_verify, user_id)
                ok = source_ok
                if not ok:
                    yield SSE_VERIFY, {"ok": False, "issues": ["来源权限或内容已变化，请重新检索。"]}
            if ok:
                for citation in citations:
                    if citation.get("kind") == "graph":
                        continue
                    source = next((ev for ev in evidence if ev.get("doc_id")
                                   and ev.get("doc_id") == citation.get("doc_id")), None)
                    if source:
                        citation["document_digest"] = source["document_digest"]
                yield SSE_TOKEN, {"text": answer_text}
                if export_filename:
                    from .publication import verified_table_export
                    export = verified_table_export(answer_text, str(export_filename))
                    if export and await sync_to_async(validate_sources)(evidence, (config or {}).get("user_id")):
                        yield SSE_CODE_RUN, export
            if not source_ok:
                citations.clear()

        if config is not None and final_complete and (not enhance or ok):
            published_answer = answer_text if enhance else ''.join(full_text).strip()
            transcript = completed_messages or input_messages + [AIMessage(content=published_answer)]
            transcript = [item for item in transcript if not item.additional_kwargs.get('engenie_personal_memory')]
            if enhance and transcript and isinstance(transcript[-1], AIMessage):
                transcript[-1] = transcript[-1].model_copy(update={'content': published_answer})
            session = retrieval_state.get('session')
            config['next_context'] = {
                'version': 1, 'messages': messages_to_dict(compact_messages(transcript)),
                'rag': session.snapshot() if session else context.get('rag', {}),
                'evidence': evidence, 'citations': citations, 'field_visibility': field_scope,
            }
            refs = dict(context.get('personal_memory_refs', {}))
            latest_refs = {item['entry_id']: item['revision'] for item in personal}
            superseded_memory_refs.update({key: refs[key] for key, revision in latest_refs.items()
                                          if key in refs and refs[key] != revision})
            if superseded_memory_refs or memory_review:
                # Rebuild the next prompt without old values, the full catalog or raw teaching turns.
                config['next_context'] = {'field_visibility': field_scope}
                config['superseded_memory_refs'] = superseded_memory_refs
                refs = {}
            refs.update(latest_refs)
            if refs:
                config['next_context']['personal_memory_refs'] = refs
                config['next_context']['recent_personal_memories'] = [item['entry_id'] for item in personal]

        # 流结束：发出本轮来源出处（前端据此渲染可点击的文档链接）
        if config is not None and retrieval_state.get("automation_kind"):
            config["automation_kind"] = retrieval_state["automation_kind"]
        yield SSE_CITATIONS, {"citations": await public_citations(),"replace":True}

        # 流结束：发出本轮 token 用量统计（累计 + 单次最大，后者用于估测模型上下文窗口）
        yield SSE_USAGE, {
            "input_tokens": usage_in,
            "output_tokens": usage_out,
            "total_tokens": usage_in + usage_out,
            "max_input_tokens": max_in,
            "max_output_tokens": max_out,
        }

    except _SourceChanged as exc:
        if config is not None:
            config.pop("next_context", None)
        yield SSE_CITATIONS, {"citations": [], "replace": True, "source_changed": True}
        yield SSE_ERROR, {"message": str(exc), "code": "source_changed"}
    except Exception as e:
        # 递归超限：agent 在工具间反复调用未收敛。给出可理解的提示。
        try:
            from langgraph.errors import GraphRecursionError
            if isinstance(e, GraphRecursionError):
                yield SSE_ERROR, {
                    "message": "Agent 反复调用工具未能在步数上限内完成（可能检索/分析步骤过多）。"
                               "请把问题拆小一些，或换个说法再试一次。"
                }
                return
        except Exception:
            pass
        llm = (config or {}).get("llm") or {}
        if llm.get("teams_chat") or llm.get("wechat_chat"):
            # Never emit raw exceptions into chat workers. Model errors may include prompts.
            channel = "微信" if llm.get("wechat_chat") else "Teams"
            yield SSE_ERROR, {"message": f"{channel} 问答未完成。", "code": type(e).__name__}
            return
        traceback.print_exc()
        yield SSE_ERROR, {"message": str(e)}


def _reason_from_tool_calls(tool_calls: list) -> str:
    parts = []
    for tc in tool_calls:
        args = tc.get("args", {}) or {}
        name = tc.get("name", "")
        if name == "write_analysis":
            parts.append("我生成了一段分析脚本，将在浏览器沙箱中运行。")
        elif name == "search_personal_memory":
            parts.append("正在查找你以前提过的个人记忆。")
        elif name == "save_personal_memory":
            parts.append("正在更新你的个人记忆。")
        elif name in ('drawing_info', 'drawing_bom', 'drawing_sheets', 'drawing_views', 'drawing_revisions', 'drawing_compare', 'drawing_lookup', 'archive_lookup'):
            parts.append(_tool_label(name))
        elif name == 'kb_read_chunks':
            parts.append('正在读取所选文档的原文片段。')
        elif name == 'kb_select_evidence':
            parts.append('正在确认本次回答实际采用的原文依据。')
        elif name in ('kb_show_value', 'tracker_show_value'):
            parts.append('正在展示答案卡片。')
        elif name == "kb_fetch_doc":
            c = args.get("contains") or args.get("section") or ""
            parts.append(f"我从文档中提取完整的相关片段{('（'+c+'）') if c else ''}。")
        else:
            q = args.get("query", "")
            parts.append(f"我先检索知识库，查找：{q}" if q else "我先检索知识库。")
    return "\n".join(parts)


def _tool_label(name: str) -> str:
    """工具的可读标签，供前端展示「正在做什么」。"""
    return {
        "propose_automation": "准备自动任务…",
        "search_personal_memory": "查找个人记忆…",
        "save_personal_memory": "更新个人记忆…",
        "kb_search": "检索知识库…",
        "drawing_info": "读取图框和材料信息…",
        "drawing_bom": "读取图纸物料清单…",
        "drawing_views": "提取图纸视图…",
        "drawing_sheets": "核对图纸页次与来源…",
        "drawing_revisions": "读取图纸版本与修订记录…",
        "drawing_compare": "按页次对比图纸版本…",
        "archive_lookup": "查询项目与预读取结果…",
        "drawing_lookup": "检索工程图纸…",
        "outlook_day": "按收件日期查找邮件…",
        "kb_image_search": "查找图片",
        "record_sources": "查看记录来源…",
        "read_record_fields": "读取记录字段…",
        "read_record_source": "检索记录原文…",
        "kb_read_chunks": "读取所选原文片段…",
        "kb_relationships": "查看知识库关联…",
        "kb_select_evidence": "确认最终引用依据…",
        "kb_show_value": "展示答案卡片…",
        "tracker_preview": "查看追踪表字段与样例…",
        "tracker_lookup": "筛选或统计追踪表…",
        "tracker_show_value": "展示答案卡片…",
        "tracker_analyze": "分析台账并生成报告…",
        "tracker_visualize": "创建交互式数据视图…",
        "kb_fetch_doc": "提取文档片段…",
        "kb_document_outline": "翻阅手册目录…",
        "kb_section_passages": "定位章节原页…",
        "write_analysis": "生成分析脚本…",
    }.get(name, f"调用工具 {name}…")


def _preview(output, limit: int = 200) -> str:
    try:
        s = output if isinstance(output, str) else str(output)
    except Exception:
        s = "(不可读输出)"
    return s if len(s) <= limit else s[:limit] + "…"
