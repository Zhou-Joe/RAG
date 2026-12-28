"""kb views: 知识库管理 + RAG 问答 + SSE 流式端点。"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import unicodedata
import uuid
from pathlib import Path

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import OperationalError, transaction
from django.db.models import F, Prefetch, Q
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.shortcuts import get_object_or_404, redirect, render

from .models import Conversation, DescriptionState, Document, KnowledgeBase, KnowledgeFeed, Message
from .active_fields import extraction_fields, field_options, validate_selection, visible_fields
from .tracker_subtables import inherited_fields
from .feed_timestamps import display_time, mapped_time, record_time
from .db_retry import BUSY_MESSAGE, is_lock_error, retry_on_db_lock

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# 工具
# ------------------------------------------------------------------


def _log_render_failure(what: str, exc: BaseException, **where) -> None:
    """原文页渲染失败时留一行查得出原因的日志。

    异常类型和报错原文写在第一行：页面只回一句「原页渲染失败」，Django 的那行日志里也只有路径，
    不记下来的话分不清是文件坏了、这一页本身渲染不了，还是引擎出了错。
    """
    logger.warning("%s失败 %s: %s: %s", what, " ".join("%s=%s" % item for item in where.items()),
                   type(exc).__name__, " ".join(str(exc).split()), exc_info=True)


def _vector_counts(slug: str, libraries) -> dict:
    """一个库（文件夹库连同各子库）在 Chroma 里各类向量各有多少条。只读。

    直接只读打开各库自己的 sqlite 取向量 id（ingest- 文本块、img- 图片块、page- 整页块），不建
    Chroma 客户端：上百个子库逐个开关客户端，会把检索正在用的那一套关掉。
    """
    import contextlib
    import sqlite3
    import time
    from django.db.models import Count, Sum
    from .models import ChunkProvenance

    library = libraries.filter(slug=slug[:200]).first()
    if library is None:
        return {"ok": False, "error": "没有该知识库"}
    libraries = [library] if not library.is_folder else list(
        libraries.filter(parent=library, is_folder=False).order_by("slug"))
    indexed = Document.objects.filter(kb__in=libraries, status=Document.Status.COMPLETED)
    counts = {"text": 0, "image": 0, "page": 0}
    figure_vectors: dict[str, int] = {}          # 文档 id → 这个文档有几条图片向量
    started, without_store, unreadable = time.perf_counter(), 0, 0
    for kb in libraries:
        path = Path(settings.CHROMA_ROOT) / kb.slug / "chroma.sqlite3"
        if not path.is_file():
            without_store += 1
            continue
        try:
            with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as database:
                ids = [str(row[0]) for row in database.execute("SELECT embedding_id FROM embeddings")]
        except sqlite3.Error:
            unreadable += 1
            continue
        image = sum(item.startswith("img-") for item in ids)
        page = sum(item.startswith("page-") for item in ids)
        counts["image"] += image
        counts["page"] += page
        counts["text"] += len(ids) - image - page
        for item in ids:
            if item.startswith("img-"):
                owner = item[4:].rsplit("-", 1)[0]
                figure_vectors[owner] = figure_vectors.get(owner, 0) + 1
    # 识别时找到的每张插图在溯源表里有一行，嵌没嵌成都记；对照有向量的张数，少的就是嵌入失败被跳过的。
    figures = {str(row["document"]): row["figures"] for row in ChunkProvenance.objects.filter(
        chunk_id__startswith="img-", document__kb__in=libraries).values("document").annotate(figures=Count("pk"))}
    behind = [key for key in figures if figures[key] > figure_vectors.get(key, 0)]
    names = {str(key): document.original_name
             for key, document in Document.objects.filter(pk__in=behind).in_bulk().items()}
    return {"ok": True, "kb": library.slug, "libraries": len(libraries), "without_store": without_store,
            "unreadable": unreadable, "documents": indexed.count(),
            "recorded_chunks": indexed.aggregate(total=Sum("chunk_count"))["total"] or 0,
            **counts, "total": sum(counts.values()), "figures": sum(figures.values()),
            "short_of_vectors": [{"name": names[key], "figures": figures[key], "vectors": figure_vectors.get(key, 0)}
                                 for key in behind if key in names][:8],
            "ms": int((time.perf_counter() - started) * 1000)}


_FIGURE_REF = re.compile(r"images/[0-9a-f]{32}(?:[0-9a-f]{32})?\.(?:jpg|jpeg|png|webp)", re.IGNORECASE)
_LAYOUT_TYPES = {"equation", "header", "footer", "page_number"}


def _pdf_facts(doc, figures: int, files: int, route: str, shape, unfinished: int, length: int) -> dict:
    """一份文档的识别结果，加上它的 PDF 自己带不带位图、有没有文字层。"""
    import contextlib

    row = {"name": doc.original_name[:70], "type": doc.file_type, "status": doc.status,
           "at": doc.created_at.date().isoformat(), "md_chars": length, "text_figures": figures,
           "image_files": files, "route": route, "unfinished": unfinished,
           "blocks": ", ".join(f"{kind} {number}" for kind, number in shape.most_common())}
    if doc.file_type == "pdf" and doc.file:
        from .pdf_pages import PdfPages

        try:
            with contextlib.closing(PdfPages(doc.file.path)) as pdf:
                pages = min(len(pdf), 300)
                row.update(pdf_pages=len(pdf), pages_with_bitmaps=sum(pdf.page_has_images(n) for n in range(pages)),
                           text_layer_chars=sum(len(pdf.page_text(n)) for n in range(pages)))
        except Exception as exc:
            row["pdf_error"] = type(exc).__name__
    return row


def _ocr_documents(needle: str, sample, readable) -> dict:
    """哪些库的文档识别出了多少插图、当初走的是哪条识别路线。只读。

    路线从版面条目的形状判断：版面任务会给页码、页眉页脚、公式这类条目；Markdown 任务只有文字、
    表格，以及模型自己写了裁剪框的插图——模型没写的插图不会进 OCR 文本。
    """
    from collections import Counter
    from . import provenance

    needle = needle.strip()[:80]
    if not needle:
        return {"ok": False, "error": "请给出知识库的 slug 或名称里的词"}
    try:
        sample = max(0, min(20, int(sample)))
    except (TypeError, ValueError):
        sample = 5
    found = list(readable.filter(slug=needle)[:1])
    if not found:
        found = list(readable.filter(Q(name__icontains=needle) | Q(slug__icontains=needle))
                     .order_by("name")[:12])
    identifiers = {library.pk for library in found}
    pictures = Path(settings.DATA_DIR) / "doc_images"
    libraries = []
    for library in [item for item in found if item.parent_id not in identifiers][:8]:
        inside = Q(kb=library) | Q(kb__parent=library)
        totals, kinds, routes, statuses, types, shown = Counter(), Counter(), Counter(), Counter(), Counter(), []
        documents = (Document.objects.filter(inside, kb__in=readable).order_by("created_at")[:600]
                     .only("id", "original_name", "file_type", "status", "md_content", "created_at"))
        for doc in documents:
            text = doc.md_content or ""
            blocks = provenance.load_content_list(doc.id)
            blocks = [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []
            shape = Counter(str(block.get("type")) for block in blocks)
            kinds.update(shape)
            totals["md_chars"] += len(text)
            totals["pages"] += 1 + max((block["page_idx"] for block in blocks if type(block.get("page_idx")) is int),
                                       default=-1)
            figures = len(_FIGURE_REF.findall(text))
            totals["text_figures"] += figures
            totals["docs_with_figures"] += figures > 0
            folder = pictures / str(doc.id)
            files = len(list(folder.iterdir())) if folder.is_dir() else 0
            totals["image_files"] += files
            totals["docs_with_files"] += files > 0
            unfinished = sum(bool(block.get("ocr_failed")) for block in blocks)
            totals["unfinished_pages"] += unfinished
            route = "none"
            if blocks:
                route = ("layout" if set(shape) & _LAYOUT_TYPES or any("text_level" in block for block in blocks)
                         else "markdown")
            routes[route] += 1
            types[doc.file_type or "?"] += 1
            statuses[doc.status] += 1
            if len(shown) < sample:
                shown.append(_pdf_facts(doc, figures, files, route, shape, unfinished, len(text)))
        libraries.append({"slug": library.slug, "name": library.name[:60], "count": sum(types.values()),
                          "types": dict(types), "statuses": dict(statuses), "routes": dict(routes),
                          **dict(totals), "blocks": dict(kinds), "documents": shown})
    return {"ok": True, "needle": needle, "libraries": libraries}


def _page_summary(task: str, result, image) -> dict:
    """一种识别任务对这一页的结果：会截出几张插图、几个表格、多少字，以及开头一段文字。"""
    from collections import Counter
    from .ovisocr import MARKDOWN_TASK, PageError, markdown_page_content, page_content, structured_blocks

    assets: dict = {}
    if isinstance(result, PageError):
        return {"error": str(result)[:200]}
    try:
        if task == MARKDOWN_TASK:
            text, entries = markdown_page_content(result, image, 0, assets)
            extra = {"tables": sum(entry.get("type") == "table" for entry in entries)}
        else:
            regions = structured_blocks(result)
            text, entries = page_content(regions, image, 0, assets)
            extra = {"tables": sum(entry.get("type") == "table" for entry in entries),
                     "categories": dict(Counter(region["category"] for region in regions))}
    except PageError as exc:
        return {"error": str(exc)[:200]}
    return {"figures": len(assets), "chars": len(text), "preview": " ".join(text.split())[:260], **extra}


def _ocr_page(slug: str, name, page, readable) -> dict:
    """拿一个库的一份 PDF 的一页，用两种识别任务各跑一遍，比较插图和文字。

    只调识别服务、不改任何文档；figures 是这一页按这条路线上库时会有的插图张数。
    """
    import contextlib
    import io
    import time
    from urllib.parse import urlsplit
    from PIL import Image
    from .config import ocr_settings
    from .ocr_client import _TRANSPORT
    from .ovisocr import MARKDOWN_TASK, STRUCTURED_TASK, OvisBackend, _render_page
    from .pdf_pages import PdfPages

    library = readable.filter(slug=slug[:200]).first()
    if library is None:
        return {"ok": False, "error": "没有该知识库"}
    inside = Q(kb=library) | Q(kb__parent=library)
    docs = [doc for doc in Document.objects.filter(inside, kb__in=readable, file_type="pdf")
            .only("original_name", "file").order_by("created_at")[:600] if doc.file]
    wanted = name.strip().lower()[:200] if isinstance(name, str) else ""
    if wanted:
        docs = [doc for doc in docs if doc.original_name.lower() == wanted] or [
            doc for doc in docs if doc.original_name.lower().startswith(wanted)]
    if not docs:
        return {"ok": False, "error": "这个库里没有找到带源文件的 PDF"}
    try:
        page = max(1, int(page))
    except (TypeError, ValueError):
        page = 1
    cfg = ocr_settings()
    parts = urlsplit(cfg["api_base"] or "")
    backend = OvisBackend(cfg["api_base"], cfg["model"], api_key=cfg["api_key"], timeout=240, transport=_TRANSPORT)
    info = {"ok": True, "doc": docs[0].original_name[:80],
            "service": f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else ""}
    try:
        with contextlib.closing(PdfPages(docs[0].file.path)) as pdf:
            page = min(page, len(pdf))
            info["page"], info["of"] = page, len(pdf)
            png = _render_page(pdf, page - 1, [], 2400)
            backend.uses_items_api()             # 问服务提供哪些任务
            info["tasks"] = list(backend.tasks)
            with Image.open(io.BytesIO(png)) as rendered, rendered.convert("RGB") as image:
                for task in (MARKDOWN_TASK, STRUCTURED_TASK):
                    started = time.perf_counter()
                    try:
                        result = backend.batch_pages([png], task)[0] if task in backend.tasks else None
                        info[task] = {"offered": False} if result is None else _page_summary(task, result, image)
                    except Exception as exc:      # 服务故障或返回不合约定：报出来，另一种任务照跑
                        text = re.sub(r"(sk-|Bearer\s+)[A-Za-z0-9_\-]{8,}", r"\1…", " ".join(str(exc).split()))
                        info[task] = {"error": f"{type(exc).__name__}: {text[:200]}"}
                    info[task]["seconds"] = round(time.perf_counter() - started, 1)
    except Exception as exc:
        info.update(ok=False, error=f"{type(exc).__name__}: {' '.join(str(exc).split())[:200]}")
    finally:
        backend.close()
    return info


def _write_lock_ms():
    """An empty transaction. SQLite transactions here start by taking the database's write lock, so this is how long
    that lock is being held by someone else. Nothing is written, and the wait is capped at three seconds."""
    import time
    from django.db import connection
    timeout = (settings.DATABASES["default"].get("OPTIONS") or {}).get("timeout") or 5
    started = time.perf_counter()
    try:
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout = 3000")
        with transaction.atomic():
            pass
        return round((time.perf_counter() - started) * 1000)
    except OperationalError:
        return "busy"
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        except Exception:  # noqa: BLE001 —— 恢复不成也不影响体检的其余部分
            pass


def _background_work(libraries, tracker_rows):
    """Work that calls the model outside any page: designed-sheet filing, descriptions, the answers being written.
    The trace of the queue check follows tracker record extraction only."""
    import time
    from collections import defaultdict
    from django.db.models import Count, Exists, OuterRef, Subquery
    from django.utils import timezone
    from .models import TrackerSheet, TrackerSheetSource
    from .answer_tasks import _runs
    now, clock = timezone.now(), time.monotonic()
    sources = TrackerSheetSource.objects.filter(document__kb__in=libraries)
    for_sheet = sources.filter(sheet_id=OuterRef("pk"))
    running = for_sheet.filter(status="running").order_by("updated_at", "pk")
    selected = list(TrackerSheet.objects.filter(tracker__kb__in=libraries)
                    .alias(active=Exists(running), pending=Exists(for_sheet.filter(status="pending")))
                    .order_by("-active", "-pending", "pk")
                    .values("pk", "revision", kb=F("tracker__kb__slug"), tracker_enabled=F("tracker__enabled"),
                            source=F("definition__source"), started=Subquery(running.values("updated_at")[:1]),
                            filename=Subquery(running.values("document__original_name")[:1]))[:41])
    counts = defaultdict(dict)
    sheets = selected[:40]
    for sheet_id, status, n in (sources.filter(sheet_id__in=[row["pk"] for row in sheets]).order_by()
                                .values_list("sheet_id", "status").annotate(n=Count("pk"))):
        counts[sheet_id][status] = n
    for row in sheets:
        row["sources"] = counts[row.pop("pk")]
        started, filename = row.pop("started"), row.pop("filename")
        row["running"] = {"document": filename, "for_s": int((now - started).total_seconds())} if started else None
    answers = []
    for answer_id, run in list(_runs.items()):
        if run.finished:
            continue
        progress = run.status()
        answers.append({"answer_id": answer_id, "stage": progress.get("stage"), "elapsed_s": progress.get("elapsed"),
                        "queue_ahead": progress.get("queue_ahead"), "since_start_s": int(clock - run.started_at)})
    descriptions = {}
    for name, scope in (("kb", libraries), ("doc", Document.objects.filter(kb__in=libraries))):
        states = (DescriptionState.QUEUED, DescriptionState.RUNNING)
        totals = dict(scope.filter(description_state__in=states).order_by()
                      .values_list("description_state").annotate(n=Count("pk")))
        descriptions.update({f"{name}_{state}": totals.get(state, 0) for state in states})
    return {
        "sheets": sheets, "sheets_truncated": len(selected) > len(sheets),
        "descriptions": descriptions,
        "tracker_rows": dict(tracker_rows.order_by().values_list("status").annotate(n=Count("pk"))),
        "answers": answers,
    }


@require_http_methods(["GET"])
@never_cache
def queue_health(request):
    """入库队列体检。基础监控返回阶段计数，已登录的站点管理员可查看诊断详情。

    pending 堆积表示队列线程未运行；解析进度可在 current.stage 中查看。
    加 ?parser=1 可同时检查已配置的 OvisOCR3 API 与模型名称；
    ?sharepoint=<slug> 用保存的凭据现场读一次目录；
    ?search=<slug>（可带 &q=检索词）分段计时一次知识库检索；
    ?vectors=<slug> 数这个库（文件夹库连同各子库）有多少条文本 / 图片 / 整页向量；
    ?ocr=<slug 或名称里的词>（可带 &limit=N）看这个库的文档识别出了多少插图、走的哪条识别路线；
    ?ocrpage=<slug>（带 &name=<文件名>&page=N）把这一页用两种识别任务各跑一遍作对比。
    """
    from django.db.models import Count
    from django.utils import timezone
    from .access import can_use_kbs, is_global_admin, kb_accessible, kb_q
    from .models import TrackerRow
    from .tracker_items import rows_in_libraries
    staff = can_use_kbs(request.user) and is_global_admin(request.user)
    if request.GET and not staff:
        return JsonResponse({"error": "请使用站点管理员账号查看队列诊断。"}, status=403)
    stages = (Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING)
    totals = dict(Document.objects.filter(status__in=stages).order_by().values_list("status").annotate(n=Count("pk")))
    body = {status.value: totals.get(status, 0) for status in stages}
    if not staff:
        return JsonResponse(body)
    libraries = KnowledgeBase.objects.filter(kb_q(request.user))
    documents = Document.objects.filter(kb__in=libraries)
    tracker_rows = rows_in_libraries(TrackerRow.objects.filter(tracker__kb__in=libraries), libraries, joined=False)
    current = (documents.filter(status__in=[Document.Status.OCR, Document.Status.INDEXING])
               .only("original_name", "status", "stage_detail", "updated_at")
               .order_by("updated_at", "created_at").first())
    if current is not None:
        body["current"] = {"name": current.original_name, "status": current.status,
                           "stage": current.stage_detail,
                           "stage_age_s": int((timezone.now() - current.updated_at).total_seconds())}
    import datetime
    now = timezone.now()
    failed = documents.filter(status=Document.Status.FAILED, updated_at__gte=now - datetime.timedelta(hours=24))
    body["failed_24h"] = failed.count()
    body["last_failed"] = [
        {"name": name, "type": file_type, "error": (error or "")[:300],
         "age_s": int((now - updated).total_seconds())}
           for name, file_type, error, updated in failed.order_by("-updated_at")
            .values_list("original_name", "file_type", "error_msg", "updated_at")[:5]]
    # OCR 服务连不上时，PDF 不再判失败，而是带着文件留在队列里等服务恢复（kb/ocr_queue.py）。等待的份数
    # 来自数据库；「多久后再试」在队列进程的内存里，队列跑在另一个进程时这里是 0，属正常。
    from .ocr_queue import retry_in, streak, waiting as ocr_waiting
    held = documents.filter(status=Document.Status.PENDING, file_type="pdf").order_by("created_at")
    body["ocr_service"] = {"waiting": ocr_waiting(), "retry_in_s": retry_in(), "failures": streak(), "pdfs_waiting": held.count(),
                   "pdfs": [{"name": name, "stage": (stage or "")[:90]}
                            for name, stage in held.values_list("original_name", "stage_detail")[:8]]}
    if request.GET.get("embedding"):
        # 图片嵌入现场验证（&embedding=image）：拿一张 64×64 的色块走一遍应用自己的 embedding 客户端。
        # 工作站共享的 EmbeddingGemma 服务只认单一键 {"image": ...}，格式不对时报 400、图片块被跳过，
        # 页面上看不出来。报是否按单一键发送、向量维数、耗时和报错原文；密钥不回显。
        import base64
        import io
        import re as regex
        import time
        from urllib.parse import urlsplit
        info = {}
        try:
            from PIL import Image
            from .pipeline import _embeddings
            picture = io.BytesIO()
            with Image.new("RGB", (64, 64), (200, 30, 30)) as canvas:
                canvas.save(picture, format="PNG")
            ef = _embeddings()
            parts = urlsplit(ef._endpoint() if hasattr(ef, "_endpoint") else str(getattr(ef, "base_url", "") or ""))
            info.update(client=type(ef).__name__, model=str(getattr(ef, "model", "") or ""),
                        base=f"{parts.scheme}://{parts.hostname}:{parts.port}{parts.path}" if parts.hostname else "",
                        single_key_images=bool(getattr(ef, "_single_key_images", lambda: False)()))
            url = "data:image/png;base64," + base64.b64encode(picture.getvalue()).decode()
            started = time.perf_counter()
            vector = ef.embed_contents([[{"type": "image", "image": url}]])[0]
            info.update(ok=True, dimensions=len(vector), s=round(time.perf_counter() - started, 2))
        except Exception as exc:
            text = regex.sub(r"sk-[A-Za-z0-9_\-]{8,}", "sk-…", str(exc))
            info.update(ok=False, error=f"{type(exc).__name__}: {text}"[:300])
        body["embedding_image"] = info
    # 随部署下发的一次性维护任务（kb/maintenance.py）：做到哪了、结果如何。记录在数据目录里，
    # 任务跑在单独的进程中也看得到。
    from .maintenance import history as maintenance_history
    maintenance = maintenance_history()
    visible_slugs = set(libraries.filter(slug__in=[row.get("kb") for row in maintenance]).values_list("slug", flat=True))
    body["maintenance"] = [row for row in maintenance if not row.get("kb") or row["kb"] in visible_slugs]
    if request.GET.get("trace"):
        # 追踪表抽取监控（&trace=1，或 &trace=N 看最近 N 次）：每次抽取的每一次模型调用（耗时、结束原因、
        # token、返回的开头和结尾）、每一次工具调用和最后的报错。只存在进程内存里，重启即清空。
        from . import trace as extraction_trace
        wanted = request.GET["trace"]
        limit = min(60, max(1, int(wanted))) if wanted.isascii() and wanted.isdigit() and len(wanted) < 10 else 20
        recent = extraction_trace.summary(60)
        visible_rows = set(tracker_rows.filter(pk__in=[run.get("row") for run in recent]).values_list("pk", flat=True))
        body["trace"] = [run for run in recent if run.get("row") in visible_rows][:limit]
        # 正在抽取、等待抽取和最近失败的追踪表行：重试有没有被执行到，从这里看。
        body["trace_rows"] = [
            {"id": pk, "kb": slug, "status": status, "updated_at": updated, "error": (error or "")[:160]}
            for pk, slug, status, updated, error in tracker_rows.filter(
                status__in=[TrackerRow.Status.RUNNING, TrackerRow.Status.FAILED, TrackerRow.Status.PENDING]
            ).order_by("-updated_at").values_list("pk", "tracker__kb__slug", "status", "updated_at", "error")[:15]]
    if slug := request.GET.get("vectors"):
        # 向量清点：文本块 / 图片块 / 整页块各多少条，和文档上记的片段数、识别时找到的插图张数对照。
        # 图片嵌入失败时入库不报错，只是悄悄少了图片向量，只能到这里数出来。
        body["vector_counts"] = _vector_counts(slug, libraries)
    if needle := request.GET.get("ocr"):
        # 识别结果对照：每份文档的 OCR 文本里有几张插图、盘上有几个图片文件、版面条目都是什么类型、
        # 走的哪条识别路线，PDF 自己带不带位图。回答「为什么这个库的 OCR 文本没有插图」。
        body["ocr_documents"] = _ocr_documents(needle, request.GET.get("limit"), libraries)
    if slug := request.GET.get("ocrpage"):
        # 单页对比（&ocrpage=<库 slug>&name=<文件名>&page=N）：这一页用 Markdown 任务和版面任务各识别一遍，
        # 报各会截出几张插图、几个表格、多少字和开头一段文字。只调识别服务，不改文档。
        body["ocr_page"] = _ocr_page(slug, request.GET.get("name"), request.GET.get("page"), libraries)
    # SharePoint 文件夹同步：报告可读来源最近一轮同步的状态和报错，便于判断
    # 401 出在 Microsoft Entra 发令牌还是工作流拒绝。报错是我们的文案，不含凭据；
    # URL 只报主机+工作流 GUID（标识符，不带签名），租户/应用 ID 是标识符不是密钥。
    from urllib.parse import urlsplit
    from .models import SharePointSource
    from .sharepoint_client import FolderClient, unpack
    def _flows(config):
        out = []
        for key in ("list_url", "content_url"):
            url = config.get(key) or ""
            if not url:
                continue
            parts = urlsplit(url)
            tail = parts.path.split("/workflows/")[-1].split("/")[0] if "/workflows/" in parts.path else "?"
            out.append(f"{parts.hostname}/{tail}")
        return out
    body["sharepoint"] = []
    sharepoint_sources = SharePointSource.objects.filter(kb__in=libraries)
    for source in (sharepoint_sources.select_related("kb").prefetch_related("runs")
                   .order_by("kb__name")[:8]):
        run = source.runs.first()  # SharePointRun 默认排序 -started_at
        row = {"kb": source.kb.name, "slug": source.kb.slug, "auth": source.auth_mode,
               "enabled": source.enabled, "interval_min": source.interval_minutes,
               "next": source.next_run_at.isoformat() if source.next_run_at else None,
               "run": None, "flows": [], "tenant": "", "app": ""}
        try:
            config = unpack(source)
            row["flows"] = _flows(config)
            row["tenant"] = config.get("tenant_id", "")
            row["app"] = config.get("client_id", "")
            row["only"] = len(config.get("only") or [])
            row["cap"] = config.get("cap") or 0
        except Exception:
            row["config_error"] = True
        if run is not None:
            row["run"] = {"status": run.status, "trigger": run.trigger, "error": (run.error or "")[:300],
                          "age_s": int((now - (run.finished_at or run.started_at)).total_seconds())}
        # 与知识库页「同步活动」同一组数：已入库、待完成入库，以及这一轮是否仍持有租约、是否还排在队里。
        row.update(busy=bool(source.lease and source.lease_until and source.lease_until > now),
                   queued=bool(source.requested),
                   files_current=source.files.filter(current__isnull=False).count(),
                   files_pending=source.files.filter(pending__isnull=False).count())
        body["sharepoint"].append(row)
    if (slug := request.GET.get("sharepoint")) and slug != "1":
        # 现场连通测试：用该库保存的凭据当场跑一次目录读取。只报状态、报错和我们自己的错误文案，
        # 个人 Entra 凭据只在 runtime_config 里合并进来，直接 unpack(source) 会误报「请填写凭据」。
        # 逐页计时（&pages=N 最多读 N 页，&content=N 再读最多 N 个文件）：每页几秒、几行、是否还在返回
        # nextCursor。「同步两小时一个文件没入库」靠它分清是目录停不下来，还是后面的文件读取慢。
        import time
        from .sharepoint_client import FolderError, folder_head
        from .sharepoint_entra import runtime_config
        source = sharepoint_sources.filter(kb__slug=slug).first()
        if source is not None and source.provider in ("outlook", "share", "local"):
            # Never expose mailbox contents or message metadata in general diagnostics.
            body["sharepoint_test"] = {"ok": False, "error": "请由知识库所有者在同步设置中测试连接。"}
        elif source is None:
            body["sharepoint_test"] = {"ok": False, "error": "没有该 SharePoint 知识库"}
        else:
            test, pages, cut = {}, [], False
            try:
                try:
                    limit = max(1, min(50, int(request.GET.get("pages") or 3)))
                except ValueError:
                    limit = 3
                client = FolderClient(runtime_config(source), source.auth_mode)
                call = client._call

                def timed(url, payload, size):
                    """目录页记秒数、行数和有没有下一页；文件内容记秒数和字节数。"""
                    nonlocal cut
                    if payload.get("operation") != "content" and len(pages) >= limit:
                        cut = True
                        raise FolderError(f"目录超过 {limit} 页，诊断到此为止。")
                    started = time.perf_counter()
                    result = call(url, payload, size)
                    seconds = round(time.perf_counter() - started, 1)
                    if payload.get("operation") == "content":
                        mime, data = result[0][:60], result[1]
                        # 文件正文：记类型和开头几个字节，是 JSON 就记顶层键；「大小不符或类型有误」靠它
                        # 对上工作流实际返回的样子。名称和清单里的大小由调用方先放进同一条记录。
                        entry = test["files"][-1] if test.get("files") else {}
                        entry.update(s=seconds, bytes=len(data), mime=mime, head=data[:16].hex(" "))
                        if data[:128].lstrip()[:1] in (b"{", b"[", b'"') or "json" in mime.lower():
                            try:
                                envelope = json.loads(data)
                            except (ValueError, UnicodeError):
                                envelope = None
                            if isinstance(envelope, dict):
                                entry["json"] = {key: type(value).__name__ for key, value in list(envelope.items())[:8]}
                                inner = envelope.get("$content")
                                if isinstance(inner, dict):
                                    entry["content_keys"] = {key: value if isinstance(value, str) and len(value) < 80
                                                             else type(value).__name__ for key, value in list(inner.items())[:8]}
                        test["content_s"], test["content_bytes"] = seconds, len(data)
                    else:
                        try:
                            page = json.loads(result[1])
                        except (ValueError, UnicodeError):
                            page = None
                        rows = page.get("value") if isinstance(page, dict) else page
                        pages.append({"s": seconds, "rows": len(rows) if isinstance(rows, list) else None,
                                      "more": bool(isinstance(page, dict) and page.get("nextCursor"))})
                        # 清单返回了哪些列（只记列名）：少了版本标记那一列，下一轮就要重新读取每个已同步的文件
                        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                            test.setdefault("row_keys", sorted(rows[0]))
                    return result

                client._call = timed
                try:
                    files = client.listing(source.provider, source.folder)
                except FolderError:
                    if not cut:
                        raise
                else:
                    test.update(listed=len(files), sample=min((f.name for f in files.values()), default=""))
                    # 没有版本标记（ETag / VersionNumber / Modified）的文件，下一轮得重新读取内容才知道它没变，
                    # 轮数越多越慢。数量为 0 才是「已同步的直接跳过」。
                    test["unstamped"] = sum(1 for f in files.values() if not f.version)
                    if request.GET.get("tree"):
                        # 目录结构（&tree=1）：按前两级文件夹计数（文件数 / 可入库数），并列出清单顺序
                        # 最前的文件。「每轮最多同步 N 个」取的就是清单顺序在前的 N 个；路径筛选要填的
                        # 也是这里的文件夹名。这里只报文件名和路径。
                        heads = {}
                        for file in files.values():
                            entry = heads.setdefault(folder_head(file), [0, 0])
                            entry[0] += 1
                            entry[1] += file.supported
                        test["folders"] = [[head, *entry] for head, entry in
                                           sorted(heads.items(), key=lambda item: -item[1][0])[:80]]
                        test["first"] = [file.path or file.name for file in files.values() if file.supported][:25]
                    named = (request.GET.get("file") or "").strip().casefold()
                    if named:
                        # 指定文件的结构诊断（&file=<文件名或路径>）：入库报「文件没有可读取的文字或图片」时，看这个包里
                        # 到底有什么——部件和大小、正文的命名空间和直接子节点、文字节点数、开头一段文字、读取器的结论。
                        from .document_formats import describe_docx
                        target = next((f for f in files.values() if named in (f.name.casefold(), f.path.casefold())), None)
                        if target is None:
                            test["file"] = {"error": "清单里没有这个文件"}
                        else:
                            data = client.content(target)
                            test["file"] = {"name": target.name, "path": target.path, "size": target.size,
                                            **(describe_docx(data) if target.name.lower().endswith(".docx") else {"bytes": len(data)})}
                    supported = sorted((f for f in files.values() if f.supported), key=lambda f: f.name)
                    test["supported"] = len(supported)
                    count = request.GET.get("content")
                    if supported and count:
                        try:
                            count = max(1, min(5, int(count)))
                        except ValueError:
                            count = 1
                        failure = ""
                        for file in supported[:count]:
                            entry = {"name": file.name, "expected_size": file.size}
                            test.setdefault("files", []).append(entry)
                            try:
                                client.content(file)
                            except FolderError as exc:
                                entry["error"] = failure = failure or str(exc)[:200]
                        test["content_name"] = supported[0].name
                        if failure:
                            raise FolderError(failure)
                test["ok"] = True
            except ValueError as exc:
                test.update(ok=False, error=str(exc)[:300])
            test.update(cut=cut, pages=pages[:50])
            body["sharepoint_test"] = test
    if (slug := request.GET.get("search")) and slug != "1":
        # 检索现场计时：打开向量库 → 嵌入查询 → Chroma 查询 → 关键词 → 重排，逐段报毫秒；
        # 文件夹取第一个文档库。「检索知识库转了两分钟」能一眼看出慢在嵌入服务、Chroma
        # 冷加载还是重排服务。asgi_sync_workers=1 表示整站在单线程排队（见 asgi_threads）。
        # 只报模型名、库大小和毫秒。
        import time
        from asgiref.sync import SyncToAsync
        from . import keyword_index
        from . import rerank as rerank_mod
        from .config import embedding_settings, rerank_settings
        from .retriever import kb_vectorstore
        target = libraries.filter(slug=slug).first()
        if target is not None and target.is_folder:
            target = libraries.filter(parent=target, is_folder=False).order_by("name").first()
        if target is None:
            body["search_test"] = {"ok": False, "error": "没有该知识库（或文件夹里没有文档库）"}
        else:
            query = (request.GET.get("q") or "站台门").strip()[:100]
            test = {"kb": target.slug, "query": query,
                    "asgi_sync_workers": getattr(SyncToAsync.single_thread_executor, "_max_workers", 0)}
            try:
                t0 = time.perf_counter()
                with kb_vectorstore(target.slug) as vs:
                    test["open_ms"] = int((time.perf_counter() - t0) * 1000)
                    t0 = time.perf_counter()
                    test["chunks"] = vs._collection.count()
                    emb = vs.embeddings.embed_query(query)
                    test["embed_ms"] = int((time.perf_counter() - t0) * 1000)
                    t0 = time.perf_counter()
                    hits = vs._collection.query(query_embeddings=[emb], n_results=15,
                                                include=["documents"]) or {}
                    test["vector_ms"] = int((time.perf_counter() - t0) * 1000)
                    test["vector_rows"] = len((hits.get("documents") or [[]])[0])
                t0 = time.perf_counter()
                test["keyword_rows"] = len(keyword_index.search(target.slug, query, limit=15))
                test["keyword_ms"] = int((time.perf_counter() - t0) * 1000)
                cfg = rerank_settings()
                parts = urlsplit(cfg["base_url"] or "")
                test["rerank"] = {"enabled": cfg["enabled"], "model": cfg["model"],
                                  "base_host": parts.netloc}
                if cfg["enabled"]:
                    t0 = time.perf_counter()
                    sanity = rerank_mod.sanity_check()
                    test["rerank"]["sanity_ms"] = int((time.perf_counter() - t0) * 1000)
                    test["rerank"]["sanity"] = {"ok": sanity["ok"], "detail": sanity["detail"][:160]}
                test["embed_model"] = embedding_settings()["model"]
                body["search_test"] = {"ok": True, **test}
            except Exception as exc:
                test["error"] = f"{type(exc).__name__}: {' '.join(str(exc).split())}"[:300]
                body["search_test"] = {"ok": False, **test}
    if request.GET.get("parser") == "1":
        from .config import ocr_settings
        from .ocr_client import probe
        from urllib.parse import urlsplit
        body["parser"] = probe()
        # 只报地址和模型名，不报密钥
        ocr = ocr_settings()
        parts = urlsplit(ocr["api_base"])
        body["ocr"] = {"base": f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else "",
                       "model": ocr["model"]}
    if (slug := request.GET.get("lookup")) and slug != "1":
        # 查表计时：走聊天里 tracker_lookup 同一段代码，只报毫秒和条数，不报任何单元格内容。
        import time
        from .tracker_query import TrackerQuery
        query = (request.GET.get("q") or "")[:300]
        started = time.perf_counter()
        test = {"kb": slug, "query_chars": len(query.strip())}
        try:
            query_service = TrackerQuery(lambda library: kb_accessible(request.user, library), source_libraries=libraries)
            result = json.loads(query_service.call('lookup', kb_slug=slug, query=query))
            test.update(ok="error" not in result, total_matched=result.get("total_matched"),
                        rows=len(result.get("rows") or []),
                        **({"error": str(result["error"])[:200]} if "error" in result else {}))
        except Exception as exc:
            test.update(ok=False, error=f"{type(exc).__name__}: {' '.join(str(exc).split())[:200]}")
        test["ms"] = round((time.perf_counter() - started) * 1000)
        body["lookup_test"] = test
    if request.GET.get("trackers"):
        # The largest tables, to know where a slow lookup can come from.
        body["trackers"] = list(tracker_rows.values("tracker__kb__slug").annotate(
            rows=Count("pk"), done=Count("pk", filter=Q(status="done"))).order_by("-rows")[:10])
    from .tracker_query import check_report
    body["checks"] = check_report()  # 来源核对：多少答案被留下复用，多少次没有再读行
    # 登录后的请求在应用里用了多久、哪条查询最慢（见 fos_rag/request_timing.py）；现在写锁要等多久；
    # 后台里会用模型的工作。页面慢或问答不动时，先看这三样。
    from fos_rag import request_timing
    body["requests"] = request_timing.report()
    body["write_lock_ms"] = _write_lock_ms()
    body["background"] = _background_work(libraries, tracker_rows)
    return JsonResponse(body)


def _derive_unique_slug(original_name: str) -> str:
    """从名称派生一个合法、全局唯一、ASCII 的 slug。

    纯中文名没有 ASCII 部分，用短 hash 保证可区分（比全部塌成 "doc" 好）。
    """
    stem = Path(original_name).stem
    ascii_part = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    tokens = re.findall(r"[A-Za-z0-9]+", ascii_part)
    if tokens:
        base = "-".join(t.lower() for t in tokens)
    else:
        # 无 ASCII（纯中文等）：用名字的短 hash 保证不同名不撞
        import hashlib
        base = "kb-" + hashlib.md5(original_name.encode("utf-8")).hexdigest()[:8]
    base = re.sub(r"-{2,}", "-", base).strip("-")[:60] or "kb"
    from .models import DocumentCleanup
    pending = DocumentCleanup.objects.filter(completed_at__isnull=True)
    if not KnowledgeBase.objects.filter(slug=base).exists() and not pending.filter(kb_slug=base).exists():
        return base
    used = set(KnowledgeBase.objects.filter(slug__startswith=base + "-").order_by().values_list("slug", flat=True))
    used.update(pending.filter(kb_slug__startswith=base + "-").values_list("kb_slug", flat=True))
    used.add(base)
    slug, n = base, 2
    while slug in used:
        slug = f"{base}-{n}"
        n += 1
    return slug


def _record_upload_context(kb, tracker):
    from hashlib import blake2s
    from . import archive_tracker
    from .tracker_sheets import readable_sheets

    # Designs can start or stop accepting new documents without a raw schema change.
    raw = extraction_fields(kb, tracker)
    designs = readable_sheets(tracker.sheets.filter(auto_include=True, definition__source="documents"))
    designed = [field["label"] for sheet in designs for field in sheet.definition["fields"]]
    project_tracker = archive_tracker.enabled(kb.pk)
    schema = blake2s(repr((raw, designed, project_tracker)).encode(), digest_size=12).hexdigest()
    return {"upload_key": uuid.uuid4(), "upload_schema": schema, "has_design_fields": bool(designed),
            "project_tracker": project_tracker,
            "has_raw_fields": bool(raw), "extraction_fields": list(dict.fromkeys(raw + designed))}


def _record_upload_options(context):
    from django.template.loader import render_to_string
    return render_to_string("kb/_record_upload_options.html", context)


def _group_document_url(kb, item_id):
    """Locate a saved upload group, including its current folder on a retry or an old link."""
    from django.urls import reverse
    from .models import DocumentPlacement

    url = reverse("kb:manage_detail", args=[kb.slug])
    folder = DocumentPlacement.objects.filter(folder__kb=kb, item_id=item_id).values_list("folder_id", flat=True).first()
    if folder:
        url += f"?folder={folder}"
    return f"{url}#document-record-{item_id}"


def _visible_upload_rows(kb, user):
    """Manual upload groups with every source visible, even if the tracker now lists projects."""
    from .models import TrackerRow
    from .tracker_items import visible_uploads

    return TrackerRow.objects.filter(visible_uploads(_scope_docs(kb, user)), tracker__kb=kb,
                                     tracker__enabled=True, item__tracker__kb=kb, item__project__isnull=True)


def _upload_destination(kb, user, ids, *, from_list=False):
    from django.urls import reverse
    from . import archive_tracker

    # Project trackers only publish project rows. Upload groups still exist in Documents.
    project_tracker = archive_tracker.enabled(kb.pk)
    documents = reverse("kb:manage_detail", args=[kb.slug])
    if from_list:
        return documents, project_tracker
    tracker = reverse("kb:tracker", args=[kb.slug])
    if len(ids) != 1:
        return (documents if project_tracker else tracker), project_tracker
    row_id = _visible_upload_rows(kb, user).filter(item_id=ids[0]).values_list("pk", flat=True).first()
    if row_id is None:
        # A retry can refer to a previously saved group whose row is no longer visible.
        return documents, project_tracker
    if project_tracker:
        return _group_document_url(kb, ids[0]), True
    return f"{tracker}?record={row_id}#record-{row_id}", False


def _scope_docs(kb: KnowledgeBase,user=None, *, include_disabled=False):
    """文件夹 → 其下所有子文档库的文档（扁平）；文档库 → 自身文档。

    过滤用浏览范围（可读 ∪ 可写）：「通用」库对本部门外的账号只读，但文档列表
    照常可见；全局管理员写范围不限部门，也要能看到自己管理的库。写入口
    （重命名/重试/删除等）各自走 can_manage_kb，不依赖这里。
    """
    if kb.is_folder:
        child_ids = kb.children.filter(is_folder=False).order_by().values("id")
        docs = Document.objects.filter(kb_id__in=child_ids)
    else:
        docs = kb.documents.all()
    if user is not None:
        from . import access
        docs=docs.filter(access.visible_q(user,'kb__'))
    if not include_disabled:
        docs = docs.exclude(status=Document.Status.DISABLED)
    return docs.exclude(status=Document.Status.SUPERSEDED).exclude(kb__slug__startswith='syncitem-',status__in=['pending','ocr','indexing','failed'])


def _feed_owned_child_ids(kb: KnowledgeBase, user=None) -> set:
    """Child libraries whose documents are controlled by a feed run."""
    from .models import FeedRecord
    ids = _scope_kb_ids(kb, user)
    linked = FeedRecord.objects.filter(kb_id__in=ids).values_list('kb_id', flat=True)
    legacy = KnowledgeBase.objects.filter(pk__in=ids, slug__startswith='syncitem-').values_list('pk', flat=True)
    ids_managed = set(linked) | set(legacy)
    if kb.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        from .models import SharePointFile
        pairs = SharePointFile.objects.filter(source__kb_id=kb.parent_id or kb.pk).values_list("current__kb_id", "pending__kb_id")
        ids_managed.update(pk for pair in pairs for pk in pair if pk)
    return ids_managed


def _feed_owned_document(doc: Document, *, include_folder_sync=True) -> bool:
    from .models import FeedRecord
    if include_folder_sync and doc.kb.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        from .models import SharePointFile
        if SharePointFile.objects.filter(Q(current=doc) | Q(pending=doc)).exists():
            return True
    return (doc.kb.slug.startswith('syncitem-')
            or FeedRecord.objects.filter(kb_id=doc.kb_id).exists())


def _scope_kb_ids(kb: KnowledgeBase,user=None) -> list:
    """文件夹 → [自身(不挂文档)] ∪ 子库 id 列表（用于按 id 找文档）；
    文档库 → [自身 id]。同样用浏览范围（可读 ∪ 可写），调用方的写权限自己卡。"""
    if kb.is_folder:
        from . import access
        children=kb.children.filter(is_folder=False)
        if user is not None:children=children.filter(access.visible_q(user))
        return list(children.values_list('id',flat=True))
    return [kb.id]


@login_required
@require_http_methods(["POST"])
@transaction.atomic
def doc_page_embed(request, slug, doc_id):
    """切换文档的视觉文档模式（图纸或图片型 PDF：整页视觉入库）。

    开启 → 后台线程渲染每页 + 多模态嵌入 + 写溯源；关闭 → 提交后删除全部
    整页块（向量 + 溯源行）。权限与 doc_desc_update 一致。
    """
    from . import access as kb_access
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    doc = get_object_or_404(Document.objects.select_for_update(), id=doc_id, kb__in=_scope_kb_ids(kb, request.user))
    if not kb_access.can_manage_kb(request.user,doc.kb):
        raise Http404
    if doc.status == Document.Status.DISABLED:
        return JsonResponse({"ok":False,"message":"请先重新启用文档。"}, status=409)
    enable = (request.POST.get("enable") or "").strip() == "1"

    if doc.file_type != "pdf":
        return JsonResponse({"ok": False, "message": "仅 PDF 文档支持视觉模式"})
    if enable == doc.page_embed:
        return JsonResponse({"ok": True, "message": "状态未变化", "chunk_count": doc.chunk_count})

    if enable:
        from .pipeline import _page_embed_async
        doc.page_embed = True
        doc.media_revision += 1
        doc.save(update_fields=["page_embed", "media_revision", "updated_at"])
        transaction.on_commit(lambda: _page_embed_async(str(doc.id)))
        return JsonResponse({"ok": True, "message": "已开启视觉模式，页面向量后台生成中"})

    from .pipeline import _remove_page_chunks, process_document_async
    start_ocr = doc.visual_album
    from .models import ChunkProvenance
    from . import media_coverage
    n = ChunkProvenance.objects.filter(document=doc, chunk_id__startswith=f"page-{doc.pk}-").count()
    doc.page_embed = False
    doc.media_revision += 1
    # Do not take the vector lock while holding a DB lock. A late writer is
    # fenced by media_revision, and retrieval stops at this transaction's commit.
    transaction.on_commit(lambda: _remove_page_chunks(doc.kb.slug, doc.id, revision=doc.media_revision), robust=True)
    old = doc.media_coverage
    doc.media_coverage = media_coverage.coverage(old.get("images", 0), old.get("indexed", 0),
                                                attempts=old.get("attempts", 0))
    doc.media_retry_at = media_coverage.due(doc.media_coverage)
    doc.chunk_count = max(0, doc.chunk_count - old.get("rendered", n))
    fields = ["page_embed", "chunk_count", "media_revision", "media_coverage", "media_retry_at", "updated_at"]
    if start_ocr:
        doc.status = Document.Status.PENDING
        doc.stage_detail = "等待 OCR 正文识别"
        fields.extend(["status", "stage_detail"])
    doc.save(update_fields=fields)
    _recount(doc.kb)
    if start_ocr:
        transaction.on_commit(lambda: process_document_async(doc.pk))
        return JsonResponse({"ok": True, "queued": True, "message": "已加入 OCR 正文识别队列。"})
    return JsonResponse({"ok": True, "message": f"已关闭视觉模式（移除 {n} 个整页块）",
                         "chunk_count": doc.chunk_count})


def _recount(kb: KnowledgeBase) -> None:
    """重算一个（子/顶层）库的 doc_count/chunk_count（仅 completed 文档）。"""
    docs = kb.documents.filter(status=Document.Status.COMPLETED)
    kb.doc_count = docs.count()
    kb.chunk_count = sum(d.chunk_count for d in docs)
    kb.save(update_fields=["doc_count", "chunk_count", "updated_at"])


@login_required
@require_POST
def doc_spreadsheet_mode(request, slug, doc_id):
    from . import access
    from .spreadsheet_rows import change_document
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not access.can_manage_kb(request.user, kb):
        raise Http404
    doc = get_object_or_404(Document.objects.select_related('kb__parent'), pk=doc_id,
                            kb__in=_scope_kb_ids(kb, request.user))
    if not access.can_manage_kb(request.user, doc.kb):
        raise Http404
    try:
        count = change_document(doc, request.POST.get('spreadsheet_mode'))
    except ValueError as exc:
        return JsonResponse({'ok': False, 'message': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'queued': count})


@retry_on_db_lock()
def _create_manual_document(kb: KnowledgeBase, upload, user,
                            page_embed: bool | None = None, *, child_slug=None, spreadsheet_mode="", split_pdf_reports=False,
                            folder_id="") -> Document:
    """把文件上传到指定知识库；文件夹库自动创建隔离的子文档库。

    page_embed：视觉文档模式（图纸或图片型 PDF）——PDF 每页渲染成图入多模态
    向量库，OCR 文字少的图纸页也能被自然语言搜到。
    """
    from django.core.files.base import File
    from django.core.files.uploadedfile import TemporaryUploadedFile

    fname = Path(upload.name).name
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    from .spreadsheet_rows import SPREADSHEET_TYPES, checked_mode, is_table_query_kb
    spreadsheet_mode = checked_mode(spreadsheet_mode) if ext in SPREADSHEET_TYPES else ""
    table_query = is_table_query_kb(kb)
    if kb.purpose == KnowledgeBase.Purpose.DRAWINGS:
        if ext not in {"pdf", "png", "jpg", "jpeg", "webp", "pptx"}:
            raise ValueError("工程图纸支持 PDF、PNG、JPG、WebP 和含图纸图片的 PPTX。")
        if split_pdf_reports:
            raise ValueError("工程图纸按图页识别，无需拆分报告。")
    if split_pdf_reports and (ext != "pdf" or table_query or kb.purpose == KnowledgeBase.Purpose.GALLERY):
        raise ValueError("按报告分别登记仅适用于文档知识库中的 PDF。")
    if page_embed is None:
        page_embed = kb.default_page_embed
    if table_query and ext not in {"csv", "tsv", "xlsx", "xlsm"}:
        raise ValueError("表格查询库仅支持 Excel（XLSX/XLSM）和 CSV/TSV；其他资料请上传到文档知识库。")
    if kb.purpose == KnowledgeBase.Purpose.GALLERY and ext not in {"jpg", "jpeg", "png", "webp", "pdf"}:
        raise ValueError("支持 JPG、PNG、WebP 照片和 PDF 图册。")
    from .tracker_archives import MANUAL_FILE_TYPES
    if ext not in MANUAL_FILE_TYPES:
        if ext == "doc":
            raise ValueError("请将旧版 Word .doc 文件另存为 .docx 后上传。")
        if ext == "xls":
            raise ValueError("请将旧版 Excel .xls 文件另存为 .xlsx 后上传。")
        raise ValueError("支持 PDF、Word（DOCX）、PowerPoint（PPT/PPTX）、Excel（XLSX/XLSM）、CSV/TSV、邮件（EML/MSG）、Markdown、TXT 和图片（JPG/PNG/WebP）。")

    from .document_formats import PPT_MAX_BYTES, PPT_SIZE_ERROR, PRESENTATION_TYPES
    if ext in PRESENTATION_TYPES and upload.size > PPT_MAX_BYTES:
        raise ValueError(PPT_SIZE_ERROR)

    # 展示名保留最后一个扩展名（包括原始大小写）。存储路径独立于文件名长度和点号数量。
    if len(fname) > 255:
        suffix = fname[fname.rfind("."):]
        fname = fname[:255 - len(suffix)] + suffix
    doc = Document(
        id=uuid.uuid4(), kb=kb, uploaded_by=user, original_name=fname,
        file_type=MANUAL_FILE_TYPES[ext],
        spreadsheet_mode=spreadsheet_mode,
        split_pdf_reports=split_pdf_reports,
        page_embed=bool(page_embed) and MANUAL_FILE_TYPES[ext] == "pdf",
        status=Document.Status.PENDING,
    )
    storage_name = f"{doc.id.hex}.{ext}"
    if child_slug and child_slug.startswith("spfile-"):
        revision = re.match(r"sharepoint/([0-9a-fA-F]{32})/", upload.name)
        if revision:
            # clean_interrupted_revision 依靠此目录前缀识别同步文件。
            storage_name = f"sharepoint/{revision[1]}/{doc.id.hex[:12]}.{ext}"

    # 文件系统默认会移走临时上传文件。用分块读写保留源文件，数据库锁冲突时可重试。
    if isinstance(upload, TemporaryUploadedFile):
        upload = File(upload)
    doc.file.save(storage_name, upload, save=False)
    try:
        with transaction.atomic():
            if kb.is_folder:
                doc.kb = KnowledgeBase.objects.create(
                    name=fname[:80],
                    slug=child_slug or _derive_unique_slug(fname),
                    is_folder=False,
                    parent=kb,
                    category=kb.category,
                    table_query=table_query, purpose=kb.purpose, default_page_embed=kb.default_page_embed,
                    department=kb.department,  # 子库继承父库部门，保持检索可见性一致
                    created_by=user,
                )
            doc.save()
            if folder_id:
                from .document_folders import upload_folder
                from .models import DocumentPlacement
                DocumentPlacement.objects.create(folder=upload_folder(kb, folder_id), document=doc)
    except Exception:
        try:
            doc.file.delete(save=False)
        except Exception:
            logger.exception("上传回滚时清理文件失败 doc=%s", doc.pk)
        raise
    return doc


_is_staff = user_passes_test(lambda u: u.is_staff)
_is_manager = user_passes_test(lambda u: getattr(u,'is_authenticated',False) and getattr(u,'is_active',False))


def _mgr_role(u) -> bool:
    from accounts.models import UserProfile, user_role
    return user_role(u) == UserProfile.Role.DEPT_ADMIN


# ------------------------------------------------------------------
# 管理页面（共享库管理员，或个人知识库的创建者）
# ------------------------------------------------------------------
def _apply_shared_departments(request, kb):
    """按表单设置共享部门（多选，仅全局管理员；「通用」全员可见故排除）。

    复选框未勾选不发包，靠 shared_departments_present 隐藏域识别「表单带了这一节」；
    未带时不动现有共享设置。返回错误信息或 None。
    """
    from . import access as kb_access
    # 访问范围不是「部门」时共享无意义（通用=全员可见、个人=仅创建者）：
    # 前端已把这一节隐藏并禁用（不发包），这里对任何保存兜底清空遗留共享。
    if kb.access_level != "department":
        if kb.shared_department_names:
            kb.shared_departments.set([], clear=True)
        return None
    if request.POST.get("shared_departments_present") != "1":
        return None
    if not kb_access.is_global_admin(request.user):
        return "共享部门仅全局管理员可设置。"
    names = [n.strip() for n in request.POST.getlist("shared_departments") if n.strip()]
    pool = set(kb_access.all_departments())
    bad = [n for n in names if n not in pool]
    if bad:
        return f"未知部门：{'、'.join(bad)}"
    from .models import DEPARTMENT_GENERAL
    names = [n for n in dict.fromkeys(names) if n != DEPARTMENT_GENERAL]
    from accounts.models import Department
    kb.shared_departments.set(Department.objects.filter(name__in=names), clear=True)
    return None


def _catalog_kind(kb):
    if kb.folder_provider == "local":
        return "folder-plus", "本机文件夹"
    if kb.folder_provider == "outlook":
        return "outlook", "Outlook 邮箱"
    if kb.folder_provider == "onedrive":
        return "onedrive", "OneDrive 文件夹"
    if kb.folder_provider == "share":
        return "network", "共享文件夹"
    if kb.folder_provider == "sharepoint" or kb.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        return "sharepoint", "SharePoint 文件夹"
    if kb.category == "business":
        icon, label = "database-zap", "业务数据"
    elif kb.table_query:
        icon, label = "table", "表格查询"
    else:
        icon = {KnowledgeBase.Purpose.RECORDS: "records", KnowledgeBase.Purpose.SHEETS: "table",
                KnowledgeBase.Purpose.GALLERY: "gallery"}.get(kb.purpose, "book-open-text")
        label = kb.get_purpose_display() or "手册库"
    return ("automation" if kb.auto_collected else icon), label


@_is_manager
@login_required
@sensitive_post_parameters("sp_secret", "sp_token", "sp_list_url", "sp_content_url", "ol_sender", "ol_subject", "local_binding")
def manage_list(request):
    """统一资料上传中心 + 手册库管理。

    手册上传进指定手册库；业务表按类型导入结构化数据层。
    """
    from . import access as kb_access
    if request.method == "POST":
        action = (request.POST.get("action") or "create_kb").strip()

        if action == "create_kb":
            name = request.POST.get("name", "").strip()
            department = (request.POST.get("department") or "").strip()
            from django.db import transaction
            from .library_setup import library_settings
            from .models import KbTracker
            slug = ""
            try:
                options, fields = library_settings(request.POST)
                level = request.POST.get("access_level")
                if not level and options["purpose"] == KnowledgeBase.Purpose.SHAREPOINT:
                    level = "individual"
                scope = kb_access.creation_fields(request.user, level, department)
                if not name or len(name) > 80:
                    raise ValueError("请填写不超过 80 个字符的知识库名称。")
                with transaction.atomic():
                    description = (request.POST.get("description") or "").strip()[:200]
                    kb_new = KnowledgeBase.objects.create(
                        name=name, slug=_derive_unique_slug(name),
                        description=description, description_state=DescriptionState.MANUAL if description else DescriptionState.WAITING,
                        created_by=request.user, is_folder=True, **options, **scope,
                    )
                    if group_id := request.POST.get("catalog_group"):
                        from .models import KnowledgeBaseGroup
                        if not group_id.isascii() or not group_id.isdigit() or len(group_id) > 18:
                            raise ValueError("分组已更新，请重新打开后再编辑。")
                        group = KnowledgeBaseGroup.objects.select_for_update().filter(user=request.user, pk=int(group_id)).first()
                        if group is None:
                            raise ValueError("分组已更新，请重新打开后再编辑。")
                        group.libraries.add(kb_new)
                        group.revision += 1
                        group.save(update_fields=["revision"])
                    shared_error = _apply_shared_departments(request, kb_new)
                    if shared_error:
                        raise ValueError(shared_error)
                    if request.POST.get("purpose") == "local":
                        from .local_folders import create
                        local_source = create(kb_new, request.POST)
                    elif kb_new.purpose == KnowledgeBase.Purpose.SHAREPOINT:
                        from .sharepoint_views import configure
                        configure(kb_new, request.POST, request.user)
                    if fields or kb_new.table_query or kb_new.purpose == KnowledgeBase.Purpose.RECORDS:
                        new_tracker = KbTracker.objects.create(kb=kb_new, enabled=True, fields=fields, schema_version=1 if fields else 0)
                        if kb_new.purpose == KnowledgeBase.Purpose.RECORDS and request.POST.get("tracker_references"):
                            from .tracker_reference_config import from_form, save
                            new_tracker = save(new_tracker, request.user, from_form(request.POST))
                slug = kb_new.slug
                ok, msg = True, "知识库已创建。"
                if fields and request.POST.get("suggest_layout") == "1":
                    from .tracker_layout import recommend_initial
                    if not recommend_initial(request.user, new_tracker):
                        msg += "EnGenie 暂时无法推荐布局，可在「调整布局」中重试。"
            except ValueError as exc:
                ok, msg = False, str(exc)
            if ok and kb_new.purpose == KnowledgeBase.Purpose.SHAREPOINT:
                from django.urls import reverse
                url = reverse("kb:sharepoint_settings", args=[slug])
                if request.headers.get("x-requested-with") == "XMLHttpRequest":
                    result = {"ok": True, "message": msg, "slug": slug, "url": url}
                    if request.POST.get("purpose") == "local":
                        result["local_source"] = local_source.pk
                    return JsonResponse(result)
                return redirect(url)
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": ok, "message": msg, "slug": slug}, status=200 if ok else 400)
            (messages.success if ok else messages.error)(request, msg)

        elif action == "upload_manual":
            kb = KnowledgeBase.objects.filter(
                slug=(request.POST.get("kb_slug") or "").strip(),
                parent__isnull=True,
            ).first()
            files = request.FILES.getlist("file")
            if not kb:
                messages.error(request, "请选择手册要归入的手册库。")
            elif not files:
                messages.error(request, "请选择要上传的手册文件。")
            elif not kb_access.uploadable_kbs(request.user).filter(pk=kb.pk).exists():
                messages.error(request, "没有权限向该知识库上传。")
            else:
                try:
                    from .tracker_archives import is_zip
                    if any(is_zip(file) for file in files):
                        if request.POST.get("split_pdf_reports") == "1":
                            raise ValueError("请分别上传需要按报告拆分的 PDF。")
                        from .tracker_items import upload as upload_items
                        vision = request.POST["page_embed"] == "on" if "page_embed" in request.POST else None
                        ids = upload_items(kb, request.user, files, request.POST, vision)
                        target, _ = _upload_destination(kb, request.user, ids)
                        return redirect(target)
                    docs = _save_individual_uploads(kb, request.user, files, request.POST)
                    messages.success(request, f"已上传手册「{docs[0].original_name}」，正在后台处理。" if len(docs) == 1
                                     else f"已上传 {len(docs)} 份文档，正在后台处理…")
                except ValueError as exc:
                    messages.error(request, str(exc))

        elif action == "upload_structured":
            if not kb_access.is_manager(request.user):raise Http404("无权导入公共数据")
            from .structured_data import FIELD_LABELS, StructuredDataError, import_structured_dataset
            upload = request.FILES.get("file")
            kind = (request.POST.get("kind") or "").strip()
            if not upload:
                messages.error(request, "请选择 CSV 或 XLSX 文件。")
            else:
                try:
                    dataset = import_structured_dataset(upload, kind, request.user)
                    mapped = "、".join(
                        label for key, label in FIELD_LABELS.items() if key in dataset.mapping
                    ) or "未识别到标准关联字段（原始列已保留）"
                    messages.success(
                        request,
                        f"已导入 {dataset.source_name}：{dataset.row_count} 行；识别字段：{mapped}。",
                    )
                except StructuredDataError as exc:
                    messages.error(request, str(exc))
        return redirect("kb:manage_list")

    # 顶层库（文件夹 + 独立文档库）扁平渲染；子库对用户透明，不单独展示。
    # 可见范围 = 可读 ∪ 可写。两者分开展示：能管的库走主分类卡片（手册库 / 业务数据），
    # 只能看的公共库（典型 = 其它部门看到的「通用」库）沉到页面底部一条弱化的列表，
    # 写入口一律不给（视图在写端点再卡一次 can_manage_kb）。
    _visible = kb_access.visible_kbs(request.user)
    from .catalog_groups import group_context
    grouping = group_context(request.user, request.GET.get("group", ""), _visible)
    catalog = grouping["group_libraries"] if grouping["active_group"] else _visible
    _visible_pks = [kb.pk for kb in catalog]
    _uploadable = set(kb_access.uploadable_kbs(request.user).filter(pk__in=_visible_pks).values_list("pk", flat=True))
    from .models import KnowledgeBasePin
    _pinned_rank = {kb_id: rank for rank, kb_id in enumerate(
        KnowledgeBasePin.objects.filter(user=request.user, kb_id__in=_visible_pks)
        .order_by('-created_at', '-pk').values_list('kb_id', flat=True))}
    from django.db.models import Count, Q
    from django.db.models import Sum
    folders = [kb.pk for kb in catalog if kb.is_folder and kb.category != 'business']
    child_counts = dict(KnowledgeBase.objects.filter(parent_id__in=folders, is_folder=False)
                        .filter(kb_access.visible_q(request.user)).order_by().values('parent_id')
                        .annotate(total=Sum('doc_count')).values_list('parent_id', 'total'))
    _business_rows = {kb.pk: kb.business_row_count for kb in
                      KnowledgeBase.objects.filter(pk__in=_visible_pks, category='business')
                      .annotate(business_row_count=Count(
                          'tracker__rows', filter=Q(tracker__rows__status='done')))}
    _auto_kbs = set(KnowledgeFeed.objects.filter(kb_id__in=_visible_pks).values_list('kb_id', flat=True))
    upload_targets = set(kb_access.file_upload_libraries().filter(pk__in=_uploadable).values_list('pk', flat=True))
    digest_roots = set(KnowledgeBase.objects.filter(pk__in=_visible_pks,
        tracker__report_plans__writes_tracker=True).values_list('pk', flat=True))
    from .archive import supported as archive_supported
    from .models import ArchivePolicy
    # A library whose smart archive is on is opened on that tab.
    _archive_on = set(ArchivePolicy.objects.filter(kb_id__in=_visible_pks, enabled=True).values_list('kb_id', flat=True))
    pinned_kbs, kbs, business_kbs, read_kbs = [], [], [], []
    for kb in catalog:
        kb.can_upload = kb.pk in _uploadable
        kb.opens_archive = kb.pk in _archive_on and archive_supported(kb)
        kb.accepts_upload = kb.pk in upload_targets
        kb.business_row_count = _business_rows.get(kb.pk, 0)
        kb.list_doc_count = child_counts.get(kb.pk, 0) if kb.is_folder else kb.doc_count
        kb.auto_collected = kb.pk in _auto_kbs
        kb.catalog_icon, kb.catalog_kind = _catalog_kind(kb)
        if kb.pk in digest_roots:
            kb.catalog_kind = '跨库分析追踪表'
        kb.source_kind = ('digest' if kb.pk in digest_roots else kb.folder_provider or
                          ('feed' if kb.auto_collected else 'upload'))
        kb.content_kind = ('spreadsheets' if kb.table_query else 'records' if kb.category == 'business'
                           else 'documents' if kb.purpose == 'sharepoint' else kb.purpose or 'documents')
        kb.is_pinned = kb.pk in _pinned_rank
        if kb.is_pinned:
            pinned_kbs.append(kb)
        elif not kb.can_upload:
            read_kbs.append(kb)
        elif kb.category == 'business':
            business_kbs.append(kb)
        else:
            kbs.append(kb)
    pinned_kbs.sort(key=lambda kb: _pinned_rank[kb.pk])
    from .models import PersonalEntraConnection, StructuredDataset
    datasets = StructuredDataset.objects.filter(active=True).order_by("kind", "-created_at")
    datasets = datasets.filter(Q(kb__in=_visible_pks) | (Q(kb__isnull=True) if kb_access.is_manager(request.user) else Q(pk__in=[])))
    context = {
        **grouping,
        "pinned_kbs": pinned_kbs,
        "can_cross_analyze": len(_visible) >= 2,
        "available_count": len(kbs) + len(business_kbs),
        "kbs": kbs,
        "business_kbs": business_kbs,
        "read_kbs": read_kbs,
        "datasets": datasets,
    }
    if request.GET.get("_fragment") == "catalog":
        context["is_global_admin"] = kb_access.is_global_admin(request.user)
        response = render(request, "kb/_catalog_panel.html", context)
        response["Cache-Control"] = "private, no-store"
        return response
    from .library_setup import PURPOSE_HINTS
    return render(request, "kb/manage_list.html", {
        "personal_entra": PersonalEntraConnection.objects.filter(user=request.user).exists(),
        "library_purposes": [(purpose.value, purpose.label, hint) for purpose, hint in PURPOSE_HINTS.items()] + [
            ("outlook", "Outlook 邮箱", "通过 Power Automate 定时同步工作邮箱或共享邮箱的邮件正文和附件。"),
            ("local", "监控本机文件夹", "从这台电脑选择文件夹，自动同步新增和修改的文件，支持远程部署。")],
        "kb_shared": [],
        **context,
        "dataset_kinds": StructuredDataset.Kind.choices,
        **kb_access.access_form_fields(request.user),
    })


def _tracker_configuration(tracker):
    from .tracker_subtables import specs
    return {"fields_text": "\n".join(f["label"] for f in tracker.fields if not f.get("spreadsheet")),
            "subtable_specs": specs(tracker.fields), "instruction_text": tracker.instruction}


def _save_individual_uploads(kb, user, files, post):
    """A multi-file POST must save every selected document or roll back the batch."""
    from contextlib import nullcontext
    from .archive import remember_path
    from .pipeline import process_document_async

    created = []
    # The regular browser queue sends one document at a time. Let the existing
    # single-file helper write the file before acquiring SQLite's write lock.
    batch = len(files) > 1
    try:
        with transaction.atomic() if batch else nullcontext():
            for upload in files:
                doc = _create_manual_document(
                    kb, upload, user,
                    page_embed=post["page_embed"] == "on" if "page_embed" in post else None,
                    spreadsheet_mode=post.get("spreadsheet_mode", ""),
                    folder_id=post.get("document_folder", ""),
                    split_pdf_reports=post.get("split_pdf_reports") == "1")
                created.append(doc)
                if post.get("relative_path"):
                    remember_path(kb, doc, post["relative_path"])
    except Exception:
        if not batch:
            raise
        for doc in created:
            try:
                doc.file.storage.delete(doc.file.name)
            except OSError:
                logger.exception("上传回滚时清理文件失败 doc=%s", doc.pk)
        raise
    # One wake-up drains all persisted pending documents, including this batch.
    process_document_async(created[0].pk)
    return created


def _library_editor_fields(user, kb, tracker):
    from . import access as kb_access
    return {
        "kb_shared": kb.shared_department_names,
        "active_field_options": field_options(kb, tracker),
        "active_fields_all": kb.active_fields is None,
        **kb_access.access_form_fields(user, kb),
    }


@_is_manager
@login_required
def manage_detail(request, slug):
    """知识库详情。

    对用户而言：一个库（文件夹或文档库）就是一个能直接上传/查看文档的地方。
    - 文档库：文档直接挂上来（每库一个 Chroma collection）。
    - 文件夹：上传时系统背后自动为该文档建一个子文档库（每文档独占 collection，
      保持检索隔离），用户只看到文档列表，无需感知「子库」。
    """
    from . import access as kb_access
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.kb_accessible(request.user, kb):
        raise Http404("知识库不存在")
    # 只读库（如其它部门看到的「通用」库）：列表与文档照常看，
    # 本视图的上传与各独立写端点仍逐个卡 can_manage_kb。
    can_manage = kb_access.can_manage_kb(request.user, kb)

    can_upload = can_manage or kb_access.uploadable_kbs(request.user).filter(pk=kb.pk).exists()
    from .tracker_items import TrackerUnavailable, accepts_items, appendable_rows
    # ---------- 上传：所有文件保留在用户选择的知识库 ----------
    # 结构化业务数据导入保留独立入口，不再因文件扩展名自动切换流程。
    if request.method == "POST" and (request.FILES.get("file") or "record_transfer" in request.POST):
        if not can_upload:
            denied = "该知识库为只读（通用库由全局管理员维护），无法上传。"
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "message": denied}, status=403)
            messages.error(request, denied)
            return redirect("kb:manage_detail", slug=slug)
        is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
        try:
            from .tracker_archives import is_zip
            files = request.FILES.getlist("file")
            if ("record_transfer" in request.POST or request.POST.get("record_mode", "individual") != "individual"
                    or any(is_zip(file) for file in files)):
                if request.POST.get("split_pdf_reports") == "1":
                    raise ValueError("请分别上传需要按报告拆分的 PDF。")
                vision = request.POST["page_embed"] == "on" if "page_embed" in request.POST else None
                if "record_transfer" in request.POST:
                    from .record_uploads import transfer
                    progress = transfer(kb, request.user, request.POST, request.FILES.getlist("part"), vision)
                    if "item_id" not in progress:
                        return JsonResponse({"ok": True, **progress})
                    ids = [progress["item_id"]]
                else:
                    from .tracker_items import upload as upload_items
                    ids = upload_items(kb, request.user, files, request.POST, vision)
                from_list = request.POST.get("record_mode") == "append" and request.POST.get("target_document")
                target, project_tracker = _upload_destination(kb, request.user, ids, from_list=from_list)
                if is_ajax:
                    return JsonResponse({"ok": True, "item_id": ids[0], "item_ids": ids, "record_url": target,
                                         "project_tracker": project_tracker})
                return redirect(target)
            docs = _save_individual_uploads(kb, request.user, files, request.POST)
            msg = (f"已上传「{docs[0].original_name}」，正在后台处理…" if len(docs) == 1
                   else f"已上传 {len(docs)} 份文档，正在后台处理…")
            if is_ajax:
                return JsonResponse({"ok": True, "doc_id": str(docs[0].pk),
                                     "doc_ids": [str(doc.pk) for doc in docs], "message": msg})
            messages.success(request, msg)
        except (ValueError, OperationalError) as exc:
            busy = is_lock_error(exc) if isinstance(exc, OperationalError) else str(exc) == BUSY_MESSAGE
            if isinstance(exc, OperationalError) and not busy:
                raise
            message = BUSY_MESSAGE if busy else str(exc)
            if is_ajax:
                result = {"ok": False, "message": message, "retryable": busy}
                if isinstance(exc, TrackerUnavailable):
                    result["group_records"] = False
                return JsonResponse(result, status=503 if busy else 200)
            messages.error(request, message)
        if request.GET.get("view") == "documents":
            return redirect(request.path + "?view=documents")
        return redirect("kb:manage_detail", slug=slug)

    # A staged upload can outlive a tracker change in another tab.
    tracker = getattr(kb, "tracker", None)
    item_upload = can_upload and accepts_items(kb, tracker)
    upload_context = _record_upload_context(kb, tracker) if item_upload else {}
    if request.method == "GET" and request.GET.get("upload_options") == "1":
        if item_upload == (request.GET.get("shown") == "1") and (
                not item_upload or request.GET.get("schema") == upload_context["upload_schema"]):
            response = HttpResponse(status=204)
        else:
            html = _record_upload_options(upload_context) if item_upload else ""
            response = JsonResponse({"record_options_html": html, "tracker_enabled": bool(tracker and tracker.enabled)})
        response["Cache-Control"] = "private, no-store"
        return response

    # ---------- GET：渲染 ----------
    digest_plan_id = (tracker.report_plans.filter(writes_tracker=True, created_by=request.user)
                      .values_list("pk", flat=True).first()) if tracker and kb.category == "business" else None
    if request.method == "GET" and digest_plan_id and request.GET.get("view") != "documents":
        return redirect("kb:tracker", slug=kb.slug)
    engine = kb.engine_mode
    document_feed = engine == "documents"
    can_manage_contributors = kb_access.can_manage_contributors(request.user, kb)
    if engine and not ((digest_plan_id or document_feed) and request.GET.get("view") == "documents"):
        from .models import TrackerRow
        from .tracker_items import status_summary
        from .tracker_sheets import sheet_catalog
        counts = {}
        if document_feed:
            if tracker and (tracker.enabled or can_manage):
                counts, _ = status_summary(_editable_tracker_rows(tracker, kb, request.user).filter(feed__isnull=True))
            total_rows = counts.get("done", 0)
        else:
            total_rows = TrackerRow.objects.filter(feed__kb=kb, status=TrackerRow.Status.DONE).count()
            if can_manage and tracker and tracker.enabled:
                from .feed_extraction import recover_stalled, with_progress
                recover_stalled(tracker)
                counts, _ = status_summary(with_progress(tracker.rows.filter(feed__kb=kb, status="done")),
                                            state="extraction_state", stamp="extraction_stamp")
                counts.pop("proposed")
        return render(request, "kb/manage_feed_detail.html", {
            "kb": kb, "feeds": kb.feeds.order_by("created_at"),
            "is_document_feed": document_feed, "is_record_feed": not document_feed,
            "tracker": tracker, "total_rows": total_rows,
            "tracker_rows_count": counts.get("all", 0), "status_counts": counts,
            "selected_status": request.GET.get("status") if request.GET.get("status") in counts else "all",
            "tracker_fields": inherited_fields(tracker), "extraction_fields": extraction_fields(kb, tracker),
            "has_tracker_rows": bool(tracker and (tracker.enabled or can_manage) and tracker.has_fields_or_items),
            "tracker_enabled": bool(tracker and tracker.enabled), "tracker_designs": sheet_catalog(tracker, can_manage),
            "can_manage": can_manage,
            "can_manage_contributors": can_manage_contributors and (document_feed or kb.contributors.exists()),
            **(_tracker_configuration(tracker) if can_manage and tracker and tracker.enabled else {}),
            **_library_editor_fields(request.user, kb, tracker),
        })
    docs = _scope_docs(kb, request.user, include_disabled=can_manage)
    feed_owned_child_ids = _feed_owned_child_ids(kb, request.user)
    from .document_list import document_entries, entry_versions, list_needs_poll
    from .document_folders import filing
    from .sharepoint_views import mailbox_retry_count
    entries = document_entries(kb, docs, manager=request.user if can_manage else None)
    poll_cursor = ""
    if list_needs_poll(kb, entries):
        versions = entry_versions(entries, feed_owned_child_ids, can_manage)
        snapshot, _ = _document_poll_delta(request, kb, versions, "list")
        poll_cursor = snapshot["cursor"]
    _, chunks_total = kb.aggregate_counts()
    append_row = None
    append_doc = None
    if request.GET.get("append_to"):
        row_id = request.GET["append_to"]
        if not (can_manage and item_upload and row_id.isascii() and row_id.isdecimal()
                and len(row_id) <= 19 and 0 < int(row_id) < 2**63):
            raise Http404("找不到可以补充材料的记录。")
        append_row = get_object_or_404(appendable_rows(tracker, docs, request.user), pk=row_id)
    elif request.GET.get("append_document"):
        # Resolve the same visible, eligible entry as the in-page button, even when a
        # user followed a link from the reader for another member of the same group.
        append_doc = next((entry for entry in entries.values() if entry.append_name is not None
                           and any(str(d.pk) == request.GET["append_document"] for d in entry.sources)), None)
        if not append_doc:
            raise Http404("找不到可以补充材料的记录。")
    return render(request, "kb/manage_detail.html", {
        "kb": kb,
        "document_entries": entries.values(),
        "filing": filing(kb, entries) if not kb.parent_id else None,
        "document_poll_cursor": poll_cursor, "mail_retry_count": mailbox_retry_count(request.user, kb, entries),
        "feed_owned_child_ids": feed_owned_child_ids,
        "chunks_total": chunks_total,
        "can_upload": can_upload,
        "can_manage_contributors": can_manage_contributors,
        "tracker": tracker, "item_upload": item_upload, "append_row": append_row, "append_doc": append_doc, **upload_context,
        "is_document_feed": document_feed,
        "doc_list_count": len(entries),
        "can_manage": can_manage, "digest_plan_id": digest_plan_id,
        **_library_editor_fields(request.user, kb, tracker),
    })


@_is_manager
@login_required
def manage_delete(request, slug):
    """删除知识库（删 Chroma 目录 + DB 记录）。

    文件夹：级联删除所有子文档库（CASCADE）及其向量目录。
    幂等：库已不存在时不再 404，直接回列表并提示。
    """
    from . import access as kb_access
    kb = KnowledgeBase.objects.filter(slug=slug).first()
    if kb is None:
        messages.info(request, "该知识库不存在或已被删除。")
        return redirect("kb:manage_list")
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    if request.method == "POST":
        # 收集要清理向量目录的所有 slug：自身 + （文件夹的）所有子库
        slugs = [kb.slug]
        if kb.is_folder:
            slugs += list(kb.children.values_list("slug", flat=True))
        from . import keyword_index
        for s in slugs:
            from .retriever import reset_kb_collection
            reset_kb_collection(s)
            md_dir = Path(settings.MD_ROOT) / s
            if md_dir.exists():
                shutil.rmtree(md_dir, ignore_errors=True)
            # 关键词索引同步清理：slug 删除后可被回收，残留行会让已删内容
            # 「复活」（甚至泄露给回收了该 slug 的其它部门库）
            keyword_index.delete_kb(s)
        name = kb.name
        kb.delete()  # CASCADE 会删掉子库及其文档
        messages.success(request, f"知识库「{name}」已删除。")
    return redirect("kb:manage_list")


@_is_manager
@login_required
@require_http_methods(["POST"])
@transaction.atomic
def kb_rename(request, slug):
    """重命名知识库（名称 + 可选描述；slug 保持不变，避免迁移向量目录）。

    AJAX 优先：返回 JSON；非 AJAX 降级为重定向。
    部门管理员只能改本部门的库，且不能改库的部门归属。
    description 仅在表单携带该字段时更新（留空即清空）。
    """
    from . import access as kb_access
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    name = (request.POST.get("name") or "").strip()
    department = (request.POST.get("department") or "").strip()
    if not name:
        return JsonResponse({"ok": False, "message": "名称不能为空"}, status=400)
    if len(name)>100:
        return JsonResponse({"ok": False, "message": "请填写不超过100字符的知识库名称。"}, status=400)
    selected_fields = kb.active_fields
    active_fields_supplied = "active_fields" in request.POST or "active_fields_mode" in request.POST
    if active_fields_supplied:
        from .models import KbTracker
        try:
            raw = request.POST.get("active_fields", "null")
            mode = request.POST.get("active_fields_mode")
            if not (kb.category == "business" or kb.table_query) or len(raw) > 30000 or mode not in (None, 'all', 'selected'):
                raise ValueError('展示字段配置无效。')
            value = (None if mode == 'all' else request.POST.getlist('active_field')) if mode else json.loads(raw)
            selected_fields = validate_selection(value, KbTracker.objects.filter(kb=kb).first())
        except (TypeError, ValueError) as exc:
            return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    if 'access_level' in request.POST:
        try:
            level=request.POST['access_level']
            if kb.parent_id:
                if level!=kb.access_level:raise ValueError('子文档继承所属知识库的访问范围。')
            else:kb_access.set_access(kb,request.user,level,department)
        except ValueError as exc:return JsonResponse({'ok':False,'message':str(exc)},status=400)
    kb.name = name
    sheet_changed = False
    if 'spreadsheet_default' in request.POST:
        from .spreadsheet_rows import change_default
        mode = request.POST['spreadsheet_default']
        if mode != kb.spreadsheet_default_mode:
            try:
                change_default(kb, mode)
                sheet_changed = True
            except ValueError as exc:
                transaction.set_rollback(True)
                return JsonResponse({'ok': False, 'message': str(exc)}, status=400)
    update_fields = ["name", "updated_at"]
    if active_fields_supplied:
        kb.active_fields = selected_fields
        update_fields.append("active_fields")
    if "description" in request.POST:
        kb.description = (request.POST.get("description") or "").strip()[:200]
        kb.description_state = DescriptionState.MANUAL
        update_fields.extend(["description", "description_state"])
    kb.save(update_fields=update_fields)
    # 可选：一并开关追踪表。取消勾选的 checkbox 不会发包，所以用隐藏的
    # tracker_present 标记识别"表单带了开关"（列表页改名弹窗不带，不动追踪表）。
    saved_tracker = None
    if request.POST.get("tracker_present") == "1" and not kb.table_query:
        from .models import KbTracker
        saved_tracker, _ = KbTracker.objects.get_or_create(kb=kb, defaults={"fields": []})
        saved_tracker.set_enabled(request.POST.get("tracker_enabled") == "on")
    # 可选：一并改部门（文件夹级联更新所有子库）；仅全局管理员可改归属，
    # 且只接受部门池内的值。
    if department and "access_level" not in request.POST and kb.visibility=="shared" and kb_access.is_global_admin(request.user):
        if department in kb_access.all_departments():
            from .access import set_kb_department
            set_kb_department(kb, department)
    shared_err = _apply_shared_departments(request, kb)
    if shared_err:
        transaction.set_rollback(True)
        return JsonResponse({"ok": False, "message": shared_err}, status=400)

    is_ajax = (request.headers.get("x-requested-with") == "XMLHttpRequest"
               or "application/json" in (request.META.get("HTTP_ACCEPT") or ""))
    if is_ajax:
        kb.refresh_from_db()
        result = {"ok": True, "name": kb.name, "department": kb.department, "spreadsheet_changed": sheet_changed,
                  "description": kb.description, "access_level": kb.access_level, "access_label": kb.access_label,
                  "shared_departments": kb.shared_department_names, "active_fields": kb.active_fields}
        if saved_tracker is not None:
            from .tracker_items import accepts_items
            result["tracker_enabled"] = saved_tracker.enabled
            result["record_options_html"] = (_record_upload_options(_record_upload_context(kb, saved_tracker))
                                             if accepts_items(kb, saved_tracker) else "")
        return JsonResponse(result)
    messages.success(request, f"已更新「{kb.name}」。")
    return redirect("kb:manage_list")


def _description_draft(library, document=None):
    from .descriptions import generate, NoDescriptionSource
    try:
        return JsonResponse({"ok": True, "description": generate(library, document)})
    except NoDescriptionSource as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=409)
    except Exception as exc:
        logger.warning("Description draft failed for %s (%s)", library.pk, type(exc).__name__)
        return JsonResponse({"ok": False, "message": "生成描述失败，请稍后重试或手动填写。"}, status=503)


@login_required
@require_POST
def kb_description_draft(request, slug):
    from . import access
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    return _description_draft(kb)


def _document_action_response(request, slug, message, *, level=messages.SUCCESS, documents_tab=True):
    from django.urls import reverse
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "message": message})
    messages.add_message(request, level, message)
    url = reverse("kb:manage_detail", args=[slug])
    return redirect(url + "?view=documents#documents" if documents_tab else url)


@login_required
@require_POST
def doc_descriptions_batch(request, slug):
    from . import access
    from .descriptions import enqueue_all_descriptions, enqueue_missing_descriptions

    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    documents = _scope_docs(kb, request.user).filter(access.managed_q(request.user, "kb__"))
    mode = request.POST.get("mode", "missing")
    template = request.POST.get("template", "").strip()
    if mode not in ("all", "missing") or len(template) > 1000:
        return JsonResponse({"error":"描述模板最多 1000 个字符，请重新提交。"}, status=400)
    if mode == "all":
        count = enqueue_all_descriptions(documents, template)
    else:
        documents = documents.filter(kb__feed_record__isnull=True).exclude(kb__slug__startswith="syncitem-")
        count = enqueue_missing_descriptions(documents, template)
    if count:
        if os.environ.get("FOS_INGESTION_WORKER", "1") == "1":
            from .ingestion import start
            transaction.on_commit(start, robust=True)
        return _document_action_response(request, slug, f"已安排为 {count} 份文档生成描述。")
    return _document_action_response(request, slug, "没有需要新加入队列的文档。", level=messages.INFO)


@login_required
@require_POST
def doc_availability(request, slug, doc_id):
    from .document_controls import set_enabled
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    mode = request.POST.get("mode")
    if mode not in ("enable", "disable"):
        return JsonResponse({"error":"请选择停用或重新启用。"}, status=400)
    remote = request.POST.get("folder_file", "")
    if remote and not re.fullmatch(r"[0-9a-f]{64}", remote):
        raise Http404
    name = set_enabled(request.user, kb, doc_id, mode == "enable", remote)
    return _document_action_response(request, slug, f"已{'启用' if mode == 'enable' else '停用'}「{name}」。")


@login_required
@require_POST
def doc_desc_update(request, slug, doc_id):
    """更新文档描述（AJAX；描述会展示给 AI 帮其判断文档相关性）。

    与 doc_delete 同款权限模式：非管理者 404（不泄露存在性）。
    """
    from . import access as kb_access
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    doc = get_object_or_404(Document.objects.select_related("kb__parent").defer("md_content", "html_content"),
                            id=doc_id, kb__in=_scope_kb_ids(kb, request.user))
    if not kb_access.can_manage_kb(request.user, doc.kb):
        raise Http404
    if _feed_owned_document(doc, include_folder_sync=False):
        return JsonResponse({'ok':False,'message':'自动更新文档由数据源管理，不能在此修改。'},status=409)
    if request.POST.get("action") == "generate":
        return _description_draft(doc.kb.parent if doc.kb.parent_id else doc.kb, doc)
    doc.description = (request.POST.get("description") or "").strip()[:200]
    from django.utils import timezone
    saved = Document.objects.filter(pk=doc.pk).update(description=doc.description,
                        description_state=DescriptionState.MANUAL, description_requested_at=None, description_template="", updated_at=timezone.now())
    if not saved:
        return JsonResponse({"ok": False, "message": "文档版本已更新，请刷新后重试。"}, status=409)
    return JsonResponse({"ok": True, "description": doc.description})


@_is_manager
@login_required
@require_http_methods(["POST"])
def doc_retry(request, slug, doc_id):
    from . import access as kb_access
    from .document_controls import retry_failed
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    doc = get_object_or_404(Document.objects.select_related("kb__parent").defer("md_content", "html_content"),
                            pk=doc_id, kb__in=_scope_kb_ids(kb, request.user))
    if not kb_access.can_manage_kb(request.user, doc.kb):
        raise Http404
    if doc.status == Document.Status.COMPLETED and doc.media_coverage.get("missing"):
        from django.utils import timezone
        from . import ingestion
        stats = {**doc.media_coverage, "attempts": 0}
        stats.pop("unsupported", None)
        queued = Document.objects.filter(pk=doc.pk, media_revision=doc.media_revision, status="completed",
                                         media_coverage=doc.media_coverage).update(
                                             media_retry_at=timezone.now(), media_coverage=stats)
        if not queued:
            return JsonResponse({"ok": False, "message": "文档索引已变化，请刷新。"}, status=409)
        transaction.on_commit(ingestion.start)
        return _document_action_response(request, slug, "已安排补建缺失的视觉索引，正文仍可检索。")
    if _feed_owned_document(doc, include_folder_sync=False):
        return JsonResponse({'ok':False,'message':'自动更新文档请从数据源重试，避免绕过批次发布。'},status=409)
    try:
        changed = retry_failed(doc)
    except ValueError as error:
        return JsonResponse({"ok": False, "message": str(error)}, status=409)
    if not changed:
        return JsonResponse({"ok": False, "message": "文档已在处理或已完成，请勿重复重试"}, status=409)
    from .pipeline import process_document_async
    process_document_async(doc.id)
    return _document_action_response(request, slug, "已加入队列，将从保存进度继续处理。", documents_tab=False)


@login_required
@require_POST
def doc_delete(request, slug, doc_id):
    """Delete one upload through the same durable path as a folder selection.

    A sync delete follows its remote identity. Repeated AJAX requests are idempotent.
    """
    from . import access as kb_access
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    kb = KnowledgeBase.objects.filter(slug=slug).first()
    if kb is None:
        if is_ajax:
            return JsonResponse({"ok": True, "already_deleted": True,
                                 "message": "知识库不存在或已被删除。"})
        messages.info(request, "该知识库不存在或已被删除。")
        return redirect("kb:manage_list")
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")

    from .document_list import with_folder_identity
    candidates = Document.objects.select_related("kb__parent").filter(pk=doc_id, kb__in=_scope_kb_ids(kb, request.user))
    doc = with_folder_identity(candidates, kb).first()
    if doc and not kb_access.can_manage_kb(request.user, doc.kb):
        raise Http404
    folder_file = getattr(doc, "folder_file", None)
    if doc is None and kb.is_folder and kb.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        # A scan can publish a replacement after the list is displayed but before the click.
        listed = request.POST.get("folder_file", "")
        if re.fullmatch(r"[0-9a-f]{64}", listed):
            folder_file = listed
    if folder_file:
        from django.urls import reverse
        from .sharepoint_sync import exclude_folder_file
        folder = kb.parent or kb
        name = exclude_folder_file(folder, folder_file, request.user)
        if is_ajax:
            count, chunks = folder.aggregate_counts()
            data = {"ok": True, "doc_id": str(doc_id), "already_deleted": name is None,
                    "name": name or "", "doc_count": count, "chunk_count": chunks}
            if kb.pk != folder.pk or request.POST.get("from_revision") == "1":
                data["redirect"] = reverse("kb:manage_detail", args=[folder.slug])
            return JsonResponse(data)
        return redirect("kb:manage_detail", slug=folder.slug)
    if doc is None:
        # 已不存在 → 幂等：AJAX 返回成功（附带提示），表单则重定向回详情
        if is_ajax:
            return JsonResponse({"ok": True, "already_deleted": True,
                                 "message": "文档不存在或已被删除。"})
        messages.info(request, "该文档不存在或已被删除。")
        return redirect("kb:manage_detail", slug=slug)

    if _feed_owned_document(doc, include_folder_sync=False):
        message = '自动更新文档由数据源管理，不能在此删除。'
        if is_ajax:
            return JsonResponse({'ok': False, 'message': message}, status=409)
        messages.error(request, message)
        return redirect('kb:manage_detail', slug=slug)

    name = doc.original_name
    from .document_bulk_delete import delete_documents
    try:
        delete_documents(request.user, kb, [doc.pk])
    except Http404:
        if is_ajax and not Document.objects.filter(pk=doc.pk).exists():
            return JsonResponse({"ok": True, "already_deleted": True})
        raise
    except ValueError as exc:
        if is_ajax:
            return JsonResponse({"ok": False, "message": str(exc)}, status=409)
        messages.error(request, str(exc))
        return redirect("kb:manage_detail", slug=slug)

    # AJAX 请求（无刷新）→ 返回最新统计 JSON；否则重定向回详情页
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        kb.refresh_from_db()
        docs_total, chunks_total = kb.aggregate_counts()
        return JsonResponse({
            "ok": True,
            "doc_id": str(doc_id),
            "name": name,
            "doc_count": docs_total,
            "chunk_count": chunks_total,
        })
    messages.success(request, f"文档「{name}」已删除。")
    return redirect("kb:manage_detail", slug=slug)


# 追跟表分页：整表渲染在上千行时会卡浏览器（每行还有字段 chip、明细行与
# 确认弹窗 JSON），默认每页 50 行；?per= 只认白名单里的值。
_TRACKER_PER_PAGE = 50
_TRACKER_PER_PAGE_CHOICES = (25, 50, 100, 200)


def _page_numbers(page_obj, window=2):
    """页码窗口：首页 … 当前页左右 window … 末页；缺位用 None 渲染省略号。"""
    total, cur = page_obj.paginator.num_pages, page_obj.number
    if total <= 1 + 2 * (window + 1):
        return list(range(1, total + 1))
    pages = [1]
    low, high = max(2, cur - window), min(total - 1, cur + window)
    if low > 2:
        pages.append(None)
    pages.extend(range(low, high + 1))
    if high < total - 1:
        pages.append(None)
    pages.append(total)
    return pages


def _qs_without(request, *drop):
    """其余查询参数拼成 query string（非空时以 & 结尾，方便直接续 page=…）。"""
    args = request.GET.copy()
    for name in drop:
        args.pop(name, None)
    encoded = args.urlencode()
    return f"{encoded}&" if encoded else ""


def _editable_tracker_rows(tracker, kb, user):
    """Rows in this tracksheet that also belong to a visible source in this KB."""
    from django.db.models import Q

    document_ids = _scope_kb_ids(kb, user)
    from .tracker_items import visible_items
    source = (Q(feed__kb=kb)
              | Q(feed__isnull=True, document__kb_id__in=document_ids)
              | Q(feed__isnull=True, document__isnull=True, item__isnull=True)
              | visible_items(_scope_docs(kb, user)))
    from .tracker_items import active_record_rows
    return active_record_rows(tracker.rows.filter(source))


def _tracker_record_order(mapped):
    from django.db.models import Case, When
    fallback = Case(When(report_number__gt=0, then=F("document__created_at")), default=F("created_at"))
    return record_time(mapped, fallback).desc(nulls_last=True), "report_number", "-pk"


@_is_manager
@login_required
def tracker_trace(request, slug, page=False):
    """追踪表抽取的监控数据：最近几次抽取里每一次模型调用、工具调用和结束原因。只读，只给能管理这个库的人。"""
    from . import access, trace
    from .models import KbTracker
    tracker = get_object_or_404(KbTracker.objects.select_related("kb"), kb__slug=slug)
    if not access.kb_accessible(request.user, tracker.kb) or not access.can_manage_kb(request.user, tracker.kb):
        return JsonResponse({"ok": False, "message": "此追踪表为只读，不能查看监控。"}, status=403)
    def number(key, default=0):
        try: return int(request.GET.get(key, default))
        except ValueError: return default
    if page:
        response = render(request, "kb/tracker_history.html", {"kb":tracker.kb})
    elif request.GET.get("view") == "chat":
        try: started = float(request.GET.get("started", 0))
        except ValueError: started = 0
        response = JsonResponse({"ok":True, **trace.history(tracker.pk, number("run"), number("after"), started)})
    else:
        response = JsonResponse({"ok":True, "runs":trace.summary(min(60,number("limit",20)), tracker=tracker.pk)})
    response["Cache-Control"] = "no-store"
    return response


def tracker_view(request, slug):
    """知识库追踪表：文档入库后由 AI 按自定义字段抽取关键信息登记，供追溯。

    - 配置：字段（一行一个，即列名）+ 补充提示 + 启用开关。
    - 动作：补录已有文档（backfill）/ 单行重试 / 编辑单元格 / 删除行 / 导出 Excel。
    - 权限与 manage_detail 一致（全局管理员 或 该部门管理员）。
    """
    from . import access as kb_access
    from . import tracker as tracker_svc
    from .models import KbTracker, TrackerRow

    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.kb_accessible(request.user, kb):
        raise Http404("知识库不存在")
    can_manage = kb_access.can_manage_kb(request.user, kb)
    legacy_item = request.GET.get("item", "")
    if request.method == "GET" and len(legacy_item) <= 19 and legacy_item.isascii() and legacy_item.isdecimal():
        from django.urls import reverse
        return redirect(reverse("kb:kb_analysis", args=[kb.slug]) + "?item=" + legacy_item + "#trackerAnalysis")
    # The library is the canonical viewer for an engine. Explicit management,
    # export, polling, pagination and record links retain their original targets.
    if request.method == 'GET' and not request.GET and kb.engine_mode:
        return redirect('kb:manage_detail', slug=kb.slug)
    if can_manage:
        tr, _ = KbTracker.objects.get_or_create(kb=kb, defaults={"fields": []})
    else:
        # 只读账号（如看到「通用」库的其它部门）：只展示已启用的追踪表，
        # 不替他们建空配置，也不为未启用的表开入口。
        tr = KbTracker.objects.filter(kb=kb, enabled=True).first()
        if tr is None:
            raise Http404("追踪表不存在")
    docs_qs = Document.objects.filter(kb_id__in=_scope_kb_ids(kb,request.user)).exclude(status=Document.Status.DISABLED)
    displayed_fields = visible_fields(kb, tr)
    scoped_rows = _editable_tracker_rows(tr, kb, request.user)
    if kb.table_query and request.method == "GET" and not any(key in request.GET for key in ("xlsx", "record", "updates", "page", "per", "status")):
        from .tracker_sheets import sheet_catalog
        return render(request, "kb/spreadsheet_tracker.html", {
            "kb": kb, "tracker": tr, "can_manage": can_manage, "tracker_fields": inherited_fields(tr),
            "tracker_designs": sheet_catalog(tr, can_manage), "has_tracker_rows": tr.has_fields_or_items,
            "can_manage_contributors": kb_access.can_manage_contributors(request.user, kb),
            **(_library_editor_fields(request.user, kb, tr) if can_manage else {}),
        })

    # 回收卡死的行：daemon 线程随进程退出被杀，行会永久停在 running。
    # LLM 超时 600s，给 20 分钟余量；updated_at 在每次状态写入时都会刷新。
    if request.method == "GET" and can_manage:
        from datetime import timedelta
        from django.utils import timezone as _tz
        from .models import TrackerRow as _TR
        expired = _TR.objects.filter(
            tracker=tr,  # 只回收本表（GET 不对其它库/部门的数据做写操作）
            status=_TR.Status.RUNNING,
            updated_at__lt=_tz.now() - timedelta(minutes=20),
        )
        if expired.exists():
            expired.update(status=_TR.Status.FAILED, error="进程重启导致抽取中断，请重试", updated_at=_tz.now())

    if request.method == "POST":
        if not can_manage:
            denied = "该知识库为只读，无法修改追踪表（可正常查看与导出）。"
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "message": denied}, status=403)
            messages.error(request, denied)
            return redirect("kb:tracker", slug=slug)
        action = request.POST.get("action", "")
        if kb.table_query and action in {"enable", "disable", "config_save", "backfill", "row_retry", "rows_retry", "row_confirm"}:
            message = "表格查询库的字段来自上传表头，记录按原始行导入，无需 AI 抽取。"
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "message": message}, status=409)
            messages.error(request, message)
            return redirect("kb:manage_detail", slug=slug)
        error_status = 200
        response_data = {}
        if action == "enable":
            tr.set_enabled(True)
            ok, msg = True, "追踪表已启用：先在下方配置字段，之后新文档入库即自动登记。"
        elif action == "disable":
            tr.set_enabled(False)
            ok, msg = True, "追踪表已停用（已登记的记录保留，可随时重新启用）。"
        elif action == "subtable_suggest":
            from .tracker_subtables import infer_fields
            field = request.POST.get("field", "")
            try:
                if field not in extraction_fields(kb, tr):
                    raise ValueError("请选择已保存的抽取字段。")
                return JsonResponse({"ok": True, "fields": infer_fields(scoped_rows, field)})
            except ValueError as exc:
                return JsonResponse({"ok": False, "message": str(exc)}, status=400)
        elif action == "config_save":
            instruction = (request.POST.get("instruction") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if len(instruction) > tr.INSTRUCTION_LIMIT:
                error = f"补充提示最多 {tr.INSTRUCTION_LIMIT} 个字符，当前有 {len(instruction)} 个。请缩短后再保存。"
                if request.headers.get("x-requested-with") == "XMLHttpRequest":
                    return JsonResponse({"ok": False, "message": error}, status=400)
                return _tracker_page(request, kb, tr, docs_qs, scoped_rows, displayed_fields, can_manage, config_error=error)
            lines = (request.POST.get("fields_text") or "").splitlines()
            cleaned = (line.strip().strip("：:").strip().replace("<", "").replace(">", "")[:40]
                       for line in lines)
            labels = list(dict.fromkeys(label for label in cleaned if label))
            old_labels = [f["label"] for f in tr.fields if not f.get("spreadsheet")]
            sheet_fields = [f for f in tr.fields if f.get("spreadsheet") and f["label"] not in labels]
            from .tracker_subtables import configure, save_configuration
            try:
                fields = configure([{"label": x} for x in labels] + sheet_fields,
                                   request.POST.get("subtable_specs"), tr.fields)
                # Saving just the catalog hint must not turn blank register cells
                # into extra full-document extraction requests.
                if any(f["label"] == "归档文档" and f.get("type") == "subtable" for f in fields):
                    defaults = {f["label"] for f in tr.fields if f.get("archive_default")}
                    for field in fields:
                        if field["label"] in defaults and not field.get("type"):
                            field["archive_default"] = True
                invalid = save_configuration(tr, fields, instruction, eligible_rows=scoped_rows)
            except ValueError as exc:
                if request.headers.get("x-requested-with") == "XMLHttpRequest":
                    return JsonResponse({"ok": False, "message": str(exc)}, status=400)
                tr.refresh_from_db()
                return _tracker_page(request, kb, tr, docs_qs, scoped_rows, displayed_fields,
                                     can_manage, config_error=str(exc))
            from . import archive_tracker
            if tr.enabled and archive_tracker.enabled(kb.pk):
                archive_tracker.sync(kb)
            elif tr.enabled and labels and labels != old_labels and kb.engine_mode != "records":
                transaction.on_commit(lambda: tracker_svc.backfill_async(tr, reports_only=True), robust=True)
            ok, msg = True, "追踪表配置已保存。"
            if invalid:
                msg += f"有 {invalid} 个单元格的明细格式不匹配，已保留原值，请检查后再做统计。"
            if labels and not invalid and request.POST.get("suggest_layout") == "1":
                from .tracker_layout import recommend_initial
                if not recommend_initial(request.user, tr):
                    msg = "追踪字段已保存。EnGenie 暂时无法推荐布局，可在「调整布局」中重试。"
        elif action == "row_confirm":
            """人工确认：按弹窗勾选把新值逐字段合并进旧值（choices: {"字段": "new"|"old"}）。"""
            import json as _json
            from django.utils import timezone as _tz
            row = scoped_rows.filter(id=request.POST.get("row_id"),
                                 status=TrackerRow.Status.PROPOSED).first()
            if row is None or (request.POST.get("expected_updated_at") and
                               request.POST["expected_updated_at"] != row.updated_at.isoformat()):
                ok, msg = False, "记录不存在或待确认内容已变化，请刷新后重试。"
            else:
                try:
                    choices = _json.loads(request.POST.get("choices") or "{}")
                except ValueError:
                    choices = {}
                if not isinstance(choices, dict):
                    choices = {}
                merged = dict(row.values)
                sources = dict(row.field_sources)
                for f in tr.fields:
                    key = f["label"]
                    if choices.get(key) == "new":
                        merged[key] = row.proposed_values.get(key, "")
                        sources.pop(key, None)
                        if key in row.proposed_sources:
                            sources[key] = row.proposed_sources[key]
                    elif (key not in sources and merged.get(key) and merged[key] == row.proposed_values.get(key)
                          and key in row.proposed_sources):
                        sources[key] = row.proposed_sources[key]
                # compare-and-set：期间被重试/他人确认则放弃，不覆盖新结果
                from .feed_timestamps import time_values
                rule = row.event_time_rule
                if row.document_id and not row.item_id:
                    source_rule = KnowledgeFeed.objects.filter(kb=tr.kb, records__kb_id=row.document.kb_id).values_list('timestamp_rule', flat=True).first()
                    if source_rule is not None:
                        rule = source_rule
                timestamp = time_values(merged, rule)
                from .tracker_evidence import compact_field_sources
                from .tracker_subtables import write_approved
                target = TrackerRow.objects.filter(
                    id=row.id, status=TrackerRow.Status.PROPOSED, updated_at=row.updated_at, event_time_rule=row.event_time_rule)
                n = write_approved(tr, target, merged, learn_labels={k for k, choice in choices.items() if choice == "new"},
                    **timestamp, field_sources=compact_field_sources(row, sources), proposed_values={}, proposed_sources={},
                    status=TrackerRow.Status.DONE,
                    schema_version=tr.schema_version, error="",
                    updated_at=_tz.now())
                if not n:
                    ok, msg = False, "记录状态已变化（可能已被重新抽取），请刷新页面。"
                else:
                    n_new = sum(1 for k in choices.values() if k == "new")
                    ok, msg = True, f"已确认：采纳 {n_new} 个新值。"
        elif action == "backfill":
            if not tr.enabled or (not tr.fields and not docs_qs.filter(split_pdf_reports=True).exists()):
                ok, msg = False, "请先启用追踪表并配置字段，再补录。"
            elif kb.engine_mode == "records":
                from .feed_extraction import queue
                try:
                    n = queue(tr, scoped_rows)
                except ValueError as exc:
                    ok, msg, error_status = False, str(exc), 409
                else:
                    ok, msg = True, (f"已排队补录 {n} 条采集记录。" if n else
                                     "没有待补录的字段。可在抽取配置中新增字段或明细子表。")
            elif getattr(getattr(kb, "archive_policy", None), "registry", False):
                from . import archive, archive_tracker
                projects = archive.visible_projects(kb, docs_qs.filter(status=Document.Status.COMPLETED))
                archive_tracker.sync(kb, set(projects.values_list("pk", flat=True)), restore=True)
                ok, msg = True, "已补录项目追踪记录。"
            else:
                n = tracker_svc.backfill_async(tr)
                ok, msg = True, (f"已排队补录 {n} 份文档，结果会逐行显示。"
                                 if n else "没有需要补录的文档（无已完成文档或均已登记）。")
        elif action in ("row_retry", "rows_retry"):
            from .tracker_items import queue_retries, selected_ids
            try:
                ids = selected_ids(request.POST) if action == "rows_retry" else [int(request.POST.get("row_id", ""))]
                if not 0 < ids[0] < 2**63:
                    raise ValueError
            except (TypeError, ValueError):
                ok, msg, error_status = False, "请选择 1 至 500 条有效记录。", 400
            else:
                try:
                    if kb.engine_mode == "records" and scoped_rows.filter(pk__in=ids, feed__isnull=False).exists():
                        from .feed_extraction import queue
                        n = queue(tr, scoped_rows, ids)
                        msg = f"已排队重新抽取 {n} 条采集记录。"
                    else:
                        sources = queue_retries(tr, scoped_rows, ids)
                        msg = "已重新排队抽取。"
                        if len(sources) == 1:
                            tracker_svc.run_extraction_async(sources[0], tr.pk)
                        elif sources:
                            tracker_svc.run_many_async(sources, tr.pk)
                        elif not scoped_rows.filter(pk__in=ids, status="pending").exists():
                            msg = "已根据现有归档信息更新，无需额外抽取。"
                except ValueError as exc:
                    ok, msg, error_status = False, str(exc), 409
                else:
                    ok = True
                    response_data = {"retried": len(ids)}
        elif action == "cell_edit":
            from .tracker_query import cell as tracker_cell

            from .tracker_subtables import specs, normalize_detail
            field = request.POST.get("field", "")
            value = request.POST.get("value")
            detail = next((f for f in specs(tr.fields) if f["label"] == field), None)
            if detail and value is not None:
                try:
                    value = normalize_detail(value, detail, {f["label"] for f in tr.fields})
                except ValueError as exc:
                    return JsonResponse({"ok": False, "message": str(exc)}, status=400)
            expected_updated_at = request.POST.get("expected_updated_at", "")
            expected_value_supplied = "expected_value" in request.POST
            expected_value_invalid = False
            try:
                expected_value = json.loads(request.POST["expected_value"]) if expected_value_supplied else None
            except (TypeError, ValueError):
                expected_value = None
                expected_value_invalid = True
            try:
                row_id = int(request.POST.get("row_id", ""))
                if row_id <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                row_id = None
            if (row_id is None or field not in [f["label"] for f in tr.fields]
                    or value is None or expected_value_invalid):
                ok, msg, error_status = False, "记录、字段或值无效。", 400
            elif not detail and len(value) > 2000:
                ok, msg, error_status = False, "单元格内容不能超过 2000 字符。", 400
            else:
                with transaction.atomic():
                    row = (_editable_tracker_rows(tr, kb, request.user)
                           .select_for_update().filter(pk=row_id).first())
                    current_cell = (row.values.get(field) if row is not None
                                    and isinstance(row.values, dict) else None)
                    if row is None:
                        ok, msg, error_status = False, "记录不存在或无权编辑。", 404
                    elif row.status != TrackerRow.Status.DONE:
                        ok, msg, error_status = False, "只能编辑已完成的记录，请等待处理结束。", 409
                    elif row.source_row is not None and isinstance(current_cell, str) and len(current_cell) > 2000:
                        ok, msg, error_status = False, "此单元格超过编辑长度，已保留完整原值，请修改原表后重新上传。", 409
                    elif expected_updated_at and expected_updated_at != row.updated_at.isoformat():
                        ok, msg, error_status = False, "记录已更新，请刷新后重试。", 409
                    elif (expected_value_supplied and
                          not any(type(expected_value) is type(candidate) and expected_value == candidate
                                  for candidate in (current_cell, tracker_cell(current_cell, 2000)))):
                        ok, msg, error_status = False, "单元格已更新，请刷新后重试。", 409
                    else:
                        values = dict(row.values) if isinstance(row.values, dict) else {}
                        values[field] = value
                        # A cell correction must not move this record into a later
                        # collection-time trend bucket. Compare the entire saved
                        # JSON so concurrent edits cannot silently overwrite it.
                        from .feed_timestamps import time_values
                        from .tracker_evidence import compact_field_sources
                        timestamp = time_values(values, row.event_time_rule) if row.event_time_rule.get('field') == field else {}
                        sources = dict(row.field_sources)
                        if current_cell != value:
                            sources[field] = None
                        from .tracker_subtables import write_approved
                        target = TrackerRow.objects.filter(
                            pk=row.pk, tracker=tr, status=TrackerRow.Status.DONE,
                            updated_at=row.updated_at, values=row.values,
                        )
                        n = write_approved(tr, target, values, learn_labels={field}, **timestamp,
                                           field_sources=compact_field_sources(row, sources))
                        if n:
                            ok, msg = True, "单元格已更新。"
                            response_data = {"row_id": row.pk, "field": field,
                                             "value": value, "updated_at": row.updated_at.isoformat()}
                        else:
                            ok, msg, error_status = False, "记录已被其他操作更新，请刷新后重试。", 409
        elif action == "rows_delete":
            try:
                from .tracker_items import selected_ids
                raw_ids = selected_ids(request.POST)
            except (TypeError, ValueError):
                ok, msg, error_status = False, "请选择 1 至 500 条有效记录。", 400
            else:
                with transaction.atomic():
                    rows = (_editable_tracker_rows(tr, kb, request.user)
                            .select_for_update().filter(pk__in=raw_ids))
                    if rows.count() != len(raw_ids):
                        ok, msg, error_status = False, "部分记录不存在或无权删除，请刷新后重试。", 404
                    elif rows.filter(item__project__isnull=True, status__in=[TrackerRow.Status.PENDING,
                                                 TrackerRow.Status.RUNNING]).exists():
                        ok, msg, error_status = False, "部分记录仍在抽取中，请处理完成后再删除。", 409
                    else:
                        _, details = rows.filter(Q(item__project__isnull=False) | Q(status__in=[
                            TrackerRow.Status.DONE, TrackerRow.Status.PROPOSED,
                            TrackerRow.Status.FAILED])).delete()
                        count = details.get("kb.TrackerRow", len(raw_ids))
                        if count != len(raw_ids):
                            # Defensive for databases without row-level locks.
                            transaction.set_rollback(True)
                            ok, msg, error_status = False, "记录状态已变化，请刷新后重试。", 409
                        else:
                            ok, msg = True, f"已删除 {count} 条记录。"
                            response_data = {"deleted": count}
        elif action == "row_delete":
            try:
                row_id = int(request.POST.get("row_id", ""))
                if row_id <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                ok, msg, error_status = False, "记录编号无效。", 400
            else:
                with transaction.atomic():
                    row = (_editable_tracker_rows(tr, kb, request.user)
                           .select_for_update().filter(pk=row_id).first())
                    if row is None:
                        ok, msg, error_status = False, "记录不存在或已被删除。", 404
                    elif (row.status in (TrackerRow.Status.PENDING, TrackerRow.Status.RUNNING)
                          and not (row.item_id and row.item.project_id)):
                        ok, msg, error_status = False, "记录仍在抽取中，请处理完成后再删除。", 409
                    else:
                        deleted, _ = _editable_tracker_rows(tr, kb, request.user).filter(
                            Q(item__project__isnull=False) | Q(status__in=[TrackerRow.Status.DONE,
                                TrackerRow.Status.PROPOSED, TrackerRow.Status.FAILED]), pk=row_id).delete()
                        ok, msg = (deleted > 0), ("记录已删除。" if deleted else "记录状态已变化，请刷新后重试。")
                        if not deleted:
                            error_status = 409
        else:
            ok, msg = False, "未知操作。"
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"ok": ok, "message": msg, **response_data}, status=error_status)
        (messages.success if ok else messages.error)(request, msg)
        return redirect("kb:tracker", slug=slug)

    if request.GET.get("xlsx") == "1":
        from .tracker_excel import ExportError, export
        order = _tracker_record_order(mapped_time(inherited_fields(tr)))
        try:
            data = export(tr, scoped_rows.order_by(*order), displayed_fields)
        except ExportError as exc:
            return JsonResponse({"ok": False, "message": str(exc)}, status=400)
        resp = HttpResponse(
            data,
            content_type="application/vnd.openxmlformats-officedocument"
                         ".spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = f'attachment; filename="tracker-{slug}.xlsx"'
        return resp

    return _tracker_page(request, kb, tr, docs_qs, scoped_rows, displayed_fields, can_manage)


def _tracker_stamp(status, updated_at, display=None):
    stamp = f"{status}/{updated_at.isoformat()}"
    return stamp if display is None else f'{stamp}/{display}'


def _tracker_row_data(records, kb, tracker, field_labels):
    from .models import TrackerRow
    from .pdf_reports import source_link

    from .tracker_evidence import field_links
    from .tracker_subtables import specs, display_detail
    details = {f["label"]: f for f in specs(tracker.fields)}
    rows = []
    project_docs = {}
    project_ids = {r.item.project_id for r in records if r.item_id and r.item.project_id}
    if project_ids:
        docs = Document.objects.filter(archive_record__projects__in=project_ids).only(
            "pk", "original_name", "status").annotate(project_key=F("archive_record__projects")).order_by("created_at", "pk")
        for doc in docs:
            project_docs.setdefault(doc.project_key, []).append(doc)
    for r in records:
        project_id = r.item.project_id if r.item_id else None
        materials = (project_docs.get(project_id, []) if project_id else r.item.documents.all() if r.item_id
                     else [r.document] if r.document_id else [])
        members = {str(d.pk): d for d in materials}
        old_links = field_links(r.field_sources, members, field_labels)
        new_links = field_links(r.proposed_sources, members, field_labels)
        cells = [r.values.get(k, "") for k in field_labels]
        proposed = [r.proposed_values.get(k, "") for k in field_labels]
        # 卡片式字段 chip：标签+值成对，跳过空值；待确认行里与登记值不同的
        # 新值高亮（与确认弹窗的 diff 语义一致）
        pairs = []
        for k, v, pv in zip(field_labels, cells, proposed):
            has_value = v is not None and v != ""
            changed = r.status == TrackerRow.Status.PROPOSED and pv is not None and pv != "" and pv != v
            pair = {"label": k, "value": v if has_value else pv, "changed": changed}
            if k in details:
                pair["detail"] = display_detail(pair["value"], details[k])
            links = old_links.get(k) if has_value else new_links.get(k)
            if links:
                pair["links"] = links
            pairs.append(pair)
        formatted_time = display_time(r, field_labels)
        status = getattr(r, "extraction_state", r.status)
        rows.append({
            "id": r.id, 'record_time': formatted_time,
            "stamp": _tracker_stamp(status, getattr(r, "extraction_stamp", r.updated_at), formatted_time),
            "doc_name": r.record_name,
            "sources": materials, "project_id": project_id,
            "selectable": bool(project_id or status not in ("running", "pending")),
            "retryable": bool(tracker.enabled and r.source_row is None and status not in ("pending", "running")
                              and ((r.feed_id and hasattr(r, "extraction_state"))
                                   or (not r.feed_id and (r.item_id or r.document_id)))),
            "report_link": source_link(r.document_id, r.report_source) if r.report_source else None,
            "is_feed": bool(r.feed_id),
            "is_digest_result": r.is_digest_result,
            "status": status,
            "error": getattr(r, "extraction_error", None) or r.error,
            "updated_at": r.updated_at,
            "pairs": pairs,
            "stale": r.source_row is None and not kb.table_query and r.schema_version < tracker.schema_version,
            # 确认弹窗数据（HTML 属性内联 JSON，autoescape 处理引号）
            "payload": json.dumps({"row": r.id, "doc": r.record_name,
                                    "fields": field_labels,
                                    "old": cells, "new": proposed, "updated_at": r.updated_at.isoformat(), "old_sources": old_links,
                                    "new_sources": new_links}, ensure_ascii=False),
        })
    return rows


def _tracker_page(request, kb, tracker, docs, scoped_rows, fields, can_manage, *, config_error=""):
    from hashlib import blake2s
    from django.core.cache import cache
    from django.core.paginator import Paginator
    from django.template.loader import render_to_string
    from . import access
    from .models import TrackerRow

    polling = request.GET.get("updates") == "1"
    try:
        per_page = int(request.GET.get("per") or _TRACKER_PER_PAGE)
    except ValueError:
        per_page = _TRACKER_PER_PAGE
    if per_page not in _TRACKER_PER_PAGE_CHOICES:
        per_page = _TRACKER_PER_PAGE
    from .tracker_items import status_summary, status_filters

    has_feeds = kb.feeds.exists()
    engine = kb.engine_mode if has_feeds else None
    state, stamp = "status", "updated_at"
    if engine == "records" and can_manage:
        from .feed_extraction import recover_stalled, with_progress
        if not polling:
            recover_stalled(tracker)
        scoped_rows = with_progress(scoped_rows).annotate(extraction_error=F("feed_extraction__error"))
        state, stamp = "extraction_state", "extraction_stamp"
    counts, _ = status_summary(scoped_rows, state=state, stamp=stamp)
    selected = request.GET.get("status", "all")
    if selected not in status_filters:
        raise Http404("记录状态无效")
    filtered = scoped_rows.filter(**{state + "__in": status_filters[selected]}) if selected != "all" else scoped_rows
    focus_id = request.GET.get("record", "")
    if focus_id:
        if not focus_id.isascii() or not focus_id.isdecimal() or len(focus_id) > 18:
            raise Http404("记录不存在")
        filtered = filtered.filter(pk=int(focus_id))
        if not filtered.exists():
            # Old upload links (or a register enabled between POST and GET) may
            # refer to a manual group. Never reveal a partial or foreign group.
            from . import archive_tracker
            if request.method == "GET" and set(request.GET) == {"record"} and archive_tracker.enabled(kb.pk):
                item_id = (_visible_upload_rows(kb, request.user).filter(pk=int(focus_id))
                           .values_list("item_id", flat=True).first())
                if item_id:
                    return redirect(_group_document_url(kb, item_id))
            raise Http404("记录不存在")
    from django.db.models import Case, When
    mapped = mapped_time(fields)
    ordered = filtered.annotate(display=Case(When(mapped, then=F('event_time_text')))).order_by(
        *_tracker_record_order(mapped))
    from django.db.models import TextField, Value
    from .table_order import order_cell
    from .tracker_items import item_name_expression
    from .tracker_query import TrackerText
    from django.db.models.functions import Coalesce
    sort = request.GET.get("sort", "")
    descending = request.GET.get("desc") == "1"
    if sort.startswith("field:") and sort[6:] in fields:
        types = {f.get("label"): f.get("type", "") for f in tracker.fields if isinstance(f, dict)}
        ordered = order_cell(ordered, sort[6:], descending, types.get(sort[6:], ""))
    elif sort in ("title", "status", "time"):
        expr = (Coalesce(item_name_expression(), TrackerText("标题", "values") if "标题" in fields else Value(None),
                         F("external_id"), output_field=TextField()) if sort == "title" else
                F(state) if sort == "status" else _tracker_record_order(mapped)[0].expression)
        ordered = ordered.order_by(expr.desc(nulls_last=True) if descending else expr.asc(nulls_last=True), "pk")
    elif sort:
        raise Http404("请选择有效的排序字段。")
    paginator = Paginator(ordered.values_list('pk', state, stamp, 'display'), per_page)
    page = paginator.get_page(request.GET.get("page"))
    states = list(page.object_list)
    versions = {str(pk): _tracker_stamp(status, stamp, display) for pk, status, stamp, display in states}
    ids = list(versions)
    processing = any(status in (TrackerRow.Status.PENDING, TrackerRow.Status.RUNNING) for _, status, _, _ in states)
    processing = tracker.enabled and (processing or bool(counts["processing"] and not focus_id))
    if not processing and tracker.enabled and tracker.fields:
        processing = docs.filter(status__in=[Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING]).exists()

    show_analysis = not has_feeds and (kb.category == "business" or tracker.rows.filter(feed__isnull=False).exists())
    can_contribute = not can_manage and access.uploadable_kbs(request.user).filter(pk=kb.pk).exists()
    document_feed = engine == "documents"
    has_upload_form = kb.category != "business" or not has_feeds or document_feed
    can_submit = tracker.enabled and (can_manage or can_contribute) and has_upload_form
    from .tracker_subtables import column_names
    detail_layout = {f["label"]: column_names(f)
                     for f in tracker.fields if f.get("type") == "subtable" and f["label"] in fields}
    layout_fields = (ids, paginator.count, page.number, per_page, fields, sort, descending, tracker.schema_version, detail_layout,
                     tracker.enabled, can_manage, can_contribute, can_submit, show_analysis, selected, focus_id)
    layout_key = blake2s(repr(layout_fields).encode(), digest_size=12).hexdigest()
    state_key = blake2s(repr(versions).encode(), digest_size=12).hexdigest()
    cursor = f"{layout_key}.{state_key}"
    prior = request.GET.get("cursor", "")
    cache_prefix = f"tracker-page:{request.user.pk}:{kb.pk}:"
    cache.set(cache_prefix + cursor, versions, timeout=300)
    layout = not polling or not re.fullmatch(layout_key + r"\.[0-9a-f]{24}", prior)
    update = {"cursor": cursor, "processing": processing, "counts": counts, "user": str(request.user.pk)}
    # Manual cell edits preserve collection time for trend analysis. Re-read the
    # committed row even when its extraction stamp is unchanged.
    forced = set(request.GET.get("rows", "").split(",")) if polling else set()
    wanted = ids
    if not layout:
        previous = versions if prior == cursor else cache.get(cache_prefix + prior)
        if previous is None:
            # Another worker or an expired cache: let the browser compare row stamps.
            # It will request only the rows that differ from its own DOM.
            update["versions"] = versions
        wanted = [key for key in ids if key in forced or (previous is not None and previous.get(key) != versions[key])]
        if not wanted:
            return JsonResponse(update, headers={"Cache-Control": "private, no-store"})

    sources = docs.only("pk", "tracker_item_id", "original_name", "status").order_by("created_at", "pk")
    records = (ordered.filter(pk__in=wanted).select_related("document", "item")
               .defer("document__md_content", "document__html_content")
               .prefetch_related(Prefetch("item__documents", queryset=sources)))
    rows = _tracker_row_data(records, kb, tracker, fields)
    done = scoped_rows.filter(status=TrackerRow.Status.DONE)
    completed = docs.filter(status=Document.Status.COMPLETED)
    done_doc_ids = completed.filter(Q(tracker_rows__in=done) | Q(tracker_item__row__in=done)
                                    | Q(archive_record__projects__tracker_items__row__in=done)).values("id")
    missing = completed.exclude(id__in=done_doc_ids).count()
    context = {"kb": kb, "tracker": tracker, "displayed_fields": fields, "rows": rows,
               "maintenance": bool(can_manage and has_feeds and kb.category == "business" and request.GET.get("manage") == "1"),
               "can_contribute": can_contribute, "can_manage": can_manage, "show_analysis": show_analysis, "is_document_feed": document_feed,
               "is_record_feed": engine == "records", "missing_n": missing, "total_rows": paginator.count, "can_submit": can_submit,
               "status_counts": counts, "selected_status": selected, "focus_row": focus_id}
    if layout:
        context["extraction_fields"] = extraction_fields(kb, tracker)
        from urllib.parse import urlencode
        base = _qs_without(request, "page", "updates", "cursor", "rows", "sort", "desc")
        context["sortable_headers"] = [
            {"label": label, "field": key.startswith("field:"), "css": css,
             "order": ("descending" if descending else "ascending") if key == sort else "none",
             "url": "?" + base + urlencode({"sort": key, "desc": int(key == sort and not descending)})}
            for key, label, css in [("title", "记录", "c-doc"), ("status", "状态", "c-status"),
                                    *((f"field:{f}", f, "c-field") for f in fields), ("time", "记录时间", "c-time")]]
        context.update(page_obj=page, paginator=paginator, page_numbers=_page_numbers(page),
                       per_page=per_page, per_page_choices=_TRACKER_PER_PAGE_CHOICES,
                       page_query=_qs_without(request, "page", "updates", "cursor", "rows"),
                       per_query=_qs_without(request, "page", "per", "updates", "cursor", "rows"),
                       completed_n=completed.count())
    if polling:
        template = "kb/_tracker_records.html" if layout else "kb/_tracker_rows.html"
        update["records_html" if layout else "rows_html"] = render_to_string(template, context, request=request)
        if layout:
            update["extraction_fields"] = context["extraction_fields"]
            if can_manage:
                update["detail_columns"] = detail_layout
        update.update(changed=wanted, missing=missing, total=paginator.count)
        if len(rows) != len(wanted):
            update.update(cursor="", processing=True)
        return JsonResponse(update, headers={"Cache-Control": "private, no-store"})
    from .tracker_sheets import sheet_catalog
    context.update(tracker_cursor=cursor, processing=processing, tracker_designs=sheet_catalog(tracker, can_manage),
                   **_tracker_configuration(tracker))
    if kb.category == 'business':
        context['digest_plan_id'] = tracker.report_plans.filter(writes_tracker=True, created_by=request.user).values_list('pk', flat=True).first()
    if can_manage and (not context['maintenance'] or context.get('digest_plan_id')):
        context.update(_library_editor_fields(request.user, kb, tracker))
        context["can_manage_contributors"] = access.can_manage_contributors(request.user, kb)
    from .tracker_subtables import specs
    if config_error:
        try:
            labels = [s.strip() for s in request.POST.get("fields_text", "").splitlines() if s.strip()]
            from .tracker_subtables import configure
            if "subtable_specs" in request.POST:
                context["subtable_specs"] = specs(configure([{"label": s} for s in labels], request.POST["subtable_specs"], tracker.fields))
        except ValueError:
            pass  # Invalid schema: preserve the last saved fields.
        context.update(config_error=config_error, instruction_text=request.POST.get("instruction", ""),
                       fields_text=request.POST.get("fields_text", ""))
    return render(request, "kb/tracker.html", context, status=400 if config_error else 200)



def _document_poll_delta(request, kb, versions, kind):
    from django.core.cache import cache
    stream, _, revision = request.GET.get("cursor", "").partition(".")
    if not re.fullmatch(r"[a-f0-9]{32}", stream):
        stream = uuid.uuid4().hex
    cache_key = f"doc-poll:{kind}:{request.user.pk}:{kb.pk}:{stream}"
    previous = cache.get(cache_key)
    incremental = bool(previous and previous[0] == revision)
    old = previous[1] if incremental else {}
    changed = [key for key, value in versions.items() if old.get(key) != value]
    next_revision = uuid.uuid4().hex
    cache.set(cache_key, (next_revision, versions), timeout=90)
    delta = {"cursor": f"{stream}.{next_revision}", "incremental": incremental,
             "removed": list(old.keys() - versions.keys())}
    if kind == "list":
        delta["order"] = list(versions) if not incremental or list(old) != list(versions) else []
    return delta, changed


def _document_list_status(request, kb, docs, feed_owned_child_ids):
    from .document_folders import filing
    from django.template.loader import render_to_string
    from . import access
    from .document_list import document_entries, entry_versions, list_needs_poll, load_updated_entries

    can_manage = access.can_manage_kb(request.user, kb)
    from .sharepoint_views import mailbox_retry_count
    entries = document_entries(kb, docs, metadata_only=True, manager=request.user if can_manage else None)
    versions = entry_versions(entries, feed_owned_child_ids, can_manage)
    delta, changed = _document_poll_delta(request, kb, versions, "list")
    rows = ""
    needs_refresh = False
    if changed:
        updated = list(load_updated_entries(kb, docs, [entries[key] for key in changed]))
        # A source can disappear between the status query and loading its row.
        needs_refresh = len(updated) != len(changed)
        if needs_refresh:
            delta["cursor"] = ""
        rows = render_to_string("kb/_document_rows.html", {
            "kb": kb, "can_manage": can_manage, "feed_owned_child_ids": feed_owned_child_ids,
            "document_entries": updated,
        }, request=request)
    _, chunks = kb.aggregate_counts()
    return JsonResponse({
        **delta, "rows_html": rows, "mail_retry_count": mailbox_retry_count(request.user, kb, entries),
        "filing": filing(kb, entries) if not kb.parent_id else None,
        "processing": needs_refresh or list_needs_poll(kb, entries), "kb_description": kb.description,
        "list_count": len(entries), "chunk_count": chunks,
    })


@_is_manager
@login_required
def doc_status_api(request, slug):
    """AJAX：返回该 KB 下所有文档的最新状态（供前端轮询）+ 进度百分比。

    文件夹则跨其所有子库扁平返回（用户只看到文档，不感知子库）。
    """
    from . import access as kb_access
    from .ingestion import document_progress
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.kb_accessible(request.user, kb):
        raise Http404("知识库不存在")
    feed_owned_child_ids = _feed_owned_child_ids(kb, request.user)
    docs = _scope_docs(kb, request.user, include_disabled=kb_access.can_manage_kb(request.user, kb))
    if request.GET.get("listing") == "1":
        return _document_list_status(request, kb, docs, feed_owned_child_ids)
    docs = docs.defer("html_content")
    if kb.purpose != KnowledgeBase.Purpose.GALLERY:
        docs = docs.defer("md_content")
    delta = {}
    if request.GET.get("poll") == "1":
        versions = {str(pk): (stamp, status, child_id in feed_owned_child_ids) for pk, stamp, status, child_id
                    in docs.order_by().values_list("pk", "updated_at", "status", "kb_id")}
        delta, changed = _document_poll_delta(request, kb, versions, "v1")
        delta["processing"] = any(v[1] in ("pending", "ocr", "indexing") for v in versions.values())
        if delta["incremental"]:
            docs = docs.filter(pk__in=changed)
    docs_data = [
        {
            "id": str(d.id),
            "name": d.original_name,
            "file_type": d.file_type or "",
            "status": d.status,
            "status_display": d.get_status_display(),
            "stage_detail": d.stage_detail or "",
            "progress": document_progress(d),
            "chunk_count": d.chunk_count,
            "error": d.error_msg[:100] if d.error_msg else "",
            "desc": d.description or "",
            "feed_owned": d.kb_id in feed_owned_child_ids,
            "preview_url": d.gallery_preview_url if kb.purpose == KnowledgeBase.Purpose.GALLERY else "",
        }
        for d in docs
    ]
    docs_total, chunks_total = kb.aggregate_counts()
    return JsonResponse({
        **delta, "docs": docs_data,
        "doc_count": docs_total,
        "chunk_count": chunks_total,
    })


@login_required
def doc_image(request, doc_id, name):
    """文档图片（OvisOCR3 提取的插图）。

    刻意不走 media/ 静态服务：这里做与查看页一致的部门级访问控制，
    防止跨部门文档图片被直接 URL 枚举。文件名是内容哈希，可长缓存。
    """
    import re as _re
    from django.http import FileResponse
    from . import access as kb_access
    from .pipeline import doc_image_dir

    if not _re.fullmatch(r"[0-9a-f]{32}(?:[0-9a-f]{32})?\.(jpg|jpeg|png|webp)", name, _re.IGNORECASE):
        raise Http404("图片不存在")
    doc = get_object_or_404(Document, id=doc_id)
    if not kb_access.kb_accessible(request.user, doc.kb):
        raise Http404("图片不存在")
    p = doc_image_dir(doc_id) / name
    if not p.is_file():
        raise Http404("图片不存在")
    mime = {
        ".png": "image/png", ".webp": "image/webp",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    }.get(p.suffix.lower(), "application/octet-stream")
    resp = FileResponse(p.open("rb"), content_type=mime)
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@login_required
def document_html(request, doc_id):
    """文档 HTML 查看页：渲染文档正文，支持 ?h= 高亮指定文本片段。

    - 若 html_content 为空但 md_content 有值 → 懒构建（安全网）。
    - ?h=<文本片段>：前端据此高亮（来源出处点击后携带）。
    - 部门过滤：所属库不可访问 → 404（不泄露存在性）。
    """
    from . import access as kb_access
    doc = get_object_or_404(Document.objects.select_related("kb"), id=doc_id)
    if not kb_access.kb_accessible(request.user, doc.kb):
        raise Http404("文档不存在")
    if not doc.html_content and doc.md_content:
        from .pipeline import build_doc_html
        build_doc_html(doc)
        doc.refresh_from_db()
    reader_kb = doc.kb
    source_item = None
    source_documents = []
    ask_record = None
    if doc.tracker_item_id:
        from .models import TrackerItem
        from .tracker_items import library_items
        item = TrackerItem.objects.select_related("tracker__kb").filter(pk=doc.tracker_item_id).first()
        if item and kb_access.kb_accessible(request.user, item.tracker.kb):
            scope = _scope_docs(item.tracker.kb, request.user)
            allowed = library_items(item.tracker.kb, scope).filter(pk=item.pk)
            sources = list(scope.filter(tracker_item_id__in=allowed.values("pk"))
                           .only("original_name", "file_type", "status", "description").order_by("created_at", "pk"))
            if any(source.pk == doc.pk for source in sources):
                ask_record = getattr(item, "row", None)
                if len(sources) > 1:
                    reader_kb, source_item, source_documents = item.tracker.kb, item, sources
    else:
        ask_record = doc.tracker_rows.filter(source_row__isnull=True, feed__isnull=True, report_number=0,
                                             tracker__enabled=True).select_related("tracker__kb").first()
    if ask_record and not (kb_access.kb_accessible(request.user, ask_record.tracker.kb)
                           and (ask_record.tracker.enabled or kb_access.can_manage_kb(request.user, ask_record.tracker.kb))):
        ask_record = None
    from .tracker_items import appendable_documents, supports_item_uploads
    append_kb = ask_record.tracker.kb if ask_record else (doc.kb.parent or doc.kb)
    if not (kb_access.can_manage_kb(request.user, append_kb) and supports_item_uploads(append_kb)
            and appendable_documents(append_kb, _scope_docs(append_kb, request.user), request.user).filter(pk=doc.pk).exists()):
        append_kb = None
    # 支持多个 ?h= 参数：每个是待高亮的文本片段（来源出处点击后携带）。
    # 限量防滥用（≤12 个 × ≤160 字符，与前端 slice(0,12) 对齐）；
    # 模板用 |json_script 渲染（XSS 安全，勿改回 |safe + json.dumps）。
    highlights = [h.strip()[:160] for h in request.GET.getlist("h") if h.strip()][:12]
    if highlights:
        from .team import record_source_visit
        record_source_visit(request.user, doc)
    from .pipeline import mount_doc_images, rewrite_img_srcs
    html_body = mount_doc_images(rewrite_img_srcs(doc.html_content or "", doc.id))
    # 原文对照（只有 PDF 有）：右侧渲染原页，正文里插页码锚点，点正文跳到所在页
    page_count = _pdf_page_count(doc)
    layout_version = ""
    if page_count:
        from .doc_pages import annotate_document
        from .ocr_geometry import layout_revision
        layout_version = layout_revision(doc.id, doc.file.path)
        html_body = annotate_document(doc, html_body, layout_version)
    if doc.file_type == 'pdf' and 'OCR did not finish this page, so its content is missing.' in html_body:
        html_body = html_body.replace('&gt; \u26a0\ufe0f <strong>本页 OCR 未完成，内容未能识别</strong>（',
                                      '<strong>本页 OCR 未完成，内容未能识别</strong>（').replace(
            '。 &gt; OCR did not finish this page, so its content is missing.',
            '。 OCR did not finish this page, so its content is missing.')
    from .document_outline import document_index, reader_target
    index = document_index(doc) if html_body else {"nodes": [], "units": [], "revision": ""}
    target = reader_target(index, request.GET)
    if target is not None:
        highlights = [target["quote"]] if target.get("quote") else []
    feed_record=None
    if doc.kb.slug.startswith('syncitem-'):
        from .models import FeedRecord
        feed_record=FeedRecord.objects.filter(document=doc).select_related('feed').first()
    return render(request, "kb/document_html.html", {
        'feed_record':feed_record,
        "doc": doc,
        "reader_kb": reader_kb,
        "source_item": source_item,
        "source_documents": source_documents,
        "ask_record": ask_record, "append_kb": append_kb,
        "html_body": html_body,
        "outline_nodes": index["nodes"],
        "passage_target": target,
        "highlights": highlights,
        "page_count": page_count,
        "layout_version": layout_version,
        "gallery_pages": range(page_count) if page_count and doc.visual_album and doc.status == Document.Status.COMPLETED else (),
    })


def _pdf_file(doc):
    """原文 PDF 的本地路径；不是 PDF 或文件已不在，返回 None。"""
    if doc.file_type != "pdf" or not doc.file or not doc.file.name:
        return None
    try:
        path = Path(doc.file.path)
    except (NotImplementedError, ValueError):
        return None
    return path if path.is_file() else None


def _pdf_page_count(doc):
    """原文 PDF 的页数；打不开返回 None（查看页退回没有原文栏的样子）。"""
    from .pdf_pages import PdfError, PdfPages
    pdf_path = _pdf_file(doc)
    if pdf_path is None:
        return None
    try:
        with PdfPages(pdf_path) as pdf:
            return len(pdf)
    except (OSError, PdfError) as exc:
        _log_render_failure("读原文页数", exc, doc=doc.id)
        return None


@login_required
@require_POST
def document_page_boxes(request, doc_id, number):
    from . import access as kb_access
    from .ocr_geometry import resolve_page_boxes
    from .ovisocr import ParseError
    from .pdf_pages import PdfError
    doc = get_object_or_404(Document.objects.select_related("kb"), id=doc_id)
    if not kb_access.kb_accessible(request.user, doc.kb):
        raise Http404("文档不存在")
    path = _pdf_file(doc)
    if path is None:
        raise Http404("原文不可用")
    revision = request.headers.get("X-Layout-Revision", "")
    try:
        boxes = resolve_page_boxes(doc.id, path, number, revision)
    except IndexError:
        raise Http404("页码超出原文范围")
    except ValueError:
        return JsonResponse({"error": "source_changed"}, status=409)
    except (OSError, PdfError, ParseError):
        return JsonResponse({"error": "layout_unavailable"}, status=503)
    response = JsonResponse({"revision": revision, "boxes": boxes})
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["GET"])
def document_page(request, doc_id, number):
    """文档查看页右侧的原文页：把 PDF 第 number 页（0 基）渲染成 JPEG。

    能看这篇文档就能取任何一页，越界 404。原文不会变，允许浏览器缓存一天。
    """
    from . import access as kb_access
    from .pdf_pages import PdfError, render_page_jpeg
    doc = get_object_or_404(Document, id=doc_id)
    if not kb_access.kb_accessible(request.user, doc.kb):
        raise Http404("文档不存在")
    pdf_path = _pdf_file(doc)
    if pdf_path is None:
        raise Http404("原文不是 PDF 或文件已删除")
    try:
        data = render_page_jpeg(pdf_path, number, max_side=2000)
    except IndexError:
        raise Http404("页码超出原文范围")  # noqa: B904
    except (OSError, PdfError) as exc:
        _log_render_failure("原文页渲染", exc, doc=doc_id, page=number)
        return HttpResponse("原页渲染失败，请检查原文文件", status=500)
    resp = HttpResponse(data, content_type="image/jpeg")
    resp["Cache-Control"] = "private, max-age=86400"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


# ------------------------------------------------------------------
# 证据面板（chunk 级定位：渲染原 PDF 页 + bbox 红圈圈选）
# ------------------------------------------------------------------
def _evidence_prov(request, chunk_id):
    """取 chunk 溯源行并做部门访问控制（不可见 = 404，不泄露存在性）。"""
    from . import access as kb_access
    from .models import ChunkProvenance

    prov = (ChunkProvenance.objects.select_related("document", "document__kb")
            .filter(chunk_id=chunk_id).first())
    if prov is None or not kb_access.kb_accessible(request.user, prov.document.kb):
        raise Http404("证据不存在")
    return prov


@login_required
def evidence_preview(request, chunk_id):
    """证据预览（JSON）：页码区间 + 归一化 bbox 块列表 + chunk 原文。

    无溯源行（照片直传 / 溯源功能前入库的文档）→ 200 + ok:false，
    前端提示「暂无定位数据」而非报 404 错误。
    """
    from . import access as kb_access
    from .models import ChunkProvenance
    from .provenance import get_chunk_text, valid_bbox

    prov = (ChunkProvenance.objects.select_related("document", "document__kb")
            .filter(chunk_id=chunk_id).first())
    if prov is None:
        return JsonResponse({"ok": False, "reason": "no_provenance",
                             "chunk_id": chunk_id})
    doc = prov.document
    if not kb_access.kb_accessible(request.user, doc.kb):
        raise Http404("证据不存在")
    has_pdf = False
    if doc.file_type == "pdf" and doc.file and doc.file.name:
        try:
            has_pdf = Path(doc.file.path).is_file()
        except (NotImplementedError, ValueError):
            has_pdf = False
    return JsonResponse({
        "ok": True,
        "chunk_id": prov.chunk_id,
        "doc_id": str(doc.id),
        "source": doc.original_name,
        "pages": [prov.page_start, prov.page_end],
        "page_label": prov.page_label(),
        "blocks": prov.blocks,
        "source_pages": sorted({b["page"] for b in prov.blocks
                                if isinstance(b, dict) and type(b.get("page")) is int}),
        "location_precision": "region" if any(valid_bbox(b.get("bbox")) for b in prov.blocks
                                              if isinstance(b, dict)) else "page",
        "has_pdf": has_pdf,
        "quote": get_chunk_text(prov.kb_slug, prov.chunk_id)[:800],
    })


@login_required
def evidence_page_png(request, chunk_id):
    """渲染 chunk 所在的原 PDF 页为 PNG（PDFium 2x）。

    ?page=N 指定页（0 基，跨页 chunk 翻页用），默认 chunk 起始页。
    """
    from .pdf_pages import PdfError, render_page_png
    prov = _evidence_prov(request, chunk_id)
    doc = prov.document
    if doc.file_type != "pdf" or not doc.file or not doc.file.name:
        raise Http404("原文不是 PDF 或文件已删除")
    try:
        pdf_path = Path(doc.file.path)
    except (NotImplementedError, ValueError):
        raise Http404("原文不可用")  # noqa: B904
    if not pdf_path.is_file():
        raise Http404("原文文件已删除")

    try:
        page_no = int(request.GET.get("page", prov.page_start))
    except (TypeError, ValueError):
        return HttpResponse("无效页码", status=400)
    source_pages = {b.get("page") for b in prov.blocks if isinstance(b, dict)}
    if not source_pages:
        source_pages = set(range(prov.page_start, prov.page_end + 1))
    if page_no < 0 or page_no not in source_pages:
        raise Http404("该页不属于此证据")
    try:
        data = render_page_png(pdf_path, page_no)
    except IndexError:
        raise Http404("证据页码与原文不一致，请重新建立定位")  # noqa: B904
    except (OSError, PdfError) as exc:
        _log_render_failure("证据页渲染", exc, chunk=chunk_id, page=page_no)
        return HttpResponse("原页渲染失败，请检查原文或重新建立定位", status=500)
    resp = HttpResponse(data, content_type="image/png")
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@login_required
def document_slices(request, doc_id):
    """引用切片查看页：左侧命中切片列表，右侧切片内容（带高亮）。

    引用点击后先看「检索命中了哪些切片」；一键跳整篇文档（document_html，
    高亮参数原样透传）。切片来自关键词索引（与向量库同源写入，且天然是
    「嵌入用纯文本」）；索引缺失或无命中时回退整篇页。
    """
    import html as html_mod
    import re as re_mod
    from urllib.parse import urlencode

    from django.urls import reverse

    from . import access as kb_access
    from . import keyword_index

    doc = get_object_or_404(Document, id=doc_id)
    if not kb_access.kb_accessible(request.user, doc.kb):
        raise Http404("文档不存在")

    highlights = [h.strip()[:160] for h in request.GET.getlist("h") if len(h.strip()) >= 3][:12]
    selected_ids = {cid for cid in request.GET.getlist('chunk')[:16] if 0<len(cid)<=500}
    full_doc_url = reverse("kb:document_html", args=[doc.id])
    if highlights:
        full_doc_url += "?" + urlencode({"h": highlights}, doseq=True)

    def _fallback():
        return redirect(full_doc_url)

    chunks = keyword_index.get_chunks(doc.kb.slug, doc.original_name, document_id=doc.pk)
    if selected_ids and not selected_ids.issubset({row.get('chunk_id') for row in chunks}):
        return HttpResponse('所选引用片段已变化或不属于此文档，请重新检索。',status=410)
    if not chunks or not highlights and not selected_ids:
        return _fallback()

    # 命中判定：短语（小写比较）出现在切片正文即算命中；命中数多者优先，
    # 同数按文档顺序。≤30 片防止短语过短（如「饮片」）时列表爆炸。
    lows = [h.lower() for h in highlights]
    scored: list[tuple[int, int, dict, list[str]]] = []
    for idx, ch in enumerate(chunks):
        if selected_ids and ch.get('chunk_id') not in selected_ids:
            continue
        text_l = ch["text"].lower()
        hits = [h for h, lh in zip(highlights, lows) if lh in text_l]
        if hits or selected_ids:
            scored.append((len(hits), idx, ch, hits))
    if not scored:
        return _fallback()
    scored.sort(key=(lambda x:x[1]) if selected_ids else (lambda x:(-x[0],x[1])))

    # 单趟标记：所有短语合成一个交替正则（长短语优先，避免短词先吃掉长词），
    # 在「已转义」的文本上一次性替换，杜绝 <mark> 嵌套。
    def _marked(esc_text: str, phrases: list[str]) -> str:
        if not phrases:
            return esc_text
        alts = [re_mod.escape(html_mod.escape(p)) for p in sorted(set(phrases), key=len, reverse=True)]
        pat = re_mod.compile("|".join(alts), re_mod.IGNORECASE)
        return pat.sub(lambda m: '<mark class="cite-hit">' + m.group(0) + "</mark>", esc_text)

    slices = []
    for rank, (_n, _idx, ch, hits) in enumerate(scored[:30], start=1):
        esc = html_mod.escape(ch["text"])
        marked = _marked(esc, hits)
        # 列表摘要：首个命中前后各 ~50 字（含标记），比从头截取更利于挑选
        m = re_mod.search(r"<mark", marked)
        if m:
            start = max(0, m.start() - 50)
            snip = marked[start:start + 160]
            if start > 0:
                snip = "…" + snip
        else:
            snip = marked[:160]
        slices.append({
            "no": rank, "section": ch["section"] or "正文",
            "marked": marked, "snippet": snip, "hit_count": len(hits),
        })
    from .team import record_source_visit
    record_source_visit(request.user, doc)
    return render(request, "kb/slices.html", {
        "doc": doc,
        "slices": slices,
        "phrase_count": len(highlights),
        "full_doc_url": full_doc_url,
    })


# ------------------------------------------------------------------
# 问答页（所有登录用户）
# ------------------------------------------------------------------
@login_required
def ask(request):
    """问答主页：提问 + 历史会话列表。

    Agent 根据本轮可见的知识库清单选择检索来源。
    侧边栏会话按部门过滤（KB 已不可访问的旧会话不再显示）。
    """
    from . import access as kb_access
    # 注意：Conversation 上过滤要走 kb__department（kb_q 的裸 department 只适用于 KB 查询集）
    conversations = (
        Conversation.objects.filter(user=request.user)
        .filter(kb_access.conversation_q(request.user))
        .select_related("kb").only("id", "title", "thread_id", "kb__name", "updated_at", "created_at")
    )
    import re
    active=request.GET.get('conv','')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',active):active=''
    from .chat_scope import resolve
    scope = resolve(request.user, request.GET.get("scope_kb"), request.GET.get("scope_row"))
    embedded=request.GET.get('embed')=='1'
    response=render(request, "kb/ask.html" if embedded else "kb/assistant.html", {
        "pyodide_index_url": settings.PYODIDE_INDEX_URL,
        "conversations": conversations,
        "active_thread": active, "initial_scope": scope.public() if scope else None,
        "chat_embedded":embedded,"assistant_auto_open":not embedded,"assistant_thread":active,
    })
    response['X-Frame-Options']='SAMEORIGIN'
    return response


def _route_kb_by_question(message: str, user):
    """问题文本 → 名称最相关的文件夹或文档库（词面路由，交给 agent 前的确定性预定位）。

    问题里明确出现某个库名或文档名（如用户提供的完整文档名称）时直接定位到该库，
    避免 agent 在明显无关的库上浪费检索。保守策略：只有唯一强命中才返回，
    同一文件夹内同分允许覆盖中英文文档；无关范围同分或无命中返回 None。
    """
    from . import access as kb_access

    text = (message or "").lower()
    if not text.strip():
        return None
    scores: list[tuple[int, object]] = []  # (score, kb)
    from django.db.models import Prefetch
    libraries = kb_access.model_source_libraries(KnowledgeBase.objects.filter(kb_access.kb_q(user)))
    routing_files = Document.objects.filter(status=Document.Status.COMPLETED).only("kb_id", "original_name")
    for kb in libraries.prefetch_related(Prefetch("documents", queryset=routing_files)):
        # 库名 + 管理员描述 + 文档名：描述常含主题关键词（如「NDT inspection
        # GB standard」）——纯中文库名对英文提问零命中，靠描述才能路由到正确文件夹
        names = [kb.name, kb.description or ""] + [d.original_name for d in kb.documents.all()]
        score = 0
        for name in names:
            n = (name or "").lower().strip()
            if not n:
                continue
            if n in text:  # 完整名称出现 → 强信号
                score = max(score, len(n))
                continue
            stem = re.sub(r"\.[a-z0-9]+$", "", n)
            # A model prefix and a document suffix are not part of the device
            # name: FL-8B漂流 使用说明书 -> 漂流. No equipment alias dictionary.
            for phrase in re.findall(r"[\u4e00-\u9fff]+", stem):
                subject = re.sub(r"(?:使用说明书|操作手册|维护手册|说明书|手册)$", "", phrase)
                if len(subject) >= 2 and subject not in {"使用", "操作", "维护", "测试", "通用"} and subject in text:
                    score = max(score, min(len(subject), 8))
            for tok in re.split(r"[^0-9a-z\u4e00-\u9fff]+", stem):
                if not tok:
                    continue
                if tok.isascii():
                    # 2 字符纯字母 token（dr/en/mm）噪声大（子串误命中）→ 必须含数字（p8/g9）
                    if len(tok) < 2 or (len(tok) == 2 and not any(c.isdigit() for c in tok)):
                        continue
                    if len(tok) >= 6:
                        # 长编号/代号支持前缀提及（sdlspdrtp → sdlspdrtp0003）
                        for cut in range(len(tok), 5, -1):
                            if tok[:cut] in text:
                                score = max(score, min(cut, 8))
                                break
                    elif tok in text:
                        score = max(score, min(len(tok), 8))
                elif len(tok) >= 2 and tok in text:  # CJK 连续段整体出现
                    score = max(score, min(len(tok), 8))
        scores.append((score, kb))
    if not scores:
        return None
    scores.sort(key=lambda t: t[0], reverse=True)
    top1, top2 = scores[0][0], (scores[1][0] if len(scores) > 1 else 0)
    # 唯一强命中（≥2 字符且严格领先）才定位；平分视为歧义，不干预
    if top1 < 2:
        return None
    if top1 > top2:
        return scores[0][1]
    tied = [kb for score, kb in scores if score == top1]
    roots = {kb.pk if kb.is_folder else (kb.parent_id or kb.pk) for kb in tied}
    if len(roots) == 1:
        documents = [kb for kb in tied if not kb.is_folder]
        if len(documents) == 1:
            return documents[0]
        return KnowledgeBase.objects.filter(kb_access.kb_q(user), pk=next(iter(roots))).first()
    return None


@login_required
@require_http_methods(["POST"])
async def chat_stream(request):
    """SSE 流式问答端点。

    参数: message, thread_id；知识库由代理在需要资料时自行选择。
    仅接受带 CSRF 校验的 POST——此前 csrf_exempt + 允许 GET 时，外站可用
    <img src=...?message=...> 伪造受害者名下的消息并消耗本地 GPU。
    """
    from .agent import run_agent_stream
    from .config import llm_settings, retrieval_settings

    import time
    requested_at = time.monotonic()
    typed_message = (request.POST.get("message") or "").strip()
    message = typed_message
    thread_id = request.POST.get("thread_id") or ""
    uploads = request.FILES.getlist("files")
    if not message and uploads:
        message = "Please review the attached files."

    if not message:
        return HttpResponse("missing 'message'", status=400)
    if not thread_id:
        return HttpResponse("missing 'thread_id'", status=400)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', thread_id):
        return JsonResponse({"message": "会话标识无效，请新建对话后重试。"}, status=400)

    from .personal_memory import apply_teaching, parse_teaching, resolve_teaching
    from .db_retry import retry_on_db_lock
    candidate = parse_teaching(message)
    if uploads and candidate and not candidate.alias_change and candidate.action not in ("address", "forget_address"):
        candidate = None
    english = getattr(request, "LANGUAGE_CODE", "").startswith("en")

    # 在同步上下文里一次性解析配置 + 取/建会话（避免在 async 生成器中访问数据库）
    from django.db import transaction, IntegrityError
    saved_uploads = []

    def cleanup_uploads():
        for attachment in saved_uploads:
            try:
                attachment.file.delete(save=False)
            except OSError:
                pass

    @transaction.atomic
    def _prepare():
        from . import access as kb_access

        from .chat_scope import ChatScope, resolve
        requested_scope = resolve(request.user, request.POST.get("scope_kb"), request.POST.get("scope_row"))
        user_depts = kb_access.user_departments(request.user)
        from . import chat_collection, chat_intent, feed_reports
        # Reject access details before the first line can become a conversation title.
        task_hint = chat_intent.COLLECT.search(message) or chat_intent.REMOTE.search(message)
        if task_hint and chat_collection.contains_secrets(message):
            return None, None, False, "credential_in_chat"
        # Retrieval scope comes from an explicit choice when the thread is created.
        from .manual_overview import is_manual_overview
        # 首条消息 → 创建会话；标题取消息前 30 字
        conv, created = Conversation.objects.get_or_create(
            thread_id=thread_id,
            defaults={
                "user": request.user,
                "kb": requested_scope.kb if requested_scope else None,
                "scope_row": requested_scope.row if requested_scope else None,
                "scope_kind": ("record" if requested_scope.row else "kb") if requested_scope else "",
                "title": message[:30],
            },
        )
        # 安全：会话必须属于当前用户
        if conv.user_id != request.user.id:
            return None, None, False, "forbidden"
        # A legacy authorization-only KB never implicitly scopes retrieval.
        if not kb_access.conversation_accessible(request.user,conv):
            return None, None, False, "forbidden"
        if not task_hint and (conv.agent_context or {}).get("collection_answer") and chat_collection.contains_secrets(message):
            return None, None, False, "credential_in_chat"
        scope = ChatScope(conv.kb, conv.scope_row) if conv.scope_kind else None
        if requested_scope and (not scope or scope.kb.pk != requested_scope.kb.pk or
                                conv.scope_row_id != (requested_scope.row.pk if requested_scope.row else None)):
            raise ValueError("请新建对话以切换查询范围。")
        from .answer_tasks import ACTIVE, reconcile
        reconcile(list(conv.messages.filter(completion_status__in=ACTIVE)))
        if conv.messages.filter(completion_status__in=ACTIVE).exists():
            return conv, None, False, "answer active"
        instruction = resolve_teaching(conv, candidate)
        question = instruction.question if instruction and instruction.question else message
        receipt = ""
        if instruction:
            user_message = Message.objects.create(conversation=conv, role=Message.Role.USER,
                                                  content=message, memory_command=True)
            receipt = apply_teaching(user_message, instruction, english=english)
            if not instruction.question and not uploads:
                Message.objects.create(conversation=conv, role=Message.Role.AI, content=receipt,
                                       completion_status="complete")
                conv.save(update_fields=["updated_at"])
                return conv, {"memory_reply": receipt, "user_message_id": user_message.pk}, created, None
            if uploads and not instruction.question:
                question = "Please review the attached files."

        overview_kb = None
        if is_manual_overview(question):
            if not scope:
                overview_kb = _route_kb_by_question(question, request.user)
            elif not scope.row:
                overview_kb = scope.kb
        from .answer_tasks import service_limits
        current_llm = llm_settings()
        from .chat_attachments import prepare_uploads, save_attachments, attachment_info, validate_conversation_context
        prepared_uploads = prepare_uploads(uploads, vision=bool(current_llm.get("vision"))) if uploads else []
        validate_conversation_context(conv, prepared_uploads, vision=bool(current_llm.get("vision")))
        from .history import conversation_history
        conversation_context, published_history = conversation_history(
            conv, request.user, enhanced=current_llm.get("qa_enhance", False))
        if not instruction:
            user_message = Message.objects.create(conversation=conv, role=Message.Role.USER, content=message)
        if prepared_uploads:
            saved_uploads.extend(save_attachments(user_message, prepared_uploads))
        conv.save(update_fields=["updated_at"])
        answer = Message.objects.create(conversation=conv, role=Message.Role.AI, content="", completion_status="queued")
        # A scope is immutable for a thread. Discard old tool results if a
        # supporting file left the selected record while the chat was closed.
        allowed_slugs = sorted(scope.slugs(request.user) if scope else kb_access.accessible_doc_slugs(request.user))
        record_members = []
        if scope and scope.row:
            record_members = sorted(str(pk) for pk in scope.documents(request.user).values_list("pk", flat=True))
            previous = (conv.agent_context or {}).get("record_members", [])
            if not set(previous).issubset(record_members):
                conversation_context = {}
        if scope and not conversation_context:
            published_history = []
        cfg = {
            "record_members": record_members,
            "conversation_id": str(conv.pk),
            "allowed_kb_slugs": allowed_slugs,
            "search_scope": scope.public() if scope else None,
            "answer_id": answer.pk,
            "llm": current_llm,
            "answer_services": service_limits(current_llm),
            "published_history": published_history,
            "conversation_context": conversation_context,
            "user_id": request.user.id,
            "use_personal_memory": True,
            "memory_input": question if typed_message and (not instruction or instruction.question) else "",
            "memory_english": english,
            "recent_memory_ids": (conv.agent_context.get("taught_alias_ids", []) +
                                  conv.agent_context.get("recent_personal_memories", []) if isinstance(conv.agent_context, dict) else []),
            "memory_receipt": receipt,
            "question": question,
            "top_k": retrieval_settings()["top_k"],
            "department": user_depts,
            "overview_kb_slug":overview_kb.slug if overview_kb else "",
            "attachment_ids": [str(attachment.pk) for attachment in saved_uploads],
            "attachment_info": [attachment_info(attachment) for attachment in saved_uploads],
            "user_message_id": user_message.pk,
            "report_site": feed_reports.request_site(request),
        }
        return conv, cfg, created, None

    try:
        prepare = retry_on_db_lock(base_delay=.04, message="个人记忆正在更新，请稍后重试。")(_prepare) if candidate and not uploads else _prepare
        prepared = await sync_to_async(prepare)()
    except IntegrityError:
        cleanup_uploads()
        return JsonResponse({"message": "该会话已有回答任务，请等待或停止后再提问。"}, status=409)
    except ValueError as exc:
        cleanup_uploads()
        return JsonResponse({"message": str(exc)}, status=400)
    except Exception:
        cleanup_uploads()
        raise
    conv, agent_config, _created, prep_err = prepared
    if prep_err == "credential_in_chat":
        return JsonResponse({"code": prep_err, "message": (
            "Use a URL without credentials. Enter credentials in the task's access settings."
            if english else "请发送不含密钥的网址。账号、密码或令牌请在任务卡的访问设置里填写。")}, status=400)
    if prep_err == "answer active":
        return JsonResponse({"message": "该会话已有回答任务，请等待或停止后再提问。"}, status=409)
    if conv is None:
        return HttpResponse("forbidden", status=403)

    full_thread = conv.thread_id  # 会话的稳定 thread_id（直接用作 checkpointer key）

    async def memory_events():
        yield "event: attachments\ndata: " + json.dumps({"message_id": agent_config["user_message_id"], "attachments": []}) + "\n\n"
        yield "event: token\ndata: " + json.dumps({"text": agent_config["memory_reply"]}, ensure_ascii=False) + "\n\n"
        yield 'event: citations\ndata: {"citations":[],"replace":true}\n\n'
        yield "event: done\ndata: {}\n\n"

    async def event_stream():
        from .streaming import bounded_events
        ai_chunks = []
        turn_citations = []
        turn_verify = None
        has_answer_text = False
        failed = False
        complete = False
        import asyncio
        import time
        first_token_ms = None
        last_save = 0
        failure_reason = ""
        finalized = False
        async def save_snapshot():
            text = "".join(ai_chunks).strip()
            if agent_config["memory_receipt"]:
                text = (agent_config["memory_receipt"] + "\n\n" + text).rstrip()
            @retry_on_db_lock(base_delay=.04, message="回答记录正在更新，请稍后重试。")
            @transaction.atomic
            def persist():
                next_context = agent_config.get("next_context") or {}
                if next_context and agent_config["record_members"]:
                    next_context["record_members"] = agent_config["record_members"]
                Message.objects.filter(pk=agent_config["answer_id"]).update(
                    content=text, citations=turn_citations, first_token_ms=first_token_ms,
                    failure_reason="" if complete else failure_reason[:500],
                    completion_status=("complete" if complete else "incomplete") if finalized else "running",
                    verified=bool(complete and agent_config["llm"].get("qa_enhance") and turn_verify and turn_verify.get("ok")),
                    personal_memory_refs=({**next_context.get("personal_memory_refs", {}),
                                           **agent_config.get("written_memory_refs", {}),
                                           **agent_config.get("superseded_memory_refs", {})} if complete else {}),
                )
                if complete and next_context:
                    Conversation.objects.filter(pk=conv.pk, user_id=request.user.pk).update(
                        agent_context=next_context)
                if complete and agent_config.get("automation_kind"):
                    from .models import ChatAutomation
                    ChatAutomation.objects.get_or_create(answer_id=agent_config["answer_id"],
                        defaults={"kind": agent_config["automation_kind"], "inline": bool(agent_config.get("inline_question"))})
            await sync_to_async(persist)()
        try:
            yield "event: attachments\ndata: " + json.dumps({
                "message_id": agent_config["user_message_id"],
                "attachments": agent_config["attachment_info"],
            }, ensure_ascii=False) + "\n\n"
            if agent_config["memory_receipt"]:
                receipt = agent_config["memory_receipt"] + "\n\n"
                yield "event: token\ndata: " + json.dumps({"text": receipt}, ensure_ascii=False) + "\n\n"
            from contextlib import aclosing
            async with aclosing(bounded_events(run_agent_stream(
                agent_config["question"], full_thread, "", agent_config,
            ), timeout=settings.QA_TURN_TIMEOUT)) as events:
                async for event_type, payload in events:
                    if event_type == "error":
                        failed = True
                        failure_reason = payload.get("message") or "问答服务返回错误。"
                    elif event_type == "token":
                        text = payload.get("text", "")
                        if text.strip() and not payload.get("memory_receipt"):
                            has_answer_text = True
                        if first_token_ms is None and text.strip():
                            first_token_ms = round((time.monotonic() - requested_at) * 1000)
                        ai_chunks.append(text)
                    elif event_type == "citations":
                        from .publication import citation_key
                        # Do not save partial prose without the now-revoked references
                        # that would otherwise keep it hidden in conversation history.
                        if payload.get("source_changed"):
                            ai_chunks.clear()
                        merged = {} if payload.get('replace') else {citation_key(c): c for c in turn_citations}
                        merged.update({citation_key(c): c for c in (payload.get("citations") or [])})
                        turn_citations[:] = list(merged.values())
                    elif event_type == "verify":
                        turn_verify = payload
                    if event_type in ("token", "citations", "error") and (time.monotonic() - last_save >= .5 or event_type != "token"):
                        await save_snapshot()
                        last_save = time.monotonic()
                    yield f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            finalized = True
            saved_only = (agent_config.get("written_memory_refs") or agent_config.get("memory_maintained")) and agent_config.get("next_context")
            complete = not failed and (has_answer_text or bool(saved_only))
            verification_failed = turn_verify is not None and not turn_verify.get("ok")
            # An explicit verified-export request can enable verification during
            # a normal turn. Its outcome matters even when the site flag is off.
            if verification_failed:
                complete = False
            if agent_config["llm"].get("qa_enhance") and not (turn_verify and turn_verify.get("ok")):
                complete = False
            if not complete and not failure_reason:
                if verification_failed:
                    failure_reason = "答案未通过来源核对，草稿未发布。请明确资料范围或补充所需条件后重试。"
                elif agent_config["llm"].get("qa_enhance"):
                    failure_reason = "答案核对未完成，草稿未发布。请重试。"
                else:
                    failure_reason = "模型结束了请求，但没有返回答案正文。"
            await save_snapshot()
            if complete and agent_config.get("automation_kind"):
                action = agent_config.get("inline_card") or {"kind": agent_config["automation_kind"], "answer": agent_config["answer_id"]}
                if agent_config.get("inline_question"):
                    action.update(inline=True, inline_latest=True, draft="")
                yield f"event: automation\ndata: {json.dumps(action)}\n\n"
            if not complete and not failed:
                yield f"event: error\ndata: {json.dumps({'message': failure_reason}, ensure_ascii=False)}\n\n"
        except Exception:
            finalized = True
            complete = False
            failure_reason = "问答服务异常，请重试。"
            import logging
            logging.getLogger(__name__).exception("Answer stream failed thread=%s", full_thread)
            yield 'event: error\ndata: {"message":"问答服务异常，回答未完成，请重试。"}\n\n'
        finally:
            finalized = True
            # Only an explicit stop or process shutdown cancels generation.
            if not complete and not failure_reason:
                failure_reason = "回答任务已停止。"
            import logging
            logging.getLogger(__name__).info("Answer ended thread=%s complete=%s chars=%s reason=%s", full_thread, complete, sum(map(len, ai_chunks)), failure_reason)
            await asyncio.shield(save_snapshot())

    from .answer_tasks import start
    if "memory_reply" in agent_config:
        events = memory_events()
    else:
        run = start(agent_config["answer_id"], event_stream, agent_config.pop("answer_services"))
        events = run.subscribe()
    resp = StreamingHttpResponse(events, content_type="text/event-stream")
    resp["Cache-Control"] = "no-cache"
    resp["X-Accel-Buffering"] = "no"
    return resp


@login_required
def conversation_messages(request, thread_id):
    """返回某会话的历史消息（JSON），供前端打开会话时渲染。

    部门过滤：会话所属 KB 已不可访问时返回 404（与侧边栏不可见一致）。
    """
    from . import access as kb_access
    conv = get_object_or_404(Conversation, thread_id=thread_id, user=request.user)
    if not kb_access.conversation_accessible(request.user,conv):
        raise Http404("会话不存在")
    from .answer_tasks import ACTIVE, reconcile, state
    reconcile(list(conv.messages.filter(completion_status__in=ACTIVE)))
    active = conv.messages.filter(completion_status__in=ACTIVE).first()
    from .chat_attachments import attachment_info
    from django.db.models import Exists, OuterRef
    from . import chat_automation
    from .models import ConnectorDraft
    records = (conv.messages.select_related("chatautomation")
               .annotate(pending_delivery=F("chatautomation__draft__collect_then_deliver"),
                         superseded=Exists(ConnectorDraft.objects.filter(parent_id=OuterRef("chatautomation__draft_id"))))
               .prefetch_related("attachments").order_by("created_at", "pk"))
    msgs = [{"role": item.role, "content": item.content, "citations": item.citations,
             **({"automation": chat_automation.card(item.chatautomation, pending_delivery=item.pending_delivery,
                                                     latest=not item.superseded)}
                if hasattr(item, "chatautomation") and item.completion_status == "complete" else {}),
             "completion_status": item.completion_status, "failure_reason": item.failure_reason,
             "attachments": [attachment_info(attachment) for attachment in item.attachments.all()]}
            for item in records]
    from .publication import visible_citations
    checked = {}  # The messages of one conversation name the same documents again and again.
    for msg in msgs:
        if msg["role"] == Message.Role.AI and msg["citations"] and not visible_citations(msg["citations"], request.user, checked):
            msg["content"] = "此回答的来源已不可访问或已变化，请重新检索。"
            msg["citations"] = []
    from .history import mark_legacy_visuals
    mark_legacy_visuals(msgs, conv.agent_context)
    from .citation_numbers import annotate_citations, visible_kb_names
    citation_names = visible_kb_names([citation for msg in msgs for citation in msg['citations']], request.user)
    for msg in msgs:
        if msg['role'] == Message.Role.AI and msg['citations']:
            annotate_citations(msg['citations'], kb_names=citation_names, display_only=True)
    from .chat_scope import ChatScope
    scope = ChatScope(conv.kb, conv.scope_row).public() if conv.scope_kind else None
    return JsonResponse({"thread_id": conv.thread_id, "title": conv.title, "search_scope": scope,
                         "kb_slug": "", "messages": msgs,
                         "active_answer": ({"id": active.pk, **(state(active.pk) or {})} if active else None)})


@login_required
@require_http_methods(["GET", "HEAD"])
def chat_attachment(request, attachment_id):
    """Serve private chat files only to the owner of an accessible conversation."""
    from django.http import FileResponse
    from .models import ChatAttachment
    from .access import conversation_accessible

    attachment = get_object_or_404(
        ChatAttachment.objects.select_related('message__conversation__kb__parent'),
        pk=attachment_id, message__conversation__user=request.user,
    )
    if not conversation_accessible(request.user, attachment.message.conversation):
        raise Http404("附件不存在")
    try:
        source = attachment.file.open('rb')
    except (OSError, ValueError):
        raise Http404("附件不存在")
    response = FileResponse(source, as_attachment=attachment.kind != 'image',
                            filename=attachment.original_name, content_type=attachment.content_type)
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'; sandbox"
    return response


@login_required
def conversation_states(request):
    from django.db.models import Max, Q
    from . import access as kb_access
    from .answer_tasks import ACTIVE, reconcile
    conversations = Conversation.objects.filter(user=request.user).filter(kb_access.conversation_q(request.user))
    active = Message.objects.filter(conversation__in=conversations, completion_status__in=ACTIVE)
    reconcile(active.only('pk', 'created_at', 'completion_status').iterator())
    rows = conversations.only('thread_id', 'title', 'last_read_answer_id', 'updated_at').annotate(
        latest_answer=Max('messages__id', filter=Q(messages__role='ai', messages__completion_status='complete')),
        active_answer=Max('messages__id', filter=Q(messages__completion_status__in=ACTIVE)),
    )
    return JsonResponse({'conversations': [
        {'thread_id': row.thread_id, 'title': row.title,
         'running': bool(row.active_answer), 'answer_id': row.latest_answer or 0,
         'unread': bool(row.latest_answer and row.latest_answer > row.last_read_answer_id)}
        for row in rows
    ]})


@login_required
@require_http_methods(["POST"])
def conversation_read(request, thread_id):
    from . import access as kb_access
    conv = get_object_or_404(Conversation, thread_id=thread_id, user=request.user)
    if not kb_access.conversation_accessible(request.user,conv):
        raise Http404("会话不存在")
    try:
        answer_id = int(request.POST.get('answer_id', '0'))
    except (ValueError, TypeError):
        return JsonResponse({'error': 'invalid answer_id'}, status=400)
    if not conv.messages.filter(pk=answer_id, role='ai', completion_status='complete').exists():
        return JsonResponse({'error': 'answer not complete'}, status=400)
    # A stale click cannot mark a newer completion as read or move the cursor back.
    Conversation.objects.filter(pk=conv.pk, last_read_answer_id__lt=answer_id).update(last_read_answer_id=answer_id)
    return JsonResponse({'ok': True, 'answer_id': answer_id})


@login_required
@require_http_methods(["POST"])
def conversation_stop(request, thread_id):
    from . import access as kb_access
    from .answer_tasks import ACTIVE, stop
    conv = get_object_or_404(Conversation, thread_id=thread_id, user=request.user)
    if not kb_access.conversation_accessible(request.user,conv):
        raise Http404("会话不存在")
    count = sum(stop(row.pk) for row in conv.messages.filter(completion_status__in=ACTIVE))
    return JsonResponse({"ok": True, "stopping": bool(count)})


@login_required
@require_http_methods(["POST"])
def conversation_clear(request):
    """Clear all of the signed-in user's conversations, including hidden legacy chats."""
    from .answer_tasks import ACTIVE, stop

    with transaction.atomic():
        conversations = Conversation.objects.filter(user=request.user)
        active_ids = Message.objects.filter(
            conversation__in=conversations, completion_status__in=ACTIVE,
        ).values_list('pk', flat=True)
        for answer_id in active_ids:
            stop(answer_id)
        _, deleted = conversations.delete()
    return JsonResponse({"ok": True, "deleted": deleted.get(Conversation._meta.label, 0)})


