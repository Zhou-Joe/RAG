"""知识库追踪表：文档入库完成后由 AI 抽取关键信息登记成行。

设计要点：
- 一库一表（KbTracker），字段由管理员自定义（label 即列名即 JSON 键）。
- 抽取走现有 LLM 配置（llm_settings → ChatOpenAI 非流式 invoke），
  提示词要求只输出 JSON；解析容错（围栏里的 JSON 块 / 截取首尾大括号 / 跳过说明文字里的花括号）。
- 行状态机 pending → running → done/failed；用条件 UPDATE 原子认领，
  补录与自动钩子并发时同一文档不会被抽两次。
- 失败只标记行（error 保留原因），不影响文档本身；页面可一键重试。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction

from .db_retry import retry_on_db_lock

if TYPE_CHECKING:
    from .models import KbTracker

log = logging.getLogger(__name__)

# 普通登记限头尾摘录。含明细子表时分段完整读取，避免漏掉中间的明细行。
_MAX_CONTENT_CHARS = 24000
_MAX_CELL_CHARS = 2000


_OMISSION = "\n\n……（中间内容过长已省略）……\n\n"


def _excerpt_lengths(limit):
    head = int(limit * 0.58)
    return head, limit - head


def _md_head_tail(md: str, limit: int = _MAX_CONTENT_CHARS) -> str:
    """正文进提示词的截断策略：limit 内发全文；超长才保头 + 保尾。

    检验/审批类文档的签名表（检验员、日期、盖章）几乎总在文末，纯头部
    截断会系统性丢掉落款信息（实测 14k 字符文档的检验员姓名在第 13.8k
    字符处被切掉）。尾部保底让落款表始终可见；上限仍防超长手册把本地
    小模型的上下文打爆。
    """
    md = md or ""
    if len(md) <= limit:
        return md
    head, tail = _excerpt_lengths(limit)
    return md[:head] + _OMISSION + md[-tail:]
_LLM_TIMEOUT = 600  # 本地 LLM（LM Studio）prefill 慢，超时给足


def build_extraction_prompt(kb_name: str, fields: list[dict], md_content: str,
                            instruction: str = "",
                            prior_values: dict | None = None) -> str:
    """构建抽取提示词（模块函数，便于单测）。

    prior_values：该文档此前已登记的旧值（重试时传入）。LLM 被要求
    保旧优先——只有文档内容明确支持不同的值时才改动，防止弱模型
    把原本正确的值改错。
    """
    from .tracker_subtables import detail_instructions
    field_lines = "\n".join(f"- {f['label']}：{f.get('hint', '')}".rstrip("：")
                            for f in fields)
    tpl = f"""你是资料登记助手。请根据以下材料为知识库「{kb_name}」登记一条记录。
请从文档中提取以下追踪字段，并只输出一个 JSON 对象（不要输出任何其它文字）：

{field_lines}

规则：
1. 结合文档和字段要求生成简明的值，按需归纳或计算。普通字段长度不超过 {_MAX_CELL_CHARS} 字符。要求完整 JSON 或元素数据时，逐项保留原文中的数据，可返回嵌套 JSON 对象或数组。
2. 可以用自己的话表达结论。只有材料不足以得出结果时才填空字符串 ""。严禁编造事实。
3. 日期统一写成 YYYY-MM-DD；金额写数字（可带单位说明）。
"""
    if prior_values:
        import json as _json
        shown = {k: prior_values[k] for k in (f["label"] for f in fields) if k in prior_values}
        tpl += ("4. 该文档此前已登记过（旧值）：" +
                _json.dumps(shown, ensure_ascii=False) +
                "\n   除非文档内容明确表明旧值有误，否则保持旧值原样输出；只有文档确实"
                "支持不同值时才改动，不确定时一律沿用旧值。\n")
    if instruction.strip():
        tpl += f"5. 补充要求：{instruction.strip()}\n"
    if details := detail_instructions(fields):
        tpl += details + "\n"
    example = {f["label"]: [] if f.get("type") == "subtable" else "" for f in fields}
    tpl += f"""

只输出 JSON，形如：{json.dumps(example, ensure_ascii=False)}