@login_required
@require_http_methods(["POST"])
def conversation_delete(request, thread_id):
    """删除某会话（仅元数据 + 消息；checkpointer 数据保留无妨）。

    幂等：会话已不存在时返回 JSON 成功，前端无需报错。
    """
    conv = Conversation.objects.filter(thread_id=thread_id, user=request.user).first()
    if conv is None:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"ok": True, "already_deleted": True,
                                 "message": "会话不存在或已被删除。"})
        messages.info(request, "该会话不存在或已被删除。")
        return redirect("kb:ask")
    from .answer_tasks import ACTIVE, stop
    for answer in conv.messages.filter(completion_status__in=ACTIVE):
        stop(answer.pk)
    conv.delete()
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "thread_id": thread_id})
    messages.success(request, "会话已删除。")
    return redirect("kb:ask")


# ------------------------------------------------------------------
# 搜索（模糊搜索：图纸号 / 部件名称 → 表格化展示）
# ------------------------------------------------------------------
def _semantic_matches(user, query: str, k: int = 8) -> list[dict]:
    """综合搜索的语义命中：与问答页同一条混合检索链路
    （WeMM 向量 + 关键词双路 → RRF 融合 → rerank 精排），跨库用 search_folder 扇出。

    部门过滤与手册路一致（通用 ∪ 账号所属全部部门）；只检索已建向量的库（chunk_count>0，
    也让测试库天然跳过）；任何失败降级为空列表，不影响页面其它区块。
    """
    import logging as _logging

    from . import access as kb_access
    from .retriever import _image_distance, search_folder

    slugs = list(
        KnowledgeBase.objects.filter(
            is_folder=False, chunk_count__gt=0,
        ).filter(kb_access.kb_q(user)).values_list("slug", flat=True)
    )
    if not slugs:
        return []
    try:
        results = search_folder(slugs, query, k=k, include_images=True)
    except Exception as e:
        _logging.getLogger(__name__).warning(
            "综合搜索语义检索失败（降级为空）q=%s: %s", query, str(e)[:120])
        return []
    # 溯源标注：命中片段带页码/行号（老文档无溯源则静默跳过）
    try:
        from . import provenance as _prov
        _prov.annotate_results(results)
    except Exception:
        pass
    out = []
    for r in results:
        if not r.get("doc_id"):
            continue
        text = (r.get("text") or "").strip()
        anchor = re.sub(r"^【[^】]*】\s*", "", text)[:16]
        # chunk_id 只在有溯源（页码存在）时下发——无溯源的命中（照片直传/
        # 老入库文档）渲染 📍 按钮会点了 404，退化为普通链接
        has_prov = bool(r.get("page_label"))
        # 分数：文本块用 rerank 分；图片块无 rerank，按向量距离换算图文相似度。
        # WeMM 图文存在模态鸿沟（余弦距离常在 1.2~1.7），把相似度区间
        # [-1,1] 线性归一到 [0,1]（= 1-d/2）：保序、非零有区分度，跨批可比
        score = r.get("rerank_score")
        if r.get("type") == "image":
            distance = _image_distance(r.get('distance'))
            if distance is None:
                continue
            score = round(max(0.0, min(1.0, 1.0 - distance / 2.0)), 4)
        out.append({
            "doc_id": r["doc_id"],
            "source": r.get("source") or "未知来源",
            "section": r.get("section") or "",
            "text": text,
            "anchor": anchor,
            "via": r.get("via", ""),
            "score": score,
            "is_image": r.get("type") == "image",
            # 整页视觉块：缩略图 = 证据接口按需渲染原 PDF 页；插图块 = 落盘图
            "images": ([f"/kb/evidence/{r['chunk_id']}/page.png"]
                       if r.get("page_block") and r.get("chunk_id")
                       else [f"/kb/doc/{r['doc_id']}/img/{r['image']}"]
                       if r.get("image") else []),
            "page": r.get("page_label") or "",
            "chunk_id": r.get("chunk_id") if has_prov else "",
        })
    return out


@login_required
def search_view(request):
    """综合搜索：结构化跨表关联 + 手册全文搜索 + 语义混合检索（问答同款链路）。

    业务键/手册正文为确定性匹配；语义命中走向量+关键词+rerank（可搜到自然语言
    问题和图片块）。手册与语义均按用户部门过滤（通用 ∪ 本部门）。
    """
    q = (request.GET.get("q") or "").strip()
    from . import access as kb_access
    from .models import StructuredDataset
    from .structured_data import lookup_related

    user_depts = kb_access.user_departments(request.user)
    lookup = lookup_related(q, department=user_depts,user=request.user) if q else None
    # 手册原文命中（行级字面匹配）对齐 chunk 溯源：chip 直接开证据面板定位
    if lookup and lookup.get("manual_matches"):
        try:
            from .provenance import locate_snippets
            locate_snippets(lookup["manual_matches"])
        except Exception:
            import logging as _lg
            _lg.getLogger(__name__).warning(
                "手册原文溯源对齐失败（降级为普通链接）", exc_info=True)
    # 语义命中拆两栏展示：文本块（含 rerank 相关度）与图片块（多模态召回道）
    sem_all = _semantic_matches(request.user, q) if q else []
    semantic_matches = [m for m in sem_all if not m.get("is_image")]
    from .retriever import IMAGE_RESULT_LIMIT
    image_matches = sorted((m for m in sem_all if m.get("is_image")),
                           key=lambda m: m['score'], reverse=True)[:IMAGE_RESULT_LIMIT]
    results = {
        "q": q,
        "lookup": lookup,
        "semantic_matches": semantic_matches,
        "image_matches": image_matches,
    }
    if request.GET.get("_fragment") == "results":
        return render(request, "kb/_search_results.html", results)

    datasets = (
        StructuredDataset.objects.filter(active=True)
        .select_related("imported_by").order_by("kind", "-created_at")
    )
    from django.db.models import Q
    from .models import DEPARTMENT_GENERAL
    datasets = datasets.filter(Q(kb__isnull=True) | kb_access.kb_q(request.user,"kb__"))
    return render(request, "kb/asset_lookup.html", {
        "can_upload": kb_access.uploadable_kbs(request.user).filter(
            parent__isnull=True, pk__in=kb_access.file_upload_libraries()).exists(),
        **results,
        "datasets": datasets,
    })