文档全文（超长时中部省略、头尾保留）：
{_md_head_tail(md_content)}"""
    return tpl


_FENCED = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_INVALID_JSON = "模型返回的 JSON 格式无效，请重试。"


class ReplyUnreadable(ValueError):
    """The model answered, but not with one JSON object. Asking again can still get a decision."""


def _object_among_braces(text: str, last: int, failure: ValueError) -> dict:
    """Accept one complete object in prose. Multiple answers require a retry."""
    decoder = json.JSONDecoder()
    answer, end = None, 0
    for brace in re.finditer(r"\{", text[:last + 1]):
        start = brace.start()
        if start < end:
            continue
        try:
            data, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError as exc:
            # {{变量}} 这类花括号在紧挨大括号处就读不下去。出错前已有键或值的，是被截断的对象：
            # 改取它里面的子对象，等于把半截答案当成完整结果。
            if text[start + 1:exc.pos].strip():
                raise ReplyUnreadable(_INVALID_JSON) from failure
            continue
        # {{}} 里的空对象是模板，不是回答。
        if data or text[end:end + 1] != "}":
            if answer is not None:
                raise ReplyUnreadable(_INVALID_JSON) from failure
            answer = data
    if answer is not None:
        return answer
    raise ReplyUnreadable(_INVALID_JSON) from failure


def parse_llm_json(text: str) -> dict:
    """解析 LLM 输出的 JSON：代码围栏里的 JSON 块 → 截取首尾大括号 → 逐个大括号起点尝试。

    围栏块取最后一个合法对象：模型常在围栏外另写说明，甚至先给示例再给答案。
    """
    t = (text or "").strip()
    for block in reversed(_FENCED.findall(t)):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.IGNORECASE)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise ReplyUnreadable("输出中没有 JSON 对象")
    try:
        data = json.loads(t[i:j + 1])
    except json.JSONDecodeError as exc:
        data = _object_among_braces(t, j, exc)
    if not isinstance(data, dict):
        raise ReplyUnreadable("输出不是 JSON 对象")
    return data


def extract_parts(parts, fields, prior, read, *, progress=None):
    """Merge one record from disjoint text windows. Never send earlier detail rows back to the model."""
    from copy import deepcopy
    from .tracker_subtables import learn_columns, normalize_detail

    # Keep discovered names between text windows, only publish after the entire row succeeds.
    fields = deepcopy(fields)
    parents = {f["label"] for f in fields}
    details = {f["label"]: f for f in fields if f.get("type") == "subtable"}
    existing = {k: v for k, v in (prior or {}).items() if k not in details}
    values, rows = {}, {}
    for i, part in enumerate(parts):
        if i and progress:
            progress()
        cells = read(part, existing, values.copy(), fields)
        if not isinstance(cells, dict) or (cells and not any(f["label"] in cells for f in fields)):
            raise ValueError("请返回本报告的登记字段及其值。")
        for field in fields:
            label = field["label"]
            value = cells.get(label)
            if label in details:
                if value not in (None, ""):
                    batch = json.loads(normalize_detail(value, field, parents))
                    learn_columns(field, batch)
                    rows.setdefault(label, []).extend(batch)
            elif value not in (None, ""):
                values[label] = value
            elif label not in values:
                values[label] = existing.get(label, value)
    for label in details:
        values[label] = rows.get(label, (prior or {}).get(label, []))
    return values


def _extract_document(doc, tracker, prior, progress):
    return extract_text(doc.kb.name, tracker.fields, tracker.instruction, doc.md_content or "", prior, progress)


def extract_text(kb_name, fields, instruction, body, prior, progress):
    if len(body) > _MAX_CONTENT_CHARS and any(f.get("type") == "subtable" for f in fields):
        from .tracker_sheet_ingestion import pieces

        def read(part, existing, previous, fields):
            rules = instruction + "\n分段读取同一份文档。每张明细子表只输出本段中的行，保留重复出现的项目。"
            prompt = build_extraction_prompt(kb_name, fields, part, rules, {**existing, **previous})
            return parse_llm_json(_llm_invoke(prompt))

        return extract_parts(pieces(body, size=_MAX_CONTENT_CHARS), fields, prior, read, progress=progress)
    prompt = build_extraction_prompt(kb_name, fields, body, instruction, prior)
    return parse_llm_json(_llm_invoke(prompt))


def extracted_value(field, value, parents):
    if field.get("type") == "subtable":
        from .tracker_subtables import normalize_detail
        return normalize_detail(value, field, parents, extracted=True)
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(text) > _MAX_CELL_CHARS:
            raise ValueError(f"字段「{field['label']}」的 JSON 超过 {_MAX_CELL_CHARS} 字符，请拆分字段后重试；未保存截断的 JSON。")
        return text
    return str(value).strip()[:_MAX_CELL_CHARS] if value is not None else ""


def _llm_invoke(prompt: str) -> str:
    """走站点 LLM 配置做一次非流式补全（服务层可 patch 此函数做单测）。

    信号量限 2 并发：批量入库的自动钩子 + 补录 + 手动重试可能同时压上来，
    本地小模型（LM Studio）并行承受力有限，超发只会拖垮整体时延。
    """
    with _LLM_SEMAPHORE:
        from langchain_openai import ChatOpenAI
        from .config import llm_settings, reasoning_options

        from .personal_chat import chat_clients, routing_active
        cfg = llm_settings()
        llm = ChatOpenAI(
            model=cfg["model"],
            api_key=cfg["api_key"] or "local-no-key",
            base_url=cfg["base_url"],
            **(chat_clients() if routing_active() else {}),
            temperature=0,
            **reasoning_options(cfg),
            timeout=_LLM_TIMEOUT,
            max_retries=0,  # 默认 2 次重试会把最坏时长拖到 3×600s，超过卡死回收的 20 分钟窗
            # 思考型模型的思考也计入输出。不设上限时用服务默认值，材料一多思考就把额度用光，正文为空。
            max_tokens=settings.TRACKER_MAX_OUTPUT_TOKENS,
        )
        from . import trace
        resp = trace.model(lambda: llm.invoke(prompt), label="挑选原文片段" if prompt.startswith("请为同一条记录") else "抽取字段",
                           request_bytes=len(prompt.encode()), max_tokens=settings.TRACKER_MAX_OUTPUT_TOKENS, timeout=_LLM_TIMEOUT)
        return getattr(resp, "content", "") or ""


_LLM_SEMAPHORE = threading.Semaphore(2)


def recover_interrupted_rows(*, enqueue=None) -> None:
    """服务启动时调用：还标着 running 的行，线程已随上一次退出被杀。合并记录退回待抽取并马上重跑，
    其余行标成失败，可立即重试；刚认领不到一分钟的行不动。模型服务故障或请求预算造成的失败也退回重跑：
    那不是资料的问题。"""
    from datetime import timedelta
    from django.db.models import Q
    from django.utils import timezone
    from .models import TrackerRow
    from .tracker_model_errors import MEMORY_ERROR, memory_failure
    now = timezone.now()
    running = TrackerRow.objects.filter(status=TrackerRow.Status.RUNNING,
                                        updated_at__lt=now - timedelta(seconds=60)).exclude(document__split_pdf_reports=True)
    running.filter(item__isnull=True).update(status=TrackerRow.Status.FAILED, error="进程重启导致抽取中断，请重试",
                                             updated_at=now)
    running.filter(item__isnull=False).update(status=TrackerRow.Status.PENDING, updated_at=now)
    down = (TrackerRow.objects.filter(status=TrackerRow.Status.FAILED, updated_at__gte=now - timedelta(hours=6))
            .exclude(document__split_pdf_reports=True)
            .exclude(error__startswith=MEMORY_ERROR)
            .filter(Q(error__startswith=SERVICE_ERROR) | Q(error__contains="device wait timed out")
                    | Q(error__contains="超出本次上下文预算")))
    # Older versions saved definite OOM failures under the generic service-error prefix.
    old_oom = [pk for pk, message in down.values_list("pk", "error").iterator() if memory_failure(message)]
    if old_oom: down = down.exclude(pk__in=old_oom)
    down.update(status=TrackerRow.Status.PENDING, error="", updated_at=now)
    # Waiting jobs must also survive another restart halfway through recovery.
    singles = TrackerRow.objects.filter(
        status=TrackerRow.Status.PENDING, tracker__enabled=True, item__isnull=True,
        feed__isnull=True, source_row__isnull=True, report_number=0,
        document__split_pdf_reports=False, document__tracker_item__isnull=True,
        document__status__in=("completed", "superseded"),
    ).order_by("pk").values_list("document_id", "tracker_id")
    schedule = enqueue or run_extraction_async
    for doc_id, tracker_id in singles:
        schedule(doc_id, tracker_id)


def run_extraction(doc_id, tracker_id=None) -> bool:
    from .personal_services import document_routes, has_scope, snapshot, use_routes
    from .models import Document
    routes = snapshot() if has_scope() else document_routes(doc_id)
    if routes:
        item_id = Document.objects.filter(pk=doc_id).values_list("tracker_item_id", flat=True).first()
        if item_id and len(set(Document.objects.filter(tracker_item_id=item_id)
                               .order_by().values_list("uploaded_by_id", flat=True).distinct()[:2])) > 1:
            routes = {}
    with use_routes(routes):
        return _run_extraction(doc_id, tracker_id)


SERVICE_ERROR = "模型服务故障，稍后重试即可："
_retry_tracker_write = retry_on_db_lock(base_delay=0.1, message="追踪表写入繁忙，请重试此记录。")


@_retry_tracker_write
def _mark_extraction_failed(rows, error, service=False):
    from django.utils import timezone
    from .models import TrackerRow
    rows.update(status=TrackerRow.Status.FAILED, error=(SERVICE_ERROR if service else "")+str(error)[:280],
                updated_at=timezone.now())


def _extraction_allowed(doc, record):
    from .models import Document
    if record is None:
        return doc.status == Document.Status.COMPLETED
    if record.deleted:
        return False
    if doc.status == Document.Status.COMPLETED:
        return record.document_id == doc.id
    return doc.status == Document.Status.SUPERSEDED and record.feed.write_mode == "append"


@_retry_tracker_write
def _run_extraction(doc_id, tracker_id=None) -> bool:
    """对一份文档执行抽取（幂等入口）。返回是否成功改到 done。

    条件 UPDATE 认领：仅当行处于 pending/failed 时置 running，
    并发调用（自动钩子 + 手动补录/重试）只有一方能继续。
    """
    import django
    django.setup()
    from .models import Document, FeedRecord, KbTracker

    doc = Document.objects.select_related("kb", "kb__parent").defer("md_content", "html_content").filter(id=doc_id).first()
    if doc is None:
        return False
    from .spreadsheet_rows import is_table_query_kb, uses_rows
    if not doc.tracker_item_id and (uses_rows(doc) or is_table_query_kb(doc.kb)):
        return False
    record = FeedRecord.objects.select_related("feed").filter(kb_id=doc.kb_id).first()
    if not _extraction_allowed(doc, record):
        return False
    from . import archive_tracker
    if not doc.tracker_item_id:
        if tracker_id is not None:
            tracker = KbTracker.objects.filter(id=tracker_id).first()
        else:
            # Individual documents use the nearest enabled tracker with extraction fields.
            candidates = (getattr(doc.kb, "tracker", None), getattr(doc.kb.parent, "tracker", None))
            tracker = next((t for t in candidates if t and t.enabled and (t.fields or doc.split_pdf_reports)), None)
        if tracker and archive_tracker.enabled(tracker.kb_id):
            return False  # Project filing owns this tracksheet.
        if tracker and doc.file_type == "pdf" and doc.split_pdf_reports:
            return _extract_pdf_collection(doc, tracker)
        if tracker is None or not any(not field.get("spreadsheet") for field in tracker.fields):
            return False
    else:
        tracker = None
        if KbTracker.objects.filter(items=doc.tracker_item_id, kb__archive_policy__registry=True).exists():
            return False
    return _extract_row(doc, tracker, tracker_id)


def _extract_pdf_collection(doc, tracker):
    from django.utils import timezone
    from .models import Document, KbTracker, TrackerRow
    from .pdf_reports import report_sections, shared_boundary_pages

    rows = tracker.rows.filter(document=doc)
    with transaction.atomic():
        if not KbTracker.objects.select_for_update().filter(pk=tracker.pk, enabled=True).exists():
            return False
        planning = not rows.filter(report_number__gt=0).exists()
        if planning:
            placeholder, _ = TrackerRow.objects.get_or_create(tracker=tracker, document=doc,
                                                             report_number=0, source_row__isnull=True)
            started = timezone.now()
            claim = rows.filter(pk=placeholder.pk, report_number=0)
            if not claim.filter(status__in=["pending", "failed"]).update(status="running", error="", updated_at=started):
                return False
    if planning:
        def heartbeat():
            nonlocal started
            now = timezone.now()
            if not claim.filter(status="running", updated_at=started).update(updated_at=now):
                raise ValueError("报告拆分任务已失效。")
            started = now
        try:
            lines, sections = report_sections(doc, progress=heartbeat)
            with transaction.atomic():
                if (not Document.objects.filter(pk=doc.pk, status="completed", tracker_item=None).exists()
                        or not KbTracker.objects.filter(pk=tracker.pk, enabled=True).exists()):
                    claim.filter(status="running", updated_at=started).update(status="pending", updated_at=timezone.now())
                    return False
                if not claim.filter(status="running", updated_at=started).update(
                        report_number=1, report_source=sections[0], status="pending", updated_at=timezone.now()):
                    return False
                TrackerRow.objects.bulk_create([TrackerRow(tracker=tracker, document=doc, report_number=i,
                    report_source=source) for i, source in enumerate(sections[1:], 2)], batch_size=200)
        except Exception as exc:
            _mark_extraction_failed(claim.filter(status="running", updated_at=started), exc)
            return False
    else:
        from .document_outline import document_index
        from .pdf_reports import current_ref, report_lines
        if not rows.filter(report_number__gt=0, status="pending").exists():
            return False
        try:
            index = document_index(doc)
            lines = report_lines(index)
        except ValueError as exc:
            _mark_extraction_failed(rows.filter(status="pending"), exc)
            return False
    succeeded = False
    pending = rows.filter(report_number__gt=0, status="pending").order_by("report_number")
    for row in list(pending):
        source = row.report_source
        if not planning and source["revision"] != index["revision"]:
            try:
                source = current_ref(index, lines, source)
            except ValueError as exc:
                _mark_extraction_failed(pending.filter(pk=row.pk), exc)
                continue
            pending.filter(pk=row.pk, report_source=row.report_source).update(report_source=source)
        row.report_source = source
        part = lines[source["start"]:source["stop"]]
        if _extract_row(doc, tracker, tracker.pk, report=row, lines=part, shared_pages=shared_boundary_pages(lines, source)):
            succeeded = True
        elif not KbTracker.objects.filter(pk=tracker.pk, enabled=True, schema_version=tracker.schema_version,
                                          instruction=tracker.instruction, reference_version=tracker.reference_version).exists():
            # The new extraction owns the remaining sections of this PDF.
            break
    return succeeded


def _extract_row(doc, tracker, tracker_id, *, report=None, lines=None, shared_pages=()):
    from .models import Document, FeedRecord, KbTracker, TrackerRow
    from django.utils import timezone as _tz
    with transaction.atomic():
        # A single-file row may have been promoted while the hook was waiting.
        if not Document.objects.filter(pk=doc.pk, tracker_item_id=doc.tracker_item_id).exclude(status=Document.Status.DISABLED).exists():
            return False
        if doc.tracker_item_id:
            tracker = KbTracker.objects.select_for_update().filter(items__pk=doc.tracker_item_id, enabled=True).first()
            if tracker is None or (tracker_id is not None and tracker.pk != tracker_id):
                return False
            members = Document.objects.filter(tracker_item_id=doc.tracker_item_id)
            if members.exclude(status=Document.Status.COMPLETED).exists():
                failed = members.filter(status=Document.Status.FAILED).only("tracker_item_id", "original_name").first()
                if failed:
                    from .tracker_items import source_failed
                    source_failed(failed)
                return False
            identity = {"item_id": doc.tracker_item_id}
        else:
            identity = {"document": doc}
        tracker.fields = [f for f in tracker.fields if not f.get("spreadsheet")]
        if report is None:
            row, _ = TrackerRow.objects.get_or_create(tracker=tracker, source_row__isnull=True, report_number=0, **identity)
        else:
            row = TrackerRow.objects.filter(pk=report.pk, tracker__enabled=True, status="pending", **identity).first()
            if row is None:
                return False
        started = _tz.now()
        pending = TrackerRow.objects.filter(
            pk=row.pk, status__in=[TrackerRow.Status.PENDING, TrackerRow.Status.FAILED],
        )
        if (doc.tracker_item_id or report is not None) and not tracker.fields:
            # The record already contains its name and sources. Nothing needs model extraction.
            return bool(pending.update(status=TrackerRow.Status.DONE, schema_version=tracker.schema_version,
                                       proposed_values={}, proposed_sources={}, error="", updated_at=started))
        claimed = pending.update(status=TrackerRow.Status.RUNNING, error="", updated_at=started)
        if not claimed:
            return False
    from . import trace
    trace.start("抽取字段", row.record_name or doc.original_name, row=row.pk, tracker=tracker.pk, kb=doc.kb_id,
                document=doc.pk, item=doc.tracker_item_id, report=report.pk if report is not None else None,
                fields=[f["label"][:120] for f in tracker.fields[:60]], instruction=(tracker.instruction or "")[:500])
    active = TrackerRow.objects.filter(pk=row.pk, status=TrackerRow.Status.RUNNING, updated_at=started, **identity)

    def keep_alive():
        """The research shows it is alive every few minutes: refresh this claim, since a page counts a row running
        for twenty minutes as killed by a restart, and every later write compares the row with the claim."""
        nonlocal started, active
        started = _tz.now()
        if not active.update(updated_at=started):
            raise ValueError("记录已更新，请重新登记。")
        active = TrackerRow.objects.filter(pk=row.pk, status=TrackerRow.Status.RUNNING, updated_at=started, **identity)
        return started

    def retry_changed_configuration():
        # Release only the in-flight claim. A manual edit, disabled tracker
        # or a replacement document must not be overwritten by a retry.
        with transaction.atomic():
            current = KbTracker.objects.select_for_update().filter(pk=tracker.pk, enabled=True).first()
            if current is None or (tracker.schema_version, tracker.instruction, tracker.reference_version) == (
                    current.schema_version, current.instruction, current.reference_version):
                return False
            if active.update(status=TrackerRow.Status.PENDING, error="", updated_at=_tz.now()):
                transaction.on_commit(lambda: run_extraction_async(doc.pk, tracker.pk), robust=True)
            return True

    # Only an explicit append can publish changed values without a review.
    appending = row.append_requested_at is not None
    prior = dict(row.values) if row.values else None
    # Never tell the model to preserve yesterday's detail rows when the user
    # supplied new instructions. Keep the original for change detection.
    model_prior = prior
    if prior and not appending:
        model_prior = {f["label"]: prior[f["label"]] for f in tracker.fields
                       if f["label"] in prior and f.get("type") != "subtable"}

    try:
        field_sources, before_save = {}, []
        if doc.tracker_item_id or tracker.reference_config:
            from .tracker_record_research import extract_record
            data, field_sources = extract_record(tracker,row,doc,tracker.fields,model_prior,
                name=row.record_name,instruction=tracker.instruction,started=started,
                report=report.report_source if report else None,lines=lines,shared_pages=shared_pages,
                before_save=before_save,keep_alive=keep_alive)
        elif report is not None:
            from .pdf_reports import extract_report
            data = extract_report(lines,tracker.fields,tracker.instruction,model_prior,progress=keep_alive)["values"]
        else:
            data = _extract_document(doc, tracker, model_prior, keep_alive)
        values = {}
        retained = set()
        parents = {f["label"] for f in tracker.fields}
        for f in tracker.fields:
            label = f["label"]
            v = data.get(label)
            # An explicit null reference marks an edit, including a deliberate
            # clear. Missing attribution is common for AI values on single files.
            if appending and label in row.field_sources and row.field_sources[label] is None:
                values[label] = row.values.get(label, "")
                retained.add(label)
                continue
            if f.get("type") == "subtable" and v in (None, ""):
                v = [] if appending else (prior or {}).get(label, [])
            values[label] = extracted_value(f, v, parents)
            if appending and prior and label in prior and values[label] in ("", "[]", "{}", "null"):
                values[label] = prior[label]
                retained.add(label)

        # 终态写入均为 compare-and-set：仅当行仍处于 running（本次认领未被
        # 抢走）才落库，防止并发写入方互相覆盖（输家静默放弃）。
        # A transient lock here retries only this transaction, using the same model result.
        @_retry_tracker_write
        @transaction.atomic
        def save_result():
            # Serialize the terminal write with document-version publication.
            # Otherwise an old AI call can recreate an upsert row after its
            # document was replaced while the model was still responding.
            from .tracker_reference_config import assert_current
            live = assert_current(tracker, lock=True)
            if live.schema_version != tracker.schema_version or live.instruction != tracker.instruction:
                retry_changed_configuration()
                return False
            current_doc = Document.objects.only("pk", "status").filter(pk=doc.pk).first()
            if current_doc is None:
                return False
            record = (FeedRecord.objects.select_for_update().select_related("feed")
                      .filter(kb_id=doc.kb_id).first())
            if current_doc.status == Document.Status.DISABLED or (doc.tracker_item_id and
                    Document.objects.filter(tracker_item_id=doc.tracker_item_id, status=Document.Status.DISABLED).exists()):
                active.update(status=TrackerRow.Status.PENDING, updated_at=_tz.now())
                return False
            if not _extraction_allowed(current_doc, record):
                if report is not None and current_doc.status in (Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING):
                    active.update(status=TrackerRow.Status.PENDING, error="", updated_at=_tz.now())
                else:
                    active.delete()
                return False
            for check in before_save: check()
            # A retained manual correction has no machine-attributed source. Preserve
            # that distinction across retries, even if a model repeats the same value.
            from .tracker_evidence import compact_field_sources
            previous_sources = compact_field_sources(row, row.field_sources)
            for key, value in values.items():
                if key in retained:
                    field_sources.pop(key, None)
                    if key in previous_sources:
                        field_sources[key] = previous_sources[key]
                elif prior and value == prior.get(key) and key in previous_sources:
                    if previous_sources[key] is None or key not in field_sources:
                        field_sources[key] = previous_sources[key]
            if not appending and prior and any(values[k] != (prior.get(k) or "") for k in values):
                n = active.update(
                    proposed_values=values, proposed_sources=field_sources, status=TrackerRow.Status.PROPOSED,
                    error="", updated_at=_tz.now())
                return bool(n)
            from .feed_timestamps import time_values
            timestamp = time_values(values, record.feed.timestamp_rule) if record and tracker.kb_id == record.feed.kb_id else {}
            if appending and row.event_time_rule.get("field") in values:
                timestamp = time_values(values, row.event_time_rule)
            from .tracker_subtables import write_approved
            n = write_approved(
                tracker, active, values, live=live, learn_labels=data.keys() - retained,
                **timestamp, field_sources=field_sources, proposed_values={}, proposed_sources={},
                status=TrackerRow.Status.DONE, append_requested_at=None,
                schema_version=tracker.schema_version,
                error="", updated_at=_tz.now())
            return bool(n)

        result = save_result()
        if result and report is not None and any(f.get("type") == "subtable" for f in tracker.fields):
            # Subsequent reports in this PDF use the same tracker instance.
            tracker.refresh_from_db(fields=["fields"])
        trace.finish()
        return result
    except Exception as e:  # noqa: BLE001 —— 失败要落到行上可见可重试
        from .tracker_model_errors import MEMORY_ERROR, memory_failure
        from .tracker_record_research import service_fault
        message = MEMORY_ERROR + str(e) if memory_failure(e) else str(e)
        trace.finish(message)
        # A reference change can be detected between two model tool calls,
        # before save_result ever runs. Re-resolve permissions in a new job.
        if isinstance(e, ValueError) and retry_changed_configuration():
            return False
        _mark_extraction_failed(active, message, service=service_fault(e))
        log.warning("追踪表抽取失败 doc=%s tracker=%s: %s",
                    doc.pk, tracker.id, str(e)[:160])
        return False


def run_extraction_async(doc_id, tracker_id=None) -> None:
    """后台线程执行抽取（与 process_document_async 同款模式）。"""
    from django.db import connection
    from .personal_services import has_scope, scoped_worker
    worker = scoped_worker(run_extraction) if has_scope() else run_extraction

    def run():
        try:
            worker(doc_id, tracker_id)
        finally:
            connection.close()

    threading.Thread(target=run, daemon=True).start()


@retry_on_db_lock()
@transaction.atomic
def _queue_backfill(tracker_id, *, reports_only=False):
    from django.db.models import F, Min, Q
    from django.utils import timezone
    from .models import Document, KbTracker, TrackerRow

    tracker = KbTracker.objects.select_for_update().filter(pk=tracker_id, enabled=True).first()
    if not tracker:
        return []
    from . import archive_tracker
    if archive_tracker.enabled(tracker.kb_id):
        archive_tracker.sync(tracker.kb)
        return []
    has_fields = any(not field.get("spreadsheet") for field in tracker.fields)
    reports_only = reports_only or not has_fields
    if has_fields:
        # A group can finish indexing before it has any extraction fields.
        # Keep the append request until its first actual extraction succeeds.
        tracker.rows.filter(item__isnull=False, status=TrackerRow.Status.DONE,
                            append_requested_at__isnull=False).update(
                                status=TrackerRow.Status.PENDING, updated_at=timezone.now())
    # 遮蔽规则与自动钩子一致：子库 tracker 仅在「启用且已配置字段」时接管
    # 自己的文档（停用/空字段的子库 tracker 不遮蔽，父文件夹表可覆盖）
    shadowed_kb_ids = set(
        KbTracker.objects.filter(enabled=True)
        .exclude(fields=[]).exclude(id=tracker.id)
        .values_list("kb_id", flat=True))
    scope = Document.objects.filter(
        Q(kb__feed_record__isnull=True) | Q(kb__feed_record__deleted=False, pk=F("kb__feed_record__document_id")),
        kb__in=[tracker.kb_id, *tracker.kb.children.values_list("id", flat=True)],
        status=Document.Status.COMPLETED, kb__table_query=False,
    ).exclude(kb__parent__table_query=True)
    from .spreadsheet_rows import row_documents_q
    # Automatic backfill also covers synchronized mail records. A thread may consist
    # entirely of row-mode workbook attachments, which still belong to its named record.
    mail = Q(tracker_item__outlook_key__isnull=False)
    # Files appended while tracking was off stay grouped. On reactivation, resume
    # only unfinished groups, including those made entirely of workbook attachments.
    pending_group = Q(tracker_item__tracker=tracker) & (
        Q(tracker_item__row__status=TrackerRow.Status.PENDING) |
        # A failed attachment may have finished retrying while the tracker was off.
        Q(tracker_item__row__status=TrackerRow.Status.FAILED, tracker_item__row__append_requested_at__isnull=False)
    )
    scope = scope.exclude(row_documents_q() & ~mail & ~pending_group)
    if reports_only:
        scope = scope.filter(Q(split_pdf_reports=True, tracker_item__isnull=True) | mail | pending_group)
    # An enabled child without fields can still register report boundaries for its own PDFs.
    child_trackers = KbTracker.objects.filter(enabled=True).exclude(pk=tracker.pk).values("kb_id")
    scope = scope.exclude(split_pdf_reports=True, kb_id__in=child_trackers)
    finished = [TrackerRow.Status.DONE, TrackerRow.Status.PROPOSED]
    scope_individual = scope.filter(tracker_item__isnull=True).exclude(kb_id__in=shadowed_kb_ids)
    tracker.rows.filter(report_number__gt=0, status=TrackerRow.Status.DONE, values={},
                        schema_version__lt=tracker.schema_version).update(status="pending", updated_at=timezone.now())
    registered = tracker.rows.filter(status__in=finished, document__isnull=False).values("document_id")
    unfinished_reports = tracker.rows.filter(report_number__gt=0, status__in=["pending", "failed"]).values("document_id")
    doc_ids = list(scope_individual.filter(~Q(pk__in=registered) | Q(pk__in=unfinished_reports))
                   .values_list("id", flat=True))
    # An explicit backfill can populate named records created before the tracker had fields.
    if has_fields:
        empty = tracker.rows.filter(item__isnull=False, status=TrackerRow.Status.DONE, values={},
                                    schema_version__lt=tracker.schema_version)
        if reports_only:
            empty = empty.filter(item__outlook_key__isnull=False)
        empty.update(status=TrackerRow.Status.PENDING, updated_at=timezone.now())
    grouped = (scope.filter(tracker_item__tracker=tracker)
               .exclude(tracker_item__row__status__in=finished)
               .exclude(tracker_item__documents__status__in=[
                   Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING, Document.Status.FAILED])
               .order_by().values("tracker_item").annotate(first_id=Min("id")))
    groups = list(grouped.values_list("tracker_item", "first_id"))
    # Persist the queue before starting inference so even the last record in a slow
    # batch is visible. Unique source constraints also cover concurrent ingestion.
    partitioned = set(tracker.rows.filter(report_number__gt=0, document_id__in=doc_ids).values_list("document_id", flat=True))
    TrackerRow.objects.bulk_create(
        [TrackerRow(tracker=tracker, document_id=pk) for pk in doc_ids if pk not in partitioned] +
        [TrackerRow(tracker=tracker, item_id=item_id) for item_id, _ in groups],
        ignore_conflicts=True, batch_size=200)
    tracker.rows.filter(Q(document_id__in=doc_ids, source_row__isnull=True) |
                        Q(item_id__in=[item_id for item_id, _ in groups]),
                        status=TrackerRow.Status.FAILED).update(
                            status=TrackerRow.Status.PENDING, error="", updated_at=timezone.now())
    return doc_ids + [pk for _, pk in groups]


def backfill_async(tracker: "KbTracker", *, reports_only=False) -> int:
    """补录：为库内所有已完成、且尚无 done/proposed 行的文档排队抽取。

    排除子库自身带 tracker 的文档（与自动钩子的遮蔽语义一致：子库
    tracker 优先于父文件夹 tracker，避免同一文档在两张表重复登记）。
    返回排队的文档数；后台逐份执行（顺序，避免打爆本地 LLM）。
    """
    import django
    django.setup()
    from . import archive_tracker
    if archive_tracker.enabled(tracker.kb_id):
        from .ingestion import start
        archive_tracker.sync(tracker.kb)
        from .models import ArchiveRecord
        queued = ArchiveRecord.objects.filter(projects__kb=tracker.kb, tracker_state="pending").distinct().count()
        if queued:
            start()
        return queued
    doc_ids = _queue_backfill(tracker.pk, reports_only=reports_only)
    run_many_async(doc_ids, tracker.id)
    return len(doc_ids)


def run_many_async(doc_ids, tracker_id):
    """Use one worker for a selection, including multiple reports from the same PDF."""
    from django.db import connection

    def _worker():
        try:
            for did in doc_ids:
                try:
                    run_extraction(did, tracker_id)
                except Exception:
                    # 单份失败不拖垮整个队列（database is locked 等）
                    log.exception("补录单份失败，跳过 doc=%s", did)
        finally:
            connection.close()  # 后台线程独立连接，跑完即还

    if doc_ids:
        from .personal_services import scoped_worker
        threading.Thread(target=scoped_worker(_worker), daemon=True).start()