# ------------------------------------------------------------------
# 图纸号结构化关联（CSV/XLSX；不调用大模型）
# ------------------------------------------------------------------
@login_required
def asset_lookup(request):
    """旧“图纸关联”地址：保留导入兼容，GET 统一跳转到综合搜索。"""
    from .structured_data import (
        FIELD_LABELS, StructuredDataError, import_structured_dataset,
    )

    if request.method == "POST":
        if not request.user.is_staff:
            return HttpResponse("只有管理员可以导入结构化数据。", status=403)
        upload = request.FILES.get("file")
        kind = (request.POST.get("kind") or "").strip()
        if not upload:
            messages.error(request, "请选择 CSV 或 XLSX 文件。")
        else:
            try:
                dataset = import_structured_dataset(upload, kind, request.user)
                mapped = "、".join(
                    label for key, label in FIELD_LABELS.items() if key in dataset.mapping
                ) or "未识别到关联键（仍已保留原始列）"
                messages.success(
                    request,
                    f"已导入 {dataset.source_name}：{dataset.row_count} 行；识别字段：{mapped}。",
                )
            except StructuredDataError as exc:
                messages.error(request, str(exc))
        return redirect("kb:search")

    from urllib.parse import urlencode
    from django.urls import reverse
    q = (request.GET.get("q") or "").strip()
    target = reverse("kb:search")
    if q:
        target += "?" + urlencode({"q": q})
    return redirect(target)


# ------------------------------------------------------------------
# 原骨架 index（保留，重定向到 ask）
# ------------------------------------------------------------------
@login_required
def index(request):
    return redirect("kb:ask")


# ------------------------------------------------------------------
# 站点配置（前端可编辑；仅 staff）
# ------------------------------------------------------------------
# 字段定义：(表单字段名, 模型字段名, 类型, .env 默认占位)
_CONFIG_FIELDS = [
    ("llm_remote_enabled", "llm_remote_enabled", "bool", "LLM_REMOTE_ENABLED"),
    ("llm_base_url", "llm_base_url", "text", "LLM_BASE_URL"),
    ("llm_api_key", "llm_api_key", "password", "LLM_API_KEY"),
    ("llm_model", "llm_model", "text", "LLM_MODEL"),
    ("llm_reasoning_effort", "llm_reasoning_effort", "text", "LLM_REASONING_EFFORT"),
    ("llm_temperature", "llm_temperature", "float", "LLM_TEMPERATURE"),
    ("llm_concurrency", "llm_concurrency", "int", "LLM_MAX_CONCURRENT_ANSWERS"),
    ("llm_vision", "llm_vision", "bool", "LLM_VISION"),
    ("qa_enhance", "qa_enhance", "bool", "QA_ENHANCE"),
    ("embedding_base_url", "embedding_base_url", "text", "EMBEDDING_BASE_URL"),
    ("embedding_api_key", "embedding_api_key", "password", "EMBEDDING_API_KEY"),
    ("embedding_model", "embedding_model", "text", "EMBEDDING_MODEL"),
    ("embedding_dimensions", "embedding_dimensions", "int", "EMBEDDING_DIMENSIONS"),
    ("kb_chunk_size", "kb_chunk_size", "int", "KB_CHUNK_SIZE"),
    ("kb_chunk_overlap", "kb_chunk_overlap", "int", "KB_CHUNK_OVERLAP"),
    ("kb_top_k", "kb_top_k", "int", "KB_TOP_K"),
    ("ocr_api_base", "ocr_api_base", "text", "OVISOCR_API_BASE"),
    ("ocr_api_key", "ocr_api_key", "password", "OVISOCR_API_KEY"),
    ("ocr_model", "ocr_model", "text", "OVISOCR_MODEL"),
    ("ocr_concurrency", "ocr_concurrency", "int", ""),
    ("rerank_enabled", "rerank_enabled", "bool", ""),
    ("rerank_base_url", "rerank_base_url", "text", "RERANK_BASE_URL"),
    ("rerank_api_key", "rerank_api_key", "password", "RERANK_API_KEY"),
    ("rerank_model", "rerank_model", "text", "RERANK_MODEL"),
]


@_is_staff
def eval_panel(request):
    """检索质量评估面板（staff）：维护回归问题集，一键跑混合检索看命中。"""
    from .eval import run_eval
    from .models import EvalQuestion

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "add":
            question = (request.POST.get("question") or "").strip()
            if question:
                EvalQuestion.objects.create(
                    question=question,
                    expected_source=(request.POST.get("expected_source") or "").strip(),
                    expected_keyword=(request.POST.get("expected_keyword") or "").strip(),
                )
                messages.success(request, "评估问题已添加。")
            else:
                messages.error(request, "问题不能为空。")
        elif action == "delete":
            try:
                EvalQuestion.objects.filter(pk=request.POST.get("qid")).delete()
            except Exception:
                messages.error(request, "删除失败：无效的问题 ID。")
        return redirect("kb:eval_panel")

    from . import access as kb_access
    visible_slugs=sorted(KnowledgeBase.objects.filter(kb_access.kb_q(request.user,admin_all=True)).values_list('slug',flat=True))
    report = None
    if request.GET.get("run") == "1":
        report = run_eval(user=request.user)
        # session 瘦身：只存 summary + 每题命中名次 + 前 3 行明细
        # （全量报告 Q×库×top5 行文本可达 MB 级，会把 django_session 撑爆）
        slim = {
            "summary": report["summary"],
            "questions": [
                {"question": q["question"], "expected": q["expected"],
                 "rank_hit": q["rank_hit"], "rows": q["rows"][:3]}
                for q in report["questions"]
            ],
        }
        request.session["eval_report"] = slim
        request.session["eval_report_scope"] = visible_slugs
    else:
        report = request.session.get("eval_report") if request.session.get("eval_report_scope")==visible_slugs else None

    return render(request, "kb/eval.html", {
        "questions": EvalQuestion.objects.all().only(
            "question", "expected_source", "expected_keyword", "created_at"),
        "report": report,
    })


@_is_staff
def site_settings(request):
    """站点配置页：GET 渲染，POST 保存配置 / 保存为预设 / 加载预设 / 删除预设。"""
    from .config import get_config
    from . import ops_connection, wechat_connection
    from .models import ConfigPreset, PRESET_CATEGORIES, REASONING_EFFORTS
    from .ocr_models import is_paddle, provider_name
    from .ocr_parallel import DEFAULT_CONCURRENCY, MAX_CONCURRENCY
    from django.conf import settings as dj_settings

    cfg = get_config()

    # AJAX 判断：fetch 请求带 X-Requested-With 或 Accept: application/json
    is_ajax = (request.headers.get("x-requested-with") == "XMLHttpRequest"
               or "application/json" in (request.META.get("HTTP_ACCEPT") or ""))

    def _json_response(ok, message, eff=None, extra=None):
        body = {"ok": ok, "message": message}
        if eff is not None:
            body["eff"] = eff
        if extra:
            body.update(extra)
        return JsonResponse(body)

    def _current_eff():
        """重新读取当前生效配置（保存/加载后）。"""
        from . import config as cfg_mod
        return {
            "llm": cfg_mod.llm_settings(),
            "embedding": cfg_mod.embedding_settings(),
            "retrieval": cfg_mod.retrieval_settings(),
            "ocr": cfg_mod.ocr_settings(),
            "rerank": cfg_mod.rerank_settings(),
        }

    if request.method == "POST":
        action = request.POST.get("action", "save")

        if request.POST.get("llm_concurrency") and action in {"save", "preset_save"}:
            try:
                if not 1 <= int(request.POST["llm_concurrency"]) <= 2147483647:
                    raise ValueError
            except ValueError:
                message = "同时回答数必须是有效的正整数。"
                if is_ajax:
                    return _json_response(False, message)
                messages.error(request, message)
                return redirect("kb:settings")

        if action == "wechat_toggle":
            value = request.POST.get("enabled")
            if value not in {"0", "1"}:
                return JsonResponse({"ok": False, "message": "请选择开启或关闭。"}, status=400)
            if value == "1" and not wechat_connection.deployment_allows():
                return JsonResponse({"ok": False, "message": "当前部署禁止微信接入。"}, status=403)
            wechat_connection.set_enabled(value == "1")
            msg = "已开启微信接入。" if value == "1" else "已关闭微信接入。"
            if is_ajax:
                return _json_response(True, msg)
            messages.success(request, msg)
            return redirect("kb:settings")

        if action == "all_remote_toggle":
            value = request.POST.get("enabled")
            if value not in {"0", "1"}:
                return JsonResponse({"ok": False, "message": "开关值无效"}, status=400)
            cfg.all_remote_apis_enabled = value == "1"
            cfg.save(update_fields=["all_remote_apis_enabled"])
            get_config()  # Apply the new allowlist immediately in this process.
            msg = "全部远程 API 已开启。" if cfg.all_remote_apis_enabled else "总开关已关闭；LLM 恢复使用独立开关，其他服务恢复本机限制。"
            if is_ajax:
                return _json_response(True, msg)
            messages.success(request, msg)
            return redirect("kb:settings")

        if action == "llm_remote_toggle":
            if cfg.all_remote_apis_enabled:
                return JsonResponse({"ok": False, "message": "请先关闭页面顶部的全部 API 总开关"}, status=400)
            value = request.POST.get("enabled")
            if value not in {"0", "1"}:
                return JsonResponse({"ok": False, "message": "开关值无效"}, status=400)
            cfg.llm_remote_enabled = value == "1"
            # Editing only this switch must not overwrite endpoints or keys,
            # or silently mutate a named reusable preset.
            cfg.active_preset_llm = ""
            cfg.save(update_fields=["llm_remote_enabled", "active_preset_llm"])
            from .config import llm_settings
            llm_settings()  # Refresh the process network boundary immediately.
            msg = "远程／局域网 API 已" + ("开启" if cfg.llm_remote_enabled else "关闭") + "，已保存为当前自定义配置。"
            if is_ajax:
                return _json_response(True, msg)
            messages.success(request, msg)
            return redirect("kb:settings")

        # ---- 运维数据工作台只读凭据：写入运行目录，不进 SiteConfig ----
        if action == "ops_save":
            ok, msg = ops_connection.apply_form(request.POST)
            if is_ajax:
                return _json_response(ok, msg)
            (messages.success if ok else messages.error)(request, msg)
            return redirect("kb:settings")

        if action == "ocr_preset_test":
            from .ocr_client import probe_paddle_draft
            try:
                result = probe_paddle_draft(request.user, cfg, request.POST.get("ocr_api_base", ""),
                                            request.POST.get("ocr_api_key", ""))
            except ValueError as exc:
                return _json_response(False, str(exc))
            return _json_response(result["ok"], result["detail"])

        # ---- 保存为预设（按分类）：只存该分类的字段 ----
        if action in {"preset_save", "ocr_preset_create"}:
            save_only = action == "ocr_preset_create"
            name = (request.POST.get("preset_name") or "").strip()
            category = request.POST.get("category", "")
            if not name:
                msg = "请填写配置名称。"
                if is_ajax: return _json_response(False, msg)
                messages.error(request, msg); return redirect("kb:settings")
            if category not in PRESET_CATEGORIES or (save_only and category != "ocr"):
                msg = "分类无效。"
                if is_ajax: return _json_response(False, msg)
                messages.error(request, msg); return redirect("kb:settings")
            fields = PRESET_CATEGORIES[category]
            try:
                _apply_form_to_cfg(cfg, request.POST, category)
                if category == "ocr":
                    existing = ConfigPreset.objects.filter(category=category, name=name).first()
                    if existing and (save_only or is_paddle(existing.data.get("ocr_model")) != is_paddle(cfg.ocr_model)):
                        raise ValueError("该 OCR 配置名称已存在，请使用新名称。")
                    if save_only:
                        preset = ConfigPreset.objects.create(name=name, category=category, data=cfg.snapshot(fields))
                        msg = "已保存 OCR 配置，当前服务保持不变。"
                        if is_ajax:
                            return _json_response(True, msg, extra={"preset_id": preset.id})
                        messages.success(request, msg)
                        return redirect("kb:settings")
            except (ValueError, TypeError) as exc:
                if is_ajax:
                    return _json_response(False, str(exc))
                messages.error(request, str(exc))
                return redirect("kb:settings")
            cfg.save(update_fields=[*fields, "updated_at"])
            preset, created = ConfigPreset.objects.update_or_create(
                name=name, category=category,
                defaults={"data": cfg.snapshot(fields)},
            )
            # 当前生效配置即该预设 → 标记为激活
            setattr(cfg, f"active_preset_{category}", name)
            cfg.save(update_fields=[f"active_preset_{category}"])
            label = "OCR" if category == "ocr" else dict(ConfigPreset.Category.choices)[category]
            msg = f"{label} 配置「{name}」已{'保存' if created else '更新'}并启用。"
            if is_ajax:
                return _json_response(True, msg, eff=_current_eff(),
                                      extra={"preset_id": preset.id, "preset_name": name,
                                             "category": category, "updated_at": "刚刚"})
            messages.success(request, msg); return redirect("kb:settings")

        # ---- 加载预设：只覆盖该分类字段 ----
        if action == "preset_load":
            pid = request.POST.get("preset_id")
            preset = ConfigPreset.objects.filter(id=pid).first()
            if not preset:
                msg = "配置不存在。"
                if is_ajax: return _json_response(False, msg)
                messages.error(request, msg); return redirect("kb:settings")
            fields = PRESET_CATEGORIES.get(preset.category, [])
            if preset.category == "ocr":
                # A legacy preset may omit the model or key. Never inherit the previous service.
                cfg.ocr_model = cfg.ocr_api_key = cfg.ocr_api_base = ""
            cfg.apply(preset.data, fields)
            if preset.category == "llm" and "llm_concurrency" not in preset.data:
                cfg.llm_concurrency = None  # Older endpoint presets use the deployment default.
            setattr(cfg, f"active_preset_{preset.category}", preset.name)
            cfg.save(update_fields=[*fields, f"active_preset_{preset.category}", "updated_at"])
            msg = f"已切换到配置「{preset.name}」（下一次请求即生效）。"
            if is_ajax: return _json_response(True, msg, eff=_current_eff())
            messages.success(request, msg); return redirect("kb:settings")

        # ---- 删除预设 ----
        if action == "preset_delete":
            pid = request.POST.get("preset_id")
            preset = ConfigPreset.objects.filter(id=pid).first()
            msg = "配置不存在。"
            if preset:
                name = preset.name
                active_field = f"active_preset_{preset.category}"
                preset.delete()
                if getattr(cfg, active_field, "") == name:
                    setattr(cfg, active_field, "")
                    cfg.save(update_fields=[active_field, "updated_at"])
                msg = f"配置「{name}」已删除。"
            if is_ajax: return _json_response(True, msg, extra={"preset_id": pid})
            messages.success(request, msg); return redirect("kb:settings")

        # ---- 默认：保存当前配置（按弹窗提交的分类，只动该分类字段；
        #      未提交的其它分类保持不变——弹窗化后不再整表提交） ----
        try:
            category = request.POST.get("category", "")
            before = {cat: cfg.snapshot(fields) for cat, fields in PRESET_CATEGORIES.items()}
            _apply_form_to_cfg(cfg, request.POST, category)
            changed = ["updated_at"]
            for cat, fields in PRESET_CATEGORIES.items():
                if cfg.snapshot(fields) != before[cat]:
                    setattr(cfg, f"active_preset_{cat}", "")
                    changed.extend([*fields, f"active_preset_{cat}"])
            cfg.save(update_fields=changed)
            msg = "配置已保存（下一次请求即生效）。"
            if is_ajax: return _json_response(True, msg, eff=_current_eff())
            messages.success(request, msg)
        except (ValueError, TypeError) as e:
            msg = f"保存失败：{e}"
            if is_ajax: return _json_response(False, msg)
            messages.error(request, msg)
        return redirect("kb:settings")

    # GET：渲染有效值 + .env 默认占位 + 按分类分组的预设
    import json as _json
    from . import config as cfg_mod
    eff = {
        "llm": cfg_mod.llm_settings(),
        "embedding": cfg_mod.embedding_settings(),
        "retrieval": cfg_mod.retrieval_settings(),
        "ocr": cfg_mod.ocr_settings(),
        "rerank": cfg_mod.rerank_settings(),
    }
    placeholders = {env: getattr(dj_settings, env, "") for _f, _m, _t, env in _CONFIG_FIELDS}
    # 按分类分组预设，传给模板
    from collections import defaultdict
    presets_by_cat = defaultdict(list)
    for p in ConfigPreset.objects.all():
        presets_by_cat[p.category].append(p)
    # 每分类当前激活配置的 id（下拉切换 + 删除当前配置按钮用）
    active_pid = {}
    for _cat in ("llm", "embedding", "retrieval", "ocr", "rerank"):
        _name = getattr(cfg, f"active_preset_{_cat}")
        _p = (ConfigPreset.objects.filter(category=_cat, name=_name)
              .values_list("id", flat=True).first()) if _name else None
        active_pid[_cat] = str(_p) if _p else ""
    return render(request, "kb/settings.html", {
        "wechat_enabled": wechat_connection.deployment_allows() and cfg.wechat_enabled,
        "wechat_allowed": wechat_connection.deployment_allows(),
        "eff": eff,
        # 运维数据工作台连接状态（无密码值，只有「是否已配置」）。
        "ops": ops_connection.status(),
        # 弹窗实时数据：生效值 + 每分类当前激活的配置名（编辑弹窗预填用）。
        # 模板用 |json_script 渲染（XSS 安全，勿改回 |safe + json.dumps）
        "eff_payload": {
            "eff": eff,
            "ocr_provider": provider_name(eff["ocr"]["model"]),
            "ocr_default_concurrency": DEFAULT_CONCURRENCY,
            "ocr_limits": list(range(1, MAX_CONCURRENCY + 1)),
            "reasoning_efforts": REASONING_EFFORTS,
            "configured_effort": cfg.llm_reasoning_effort,
            "active": {
                "llm": cfg.active_preset_llm,
                "embedding": cfg.active_preset_embedding,
                "retrieval": cfg.active_preset_retrieval,
                "ocr": cfg.active_preset_ocr,
                "rerank": cfg.active_preset_rerank,
            },
        },
        "placeholders": placeholders,
        "cfg": cfg,
        "presets_by_cat": dict(presets_by_cat),
        "active": {
            "llm": cfg.active_preset_llm,
            "embedding": cfg.active_preset_embedding,
            "retrieval": cfg.active_preset_retrieval,
            "ocr": cfg.active_preset_ocr,
            "rerank": cfg.active_preset_rerank,
        },
        "active_pid": active_pid,
    })


def _apply_form_to_cfg(cfg, post, category: str = ""):
    """把 POST 表单值写入 SiteConfig（空值清空以回退 .env）。

    指定 category 时只应用该分类的字段（弹窗按分类提交，未提交的其它分类
    保持原值不被清空）；不指定则应用全部字段（整表提交的旧路径）。
    """
    from .config import normalize_openai_base_url, validate_reasoning_effort
    from .models import PRESET_CATEGORIES
    from .ocr_models import is_paddle

    if category == "ocr" and is_paddle(post.get("ocr_model")):
        from .personal_services import normalize_base
        normalize_base(post.get("ocr_api_base", "").strip(), "ocr")

    allowed = set(PRESET_CATEGORIES[category]) if category in PRESET_CATEGORIES else None

    for form_name, model_field, ftype, _env in _CONFIG_FIELDS:
        if allowed is not None and model_field not in allowed:
            continue
        if model_field in ("llm_concurrency", "llm_reasoning_effort", "ocr_concurrency") and form_name not in post:
            continue  # Clients predating the field. An explicit empty value still resets it.
        if ftype == "bool":  # checkbox：勾选=任意真值，未勾选=缺省
            setattr(cfg, model_field, bool((post.get(form_name) or "").strip()))
            continue
        raw = (post.get(form_name) or "").strip()
        if raw == "":
            setattr(cfg, model_field, "" if ftype in ("text", "password") else None)
            continue
        if model_field == "ocr_concurrency":
            from .ocr_parallel import MAX_CONCURRENCY
            if raw not in {str(i) for i in range(1, MAX_CONCURRENCY + 1)}:
                raise ValueError("请选择有效的 OCR 并发请求数。")
            cfg.ocr_concurrency = int(raw)
        elif ftype == "float":
            setattr(cfg, model_field, float(raw))
        elif ftype == "int":
            setattr(cfg, model_field, int(raw))
        else:
            if model_field == "llm_reasoning_effort":
                raw = validate_reasoning_effort(raw)
            elif model_field == "llm_base_url":
                raw = normalize_openai_base_url(raw)
            elif model_field == "embedding_base_url":
                raw = normalize_openai_base_url(raw, ollama=True)
            setattr(cfg, model_field, raw)


@_is_staff
def settings_test(request):
    """使用已保存配置测试；健康探针与模型推理结果分别标明。"""
    import httpx
    from . import config as cfg_mod

    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)

    target = (request.POST.get("target") or "").strip()
    results = {}
    if target not in ("", "all", "llm", "embedding", "ocr", "rerank"):
        return JsonResponse({"error": "未知测试目标"}, status=400)

    def _headers(api_key):
        # Local OpenAI-compatible servers generally ignore this placeholder;
        # supplying it keeps their behaviour aligned with the runtime SDK.
        return {"Authorization": f"Bearer {api_key or 'local-no-key'}"}

    def _ping_llm(base_url, api_key, model):
        """Run a minimal chat completion, not just a shallow /models probe."""
        try:
            if not base_url:
                return {"ok": False, "status": None, "detail": "请填写 LLM Base URL。"}
            if not model:
                return {"ok": False, "status": None, "detail": "请填写 LLM 模型名称。"}
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": "只回复 OK"}],
                "stream": False,
                **cfg_mod.answer_extra_body(llm),
                **cfg_mod.probe_completion_options(llm),
            }
            if not llm.get("reasoning_effort"):
                payload["temperature"] = 0
            cfg_mod.validate_answer_endpoint(llm)
            r = httpx.post(
                base_url.rstrip("/") + "/chat/completions",
                headers=_headers(api_key), json=payload, timeout=60, trust_env=False, follow_redirects=False,
            )
            r.raise_for_status()
            body = r.json()
            choices = body.get("choices") or []
            choice = choices[0] if choices else {}
            content = (choice.get("message") or {}).get("content")
            if choice.get("finish_reason") != "stop" or not isinstance(content, str) or content.strip().upper() != "OK":
                return {"ok": False, "status": r.status_code, "detail": "接口有响应，但未完整返回测试答案 OK（可能为空、截断或仅有思考内容）。"}
            actual = body.get("model") or "未报告"
            matched = actual == model or actual.rstrip("/").split("/")[-1] == model.rstrip("/").split("/")[-1]
            return {"ok": True if matched else None, "status": r.status_code,
                    "detail": f"实际推理通过；请求模型：{model}；服务返回模型：{actual}。" + ("" if matched else "模型名不一致或未报告，不能确认指定模型已启动；请核对代理映射。")}
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            return {"ok": False, "status": status, "detail": "调用失败：" + str(e)[:160]}

    def _ping_embedding(base_url, api_key, model):
        """Create one real embedding so URL/model compatibility is verified."""
        from .pipeline import _native_embedding_class

        try:
            if not base_url:
                return {"ok": False, "status": None, "detail": "请填写向量模型 Base URL。"}
            if not model:
                return {"ok": False, "status": None, "detail": "请填写向量模型名称。"}
            expected = cfg_mod.embedding_settings().get("dimensions")
            native_class = _native_embedding_class(model, base_url)
            if native_class is not None:
                vector = native_class(base_url=base_url, dimensions=expected).embed_query("连接测试")
                status = 200
            else:
                r = httpx.post(
                    base_url.rstrip("/") + "/embeddings",
                    headers=_headers(api_key),
                    json={"model": model, "input": ["连接测试"], **({"dimensions": expected} if expected else {})}, timeout=60,
                )
                r.raise_for_status()
                data = r.json().get("data") or []
                vector = data[0].get("embedding") if data else None
                status = r.status_code
            import math
            if not isinstance(vector, list) or not vector or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector) or not any(vector):
                return {"ok": False, "status": status, "detail": "服务没有返回向量。"}
            if expected and len(vector) != expected:
                return {"ok": True, "warning": True, "status": status, "detail": f"向量服务调用成功；索引兼容性警告：配置 {expected} 维，实际 {len(vector)} 维。当前模型不能直接用于旧索引，须按此模型重建索引或恢复原嵌入模型。"}
            return {"ok": True, "status": status,
                    "detail": f"真实向量生成成功（模型：{model}，维度：{len(vector)}）"}
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            return {"ok": False, "status": status, "detail": "调用失败：" + str(e)[:160]}

    def _ping_ocr(base_url, api_key, model):
        from .ocr_client import probe
        return probe(base_url, api_key, model)

    llm = cfg_mod.llm_settings()
    emb = cfg_mod.embedding_settings()
    ocr = cfg_mod.ocr_settings()

    if target in ("", "all", "llm"):
        results["llm"] = _ping_llm(llm["base_url"], llm["api_key"], llm["model"])
    if target in ("", "all", "embedding"):
        results["embedding"] = _ping_embedding(
            emb["base_url"], emb["api_key"], emb["model"],
        )
    if target in ("", "all", "ocr"):
        results["ocr"] = _ping_ocr(ocr["api_base"], ocr["api_key"], ocr["model"])
    if target in ("", "all", "rerank"):
        # 用已保存配置做「相关 vs 无关」对照测试（sanity_check 只读配置）
        from .rerank import sanity_check
        sc = sanity_check()
        results["rerank"] = {
            "ok": bool(sc.get("ok")),
            "status": None,
            "detail": sc.get("detail", ""),
        }
    from django.utils import timezone
    return JsonResponse({"results": results, "tested_at": timezone.now().isoformat()})


@_is_staff
@require_http_methods(["GET"])
@never_cache
def usage_report(request):
    """每位用户建了多少知识库、提交了多少文档。仅站点管理员可读，只有姓名、账号和数量。"""
    from django.contrib.auth import get_user_model
    from django.db.models import Count
    # 文件夹下面的内部子库不算用户建的知识库。
    libraries = dict(KnowledgeBase.objects.filter(parent=None).values_list("created_by")
                     .annotate(total=Count("id")).values_list("created_by", "total"))
    documents = dict(Document.objects.values_list("uploaded_by").annotate(total=Count("id"))
                     .values_list("uploaded_by", "total"))
    users = [{"name": user.get_full_name() or user.username, "username": user.username,
              "libraries": libraries.get(user.pk, 0), "documents": documents.get(user.pk, 0)}
             for user in get_user_model().objects.order_by("username")]
    return JsonResponse({
        "users": sorted((row for row in users if row["libraries"] or row["documents"]),
                        key=lambda row: (-row["documents"], -row["libraries"], row["username"])),
        "libraries": sum(row["libraries"] for row in users), "documents": sum(row["documents"] for row in users)})


def home(request):
    """工作台首页：问候 + 向 EnGenie 提问 + 模块入口 + 最近对话 / 置顶库 + 真实库数据统计。"""
    from django.db.models import Sum
    from django.utils import timezone

    from .models import Conversation, Document, KnowledgeBase
    from .desktop_releases import available_packages
    from . import access
    visible = KnowledgeBase.objects.filter(access.kb_q(request.user) if request.user.is_authenticated else access.shared_q())
    pinned = visible.none()
    recent = Conversation.objects.none()
    if request.user.is_authenticated:
        pinned = (access.with_auto_update_status(visible.filter(parent=None, user_pins__user=request.user))
                  .only("name", "slug", "description").order_by("-user_pins__created_at", "pk")[:6])
        recent = (Conversation.objects.filter(user=request.user).filter(access.conversation_q(request.user))
                  .select_related("kb").only("thread_id", "title", "updated_at", "kb__name")[:5])
    hour = timezone.localtime().hour
    greeting = "晚上好" if hour < 5 or hour >= 18 else "早上好" if hour < 11 else "中午好" if hour < 13 else "下午好"
    return render(request, "home.html", {
        "desktop_packages": available_packages(),
        "greeting": greeting,
        "recent_conversations": recent,
        "pinned_libraries": pinned,
        "kb_count": visible.filter(is_folder=True).count(),
        "doc_count": Document.objects.filter(kb__in=visible,status=Document.Status.COMPLETED).count(),
        "chunk_count": visible.filter(is_folder=False)
                       .aggregate(n=Sum("chunk_count"))["n"] or 0,
    })


@require_http_methods(["POST"])
async def analysis_report(request):
    """浏览器沙箱执行结果回报（write_analysis → check_analysis 自修复回路）。

    前端在 Pyodide 执行完 agent 生成的代码后回传 {aid, ok, error, stdout}；
    服务端回填注册表，唤醒正在 check_analysis 里等待的 agent。
    未命中（迟到/无效编号）幂等返回 ok=False，不报错。
    """
    import json as _json

    from . import analysis_runs
    try:
        data = _json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError:
        return JsonResponse({"ok": False, "message": "invalid JSON"}, status=400)
    aid = str(data.get("aid") or "").strip()
    if not aid:
        return JsonResponse({"ok": False, "message": "missing aid"}, status=400)
    hit = analysis_runs.report(
        aid, bool(data.get("ok")),
        str(data.get("error") or ""), str(data.get("stdout") or ""))
    return JsonResponse({"ok": bool(hit)})
