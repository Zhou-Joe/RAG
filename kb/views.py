"""kb views: 知识库管理 + RAG 问答 + SSE 流式端点。"""
from __future__ import annotations

import json
import logging
import re
import shutil
import unicodedata
from pathlib import Path

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.shortcuts import get_object_or_404, redirect, render

from .models import Conversation, Document, KnowledgeBase, Message
from .active_fields import field_options, validate_selection, visible_fields
from .db_retry import retry_on_db_lock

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


@require_http_methods(["GET"])
def queue_health(request):
    """入库队列体检（对外由平台网关的 Basic 挡着，应用侧免登录）：各阶段数量 + 现在在处理谁。

    pending 堆积=队列线程没在跑；长期一份 ocr=卡在共享解析服务（它会重启丢任务）；
    parser 段原样带回共享解析服务的 /health。排查「上传了一直排队/解析中」用。
    """
    import os
    from django.utils import timezone
    from .models import Document
    body = {}
    for status in (Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING):
        body[status.value] = Document.objects.filter(status=status).count()
    current = (Document.objects.filter(status__in=[Document.Status.OCR, Document.Status.INDEXING])
               .order_by("updated_at", "created_at").first())
    if current is not None:
        body["current"] = {"name": current.original_name, "status": current.status,
                           "stage": current.stage_detail,
                           "stage_age_s": int((timezone.now() - current.updated_at).total_seconds())}
    if (os.environ.get("MINERU_API_MODE") or "").strip().lower() == "aigame":
        from .pipeline import parser_health
        body["parser"] = parser_health()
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
    used = set(KnowledgeBase.objects.values_list("slug", flat=True))
    slug, n = base, 2
    while slug in used:
        slug = f"{base}-{n}"
        n += 1
    return slug


def _scope_docs(kb: KnowledgeBase,user=None):
    """文件夹 → 其下所有子文档库的文档（扁平）；文档库 → 自身文档。

    过滤用浏览范围（可读 ∪ 可写）：「通用」库对本部门外的账号只读，但文档列表
    照常可见；全局管理员写范围不限部门，也要能看到自己管理的库。写入口
    （重命名/重试/删除等）各自走 can_manage_kb，不依赖这里。
    """
    if kb.is_folder:
        child_ids = list(kb.children.filter(is_folder=False).values_list("id", flat=True))
        docs = Document.objects.filter(kb_id__in=child_ids)
    else:
        docs = kb.documents.all()
    if user is not None:
        from . import access
        docs=docs.filter(access.visible_q(user,'kb__'))
    return docs.exclude(status=Document.Status.SUPERSEDED).exclude(kb__slug__startswith='syncitem-',status__in=['pending','ocr','indexing','failed'])


def _feed_owned_child_ids(kb: KnowledgeBase, user=None) -> set:
    """Child libraries whose documents are controlled by a feed run."""
    from .models import FeedRecord
    ids = _scope_kb_ids(kb, user)
    linked = FeedRecord.objects.filter(kb_id__in=ids).values_list('kb_id', flat=True)
    legacy = KnowledgeBase.objects.filter(pk__in=ids, slug__startswith='syncitem-').values_list('pk', flat=True)
    return set(linked) | set(legacy)


def _feed_owned_document(doc: Document) -> bool:
    from .models import FeedRecord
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
def doc_page_embed(request, slug, doc_id):
    """切换文档的视觉文档模式（图纸/扫描件：整页视觉入库）。

    开启 → 后台线程渲染每页 + 多模态嵌入 + 写溯源；关闭 → 同步删除全部
    整页块（向量 + 溯源行）。权限与 doc_desc_update 一致。
    """
    from . import access as kb_access
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    doc = get_object_or_404(Document, id=doc_id, kb__in=_scope_kb_ids(kb,request.user))
    enable = (request.POST.get("enable") or "").strip() == "1"

    if doc.file_type != "pdf":
        return JsonResponse({"ok": False, "message": "仅 PDF 文档支持视觉模式"})
    if enable == doc.page_embed:
        return JsonResponse({"ok": True, "message": "状态未变化", "chunk_count": doc.chunk_count})

    doc.page_embed = enable
    doc.save(update_fields=["page_embed", "updated_at"])
    if enable:
        from .pipeline import _page_embed_async
        _page_embed_async(str(doc.id))
        return JsonResponse({"ok": True,
                             "message": "已开启视觉模式，页面向量后台生成中"})
    # 关闭：同步移除整页块（向量 + 溯源）
    from .pipeline import _remove_page_chunks
    n = _remove_page_chunks(doc.kb.slug, doc.id)
    if n:
        doc.chunk_count = max(0, doc.chunk_count - n)
        doc.save(update_fields=["chunk_count", "updated_at"])
        _recount(doc.kb)
    return JsonResponse({"ok": True, "message": f"已关闭视觉模式（移除 {n} 个整页块）",
                         "chunk_count": doc.chunk_count})


def _recount(kb: KnowledgeBase) -> None:
    """重算一个（子/顶层）库的 doc_count/chunk_count（仅 completed 文档）。"""
    docs = kb.documents.filter(status=Document.Status.COMPLETED)
    kb.doc_count = docs.count()
    kb.chunk_count = sum(d.chunk_count for d in docs)
    kb.save(update_fields=["doc_count", "chunk_count", "updated_at"])


@retry_on_db_lock()
def _create_manual_document(kb: KnowledgeBase, upload, user,
                            page_embed: bool = False) -> Document:
    """把文件上传到指定知识库；文件夹库自动创建隔离的子文档库。

    page_embed：视觉文档模式（图纸/扫描件）——PDF 每页渲染成图入多模态
    向量库，OCR 文字少的图纸页也能被自然语言搜到。
    """
    from django.db import transaction

    fname = Path(upload.name).name
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    from .spreadsheet_rows import is_table_query_kb
    table_query = is_table_query_kb(kb)
    if table_query and ext not in {"csv", "tsv", "xlsx", "xlsm"}:
        raise ValueError("表格查询库仅支持 Excel（XLSX/XLSM）和 CSV/TSV；其他资料请上传到文档知识库。")
    file_types = {
        "pdf": "pdf", "md": "md", "markdown": "md", "txt": "txt",
        "csv": "csv", "tsv": "tsv", "xlsx": "xlsx", "xlsm": "xlsm",
        "docx": "docx", "eml": "eml", "msg": "msg",
        # 照片直传：JPG/PNG/WebP 走多模态索引
        "jpg": "image", "jpeg": "image", "png": "image", "webp": "image",
    }
    if ext not in file_types:
        if ext == "doc":
            raise ValueError("请将旧版 Word .doc 文件另存为 .docx 后上传。")
        if ext == "xls":
            raise ValueError("请将旧版 Excel .xls 文件另存为 .xlsx 后上传。")
        raise ValueError("支持 PDF、Word（DOCX）、Excel（XLSX/XLSM）、CSV/TSV、邮件（EML/MSG）、Markdown、TXT 和图片（JPG/PNG/WebP）。")

    with transaction.atomic():
        if kb.is_folder:
            target_kb = KnowledgeBase.objects.create(
                name=fname[:80],
                slug=_derive_unique_slug(fname),
                description=f"自动创建：{fname}",
                is_folder=False,
                parent=kb,
                category=kb.category,
                table_query=table_query,
                department=kb.department,  # 子库继承父库部门，保持检索可见性一致
                created_by=user,
            )
        else:
            target_kb = kb
        return Document.objects.create(
            kb=target_kb,
            original_name=fname,
            file=upload,
            file_type=file_types[ext],
            page_embed=bool(page_embed) and file_types[ext] == "pdf",
            status=Document.Status.PENDING,
        )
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


@_is_manager
@login_required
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
            try:scope=kb_access.creation_fields(request.user,request.POST.get('access_level'),department)
            except ValueError as exc:
                if request.headers.get('x-requested-with')=='XMLHttpRequest':return JsonResponse({'ok':False,'message':str(exc)},status=400)
                messages.error(request,str(exc));return redirect('kb:manage_list')
            if name:
                from .models import DEPARTMENT_GENERAL
                slug = _derive_unique_slug(name)
                kb_new = KnowledgeBase.objects.create(
                    name=name, slug=slug,
                    description=(request.POST.get("description") or "").strip()[:200],
                    created_by=request.user,
                    is_folder=True, parent=None,
                    table_query=request.POST.get("table_query") == "on",
                    **scope,
                )
                _apply_shared_departments(request, kb_new)
                ok, msg = True, f"手册库「{name}」已创建，可以上传手册了。"
            else:
                slug = ""
                ok, msg = False, "请填写手册库名称。"
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": ok, "message": msg, "slug": slug})

        elif action == "upload_manual":
            kb = KnowledgeBase.objects.filter(
                slug=(request.POST.get("kb_slug") or "").strip(),
                parent__isnull=True,
            ).first()
            upload = request.FILES.get("file")
            if not kb:
                messages.error(request, "请选择手册要归入的手册库。")
            elif not upload:
                messages.error(request, "请选择要上传的手册文件。")
            elif not kb_access.can_manage_kb(request.user, kb):
                messages.error(request, "没有权限向该知识库上传。")
            else:
                try:
                    doc = _create_manual_document(
                        kb, upload, request.user,
                        page_embed=request.POST.get("page_embed") == "on")
                    from .pipeline import process_document_async
                    process_document_async(doc.id)
                    messages.success(request, f"已上传手册「{doc.original_name}」，正在后台处理。")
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
    _visible_pks = [kb.pk for kb in _visible]
    _writable = {kb.pk for kb in _visible if kb.can_manage}
    from .models import KnowledgeBasePin, KnowledgeFeed
    _pinned_rank = {kb_id: rank for rank, kb_id in enumerate(
        KnowledgeBasePin.objects.filter(user=request.user, kb_id__in=_visible_pks)
        .order_by('-created_at', '-pk').values_list('kb_id', flat=True))}
    from django.db.models import Count, Q
    _business_rows = {kb.pk: kb.business_row_count for kb in
                      KnowledgeBase.objects.filter(pk__in=_visible_pks, category='business')
                      .annotate(business_row_count=Count(
                          'tracker__rows', filter=Q(tracker__rows__status='done')))}
    _auto_kbs = set(KnowledgeFeed.objects.filter(kb_id__in=_visible_pks).values_list('kb_id', flat=True))
    pinned_kbs, kbs, business_kbs, read_kbs = [], [], [], []
    for kb in _visible:
        kb.can_manage = kb.pk in _writable
        kb.business_row_count = _business_rows.get(kb.pk, 0)
        kb.auto_collected = kb.pk in _auto_kbs
        kb.is_pinned = kb.pk in _pinned_rank
        if kb.is_pinned:
            pinned_kbs.append(kb)
        elif not kb.can_manage:
            read_kbs.append(kb)
        elif kb.category == 'business':
            business_kbs.append(kb)
        else:
            kbs.append(kb)
    pinned_kbs.sort(key=lambda kb: _pinned_rank[kb.pk])
    from .models import StructuredDataset
    datasets = StructuredDataset.objects.filter(active=True).order_by("kind", "-created_at")
    datasets = datasets.filter(Q(kb__in=_visible_pks) | (Q(kb__isnull=True) if kb_access.is_manager(request.user) else Q(pk__in=[])))
    # 部门池（用户 ∪ 知识库；新部门唯一入口 = 用户管理页），表单只能从中选
    departments = kb_access.all_departments()
    return render(request, "kb/manage_list.html", {
        "kb_shared": [],
        "pinned_kbs": pinned_kbs,
        "kbs": kbs,
        "business_kbs": business_kbs,
        "read_kbs": read_kbs,
        "datasets": datasets,
        "dataset_kinds": StructuredDataset.Kind.choices,
        "departments": departments,
        "my_departments": kb_access.manageable_departments(request.user),
        "is_global_admin": kb_access.is_global_admin(request.user),
        "my_department": kb_access.user_department(request.user),
        "shared_manager": kb_access.is_manager(request.user),
        "default_access_level": "individual" if not kb_access.is_manager(request.user) else "general" if kb_access.is_global_admin(request.user) or kb_access.user_department(request.user)=="通用" else "department",
    })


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

    # ---------- 上传：所有文件保留在用户选择的知识库 ----------
    # 结构化业务数据导入保留独立入口，不再因文件扩展名自动切换流程。
    if request.method == "POST" and request.FILES.get("file"):
        if not can_manage:
            denied = "该知识库为只读（通用库由全局管理员维护），无法上传。"
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "message": denied}, status=403)
            messages.error(request, denied)
            return redirect("kb:manage_detail", slug=slug)
        upload = request.FILES["file"]
        is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
        try:
            doc = _create_manual_document(
                kb, upload, request.user,
                page_embed=request.POST.get("page_embed") == "on")
            from .pipeline import process_document_async
            process_document_async(doc.id)
            msg = f"已上传「{doc.original_name}」，正在后台处理…"
            if is_ajax:
                return JsonResponse({"ok": True, "doc_id": str(doc.id), "message": msg})
            messages.success(request, msg)
        except ValueError as exc:
            if is_ajax:
                return JsonResponse({"ok": False, "message": str(exc)})
            messages.error(request, str(exc))
        return redirect("kb:manage_detail", slug=slug)

    # ---------- GET：渲染 ----------
    document_feed = (kb.feeds.filter(adapter_spec__ingest_mode='documents').exists()
                     if kb.category == 'business' else False)
    # 自动采集库以结构化采集记录为主页；文档模式保留文件页。
    if (kb.category == "business" and kb.feeds.exists()
            and not document_feed):
        from .models import KbTracker, TrackerRow
        tracker = KbTracker.objects.filter(kb=kb).first()
        return render(request, "kb/manage_feed_detail.html", {
        "kb_shared": kb.shared_department_names,
            "kb": kb,
            "feeds": kb.feeds.order_by("created_at"),
            "total_rows": TrackerRow.objects.filter(feed__kb=kb, status=TrackerRow.Status.DONE).count(),
            "tracker_fields": visible_fields(kb, tracker),
            "active_field_options": field_options(kb, tracker),
            "active_fields_all": kb.active_fields is None,
            "tracker_enabled": bool(tracker and tracker.enabled),
            "can_manage": can_manage,
            "is_global_admin": kb_access.is_global_admin(request.user),
            "shared_manager": kb_access.is_manager(request.user),
            "departments": kb_access.all_departments(),
            "my_departments": kb_access.manageable_departments(request.user),
            "user_department": kb_access.user_department(request.user),
        })
    docs = _scope_docs(kb,request.user)
    feed_owned_child_ids = _feed_owned_child_ids(kb, request.user)
    docs_total, chunks_total = kb.aggregate_counts()
    from .models import KbTracker, TrackerRow
    tracker = KbTracker.objects.filter(kb=kb).first()
    show_tracker_data = bool(tracker and tracker.fields and (tracker.enabled or can_manage))
    tracker_rows_count = (TrackerRow.objects.filter(tracker=tracker, feed__isnull=True,
                          status=TrackerRow.Status.DONE, document__in=docs).count()
                          if show_tracker_data else 0)
    return render(request, "kb/manage_detail.html", {
        "kb_shared": kb.shared_department_names,
        "kb": kb,
        "docs": docs,
        "feed_owned_child_ids": feed_owned_child_ids,
        "docs_total": docs_total,
        "chunks_total": chunks_total,
        "show_tracker_data": show_tracker_data,
        "is_document_feed": document_feed,
        "tracker_fields": visible_fields(kb, tracker) if show_tracker_data else [],
        "active_field_options": field_options(kb, tracker),
        "active_fields_all": kb.active_fields is None,
        "tracker_rows_count": tracker_rows_count,
        "doc_list_count": docs.count() if show_tracker_data else None,
        "is_global_admin": kb_access.is_global_admin(request.user),
        "shared_manager": kb_access.is_manager(request.user),
        "can_manage": can_manage,
        "departments":kb_access.all_departments(),
        "my_departments":kb_access.manageable_departments(request.user),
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
    update_fields = ["name", "updated_at"]
    if active_fields_supplied:
        kb.active_fields = selected_fields
        update_fields.append("active_fields")
    if "description" in request.POST:
        kb.description = (request.POST.get("description") or "").strip()
        update_fields.append("description")
    kb.save(update_fields=update_fields)
    # 可选：一并开关追踪表。取消勾选的 checkbox 不会发包，所以用隐藏的
    # tracker_present 标记识别"表单带了开关"（列表页改名弹窗不带，不动追踪表）。
    if request.POST.get("tracker_present") == "1" and not kb.table_query:
        from .models import KbTracker
        tr, _ = KbTracker.objects.get_or_create(kb=kb, defaults={"fields": []})
        tr.enabled = request.POST.get("tracker_enabled") == "on"
        tr.save(update_fields=["enabled", "updated_at"])
    # 可选：一并改部门（文件夹级联更新所有子库）；仅全局管理员可改归属，
    # 且只接受部门池内的值。
    if department and "access_level" not in request.POST and kb.visibility=="shared" and kb_access.is_global_admin(request.user):
        if department in kb_access.all_departments():
            from .access import set_kb_department
            set_kb_department(kb, department)
    shared_err = _apply_shared_departments(request, kb)
    if shared_err:
        return JsonResponse({"ok": False, "message": shared_err}, status=400)

    is_ajax = (request.headers.get("x-requested-with") == "XMLHttpRequest"
               or "application/json" in (request.META.get("HTTP_ACCEPT") or ""))
    if is_ajax:
        kb.refresh_from_db()
        return JsonResponse({"ok": True, "name": kb.name, "department": kb.department,
                             "description": kb.description,"access_level":kb.access_level,"access_label":kb.access_label,
                             "shared_departments": kb.shared_department_names,
                             "active_fields": kb.active_fields})
    messages.success(request, f"已更新「{kb.name}」。")
    return redirect("kb:manage_list")


@login_required
@require_http_methods(["POST"])
def doc_desc_update(request, slug, doc_id):
    """更新文档描述（AJAX；描述会展示给 AI 帮其判断文档相关性）。

    与 doc_delete 同款权限模式：非管理者 404（不泄露存在性）。
    """
    from . import access as kb_access
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    doc = get_object_or_404(Document, id=doc_id, kb__in=_scope_kb_ids(kb,request.user))
    if _feed_owned_document(doc):
        return JsonResponse({'ok':False,'message':'自动更新文档由数据源管理，不能在此修改。'},status=409)
    doc.description = (request.POST.get("description") or "").strip()[:200]
    doc.save(update_fields=["description", "updated_at"])
    return JsonResponse({"ok": True, "description": doc.description})


@_is_manager
@login_required
@require_http_methods(["POST"])
def doc_retry(request, slug, doc_id):
    from . import access as kb_access
    from django.utils import timezone
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.can_manage_kb(request.user, kb):
        raise Http404("知识库不存在")
    doc = get_object_or_404(Document, id=doc_id, kb__in=_scope_kb_ids(kb,request.user))
    if _feed_owned_document(doc):
        return JsonResponse({'ok':False,'message':'自动更新文档请从数据源重试，避免绕过批次发布。'},status=409)
    changed = Document.objects.filter(id=doc.id, status=Document.Status.FAILED).update(
        status=Document.Status.PENDING, error_msg="", stage_detail="排队中，等待从保存进度继续", updated_at=timezone.now())
    if not changed:
        return JsonResponse({"ok": False, "message": "文档已在处理或已完成，请勿重复重试"}, status=409)
    from .pipeline import process_document_async
    process_document_async(doc.id)
    messages.success(request, "已加入队列，将从保存进度继续处理。")
    return redirect("kb:manage_detail", slug=slug)


@login_required
@require_POST
def doc_delete(request, slug, doc_id):
    """删除某知识库下的一份文档（文件夹则跨其所有子库查找）。

    清理：① Chroma 中该文档的向量（按 source=original_name 过滤，原生客户端，
          embedding 配置缺失也能删）；② 上传的原始文件；③ DB 记录；
         ④ 文件夹下自动建的空子库一并清理。
    幂等：知识库/文档已不存在时返回 JSON 成功（前端无需报错），避免
         双击删除 / 轮询重建行后再次点击触发 404。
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

    doc = Document.objects.filter(id=doc_id, kb__in=_scope_kb_ids(kb,request.user)).first()
    if doc is None:
        # 已不存在 → 幂等：AJAX 返回成功（附带提示），表单则重定向回详情
        if is_ajax:
            return JsonResponse({"ok": True, "already_deleted": True,
                                 "message": "文档不存在或已被删除。"})
        messages.info(request, "该文档不存在或已被删除。")
        return redirect("kb:manage_detail", slug=slug)

    if _feed_owned_document(doc):
        message = '自动更新文档由数据源管理，不能在此删除。'
        if is_ajax:
            return JsonResponse({'ok': False, 'message': message}, status=409)
        messages.error(request, message)
        return redirect('kb:manage_detail', slug=slug)

    name = doc.original_name
    doc_kb = doc.kb  # 文档实际所在的（子）库

    # ① 删 Chroma 向量（按 source 过滤；原生客户端，不依赖 embedding 配置）
    try:
        from .retriever import delete_doc_vectors
        delete_doc_vectors(doc_kb.slug, name)
    except Exception as e:  # 向量库可能还没建/为空，忽略但记录日志
        import logging
        logging.getLogger(__name__).warning("删除文档「%s」向量失败: %s", name, e)

    # ② 删上传的原始文件
    try:
        if doc.file and doc.file.name:
            doc.file.delete(save=False)
    except Exception:
        pass

    # ③ 删 DB 记录
    doc.delete()

    # ④ 文件夹下自动建的子库：文档删空了就把空壳子库也删掉（连同向量目录），
    #    否则重算该子库的缓存。
    child_purged = False
    if kb.is_folder and doc_kb.parent_id == kb.id and not doc_kb.documents.exists():
        from .retriever import reset_kb_collection
        reset_kb_collection(doc_kb.slug)
        doc_kb.delete()
        child_purged = True

    # ⑤ 重算缓存：文件夹 → 只重算顶层（子库已被删或独立统计）；文档库 → 重算自身
    if kb.is_folder:
        _recount(kb)
    elif not child_purged:
        _recount(doc_kb)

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
    source = (Q(feed__kb=kb)
              | Q(feed__isnull=True, document__kb_id__in=document_ids)
              | Q(feed__isnull=True, document__isnull=True))
    return tracker.rows.filter(source)


@_is_manager
@login_required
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
    if kb.table_query and request.method == "GET" and request.GET.get("xlsx") != "1":
        return redirect("kb:manage_detail", slug=slug)
    if can_manage:
        tr, _ = KbTracker.objects.get_or_create(kb=kb, defaults={"fields": []})
    else:
        # 只读账号（如看到「通用」库的其它部门）：只展示已启用的追踪表，
        # 不替他们建空配置，也不为未启用的表开入口。
        tr = KbTracker.objects.filter(kb=kb, enabled=True).first()
        if tr is None:
            raise Http404("追踪表不存在")
    docs_qs = Document.objects.filter(kb_id__in=_scope_kb_ids(kb,request.user))
    displayed_fields = visible_fields(kb, tr)
    _json_dumps = lambda obj: json.dumps(obj, ensure_ascii=False)  # noqa: E731

    # 回收卡死的行：daemon 线程随进程退出被杀，行会永久停在 running。
    # LLM 超时 600s，给 20 分钟余量；updated_at 在每次状态写入时都会刷新。
    if request.method == "GET" and can_manage:
        from datetime import timedelta
        from django.utils import timezone as _tz
        from .models import TrackerRow as _TR
        _TR.objects.filter(
            tracker=tr,  # 只回收本表（GET 不对其它库/部门的数据做写操作）
            status=_TR.Status.RUNNING,
            updated_at__lt=_tz.now() - timedelta(minutes=20),
        ).update(status=_TR.Status.FAILED, error="进程重启导致抽取中断，请重试",
                 updated_at=_tz.now())

    if request.method == "POST":
        if not can_manage:
            denied = "该知识库为只读，无法修改追踪表（可正常查看与导出）。"
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "message": denied}, status=403)
            messages.error(request, denied)
            return redirect("kb:tracker", slug=slug)
        action = request.POST.get("action", "")
        if kb.table_query and action in {"enable", "disable", "config_save", "backfill", "row_retry", "row_confirm"}:
            message = "表格查询库的字段来自上传表头，记录按原始行导入，无需 AI 抽取。"
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "message": message}, status=409)
            messages.error(request, message)
            return redirect("kb:manage_detail", slug=slug)
        error_status = 200
        response_data = {}
        if action == "enable":
            tr.enabled = True
            tr.save(update_fields=["enabled", "updated_at"])
            ok, msg = True, "追踪表已启用：先在下方配置字段，之后新文档入库即自动登记。"
        elif action == "disable":
            tr.enabled = False
            tr.save(update_fields=["enabled", "updated_at"])
            ok, msg = True, "追踪表已停用（已登记的记录保留，可随时重新启用）。"
        elif action == "config_save":
            labels = []
            for line in (request.POST.get("fields_text") or "").splitlines():
                # 标签名会进确认弹窗的 innerHTML 与 LLM 提示词：剥掉尖括号防注入
                s = line.strip().strip("：:").strip().replace("<", "").replace(">", "")
                if s and s not in labels:
                    labels.append(s[:40])
            labels = labels[:12]
            old_labels = [f["label"] for f in tr.fields]
            tr.fields = [{"label": x} for x in labels]
            tr.instruction = (request.POST.get("instruction") or "").strip()[:500]
            if labels != old_labels:
                tr.schema_version += 1  # 老行落版本 → 页面打「字段已变更」标
            tr.save()
            ok, msg = True, "追踪表配置已保存。"
        elif action == "row_confirm":
            """人工确认：按弹窗勾选把新值逐字段合并进旧值（choices: {"字段": "new"|"old"}）。"""
            import json as _json
            from django.utils import timezone as _tz
            row = tr.rows.filter(id=request.POST.get("row_id"),
                                 status=TrackerRow.Status.PROPOSED).first()
            if row is None:
                ok, msg = False, "记录不存在或已不在待确认状态。"
            else:
                try:
                    choices = _json.loads(request.POST.get("choices") or "{}")
                except ValueError:
                    choices = {}
                if not isinstance(choices, dict):
                    choices = {}
                merged = dict(row.values)
                for f in tr.fields:
                    key = f["label"]
                    if choices.get(key) == "new":
                        merged[key] = row.proposed_values.get(key, "")
                # compare-and-set：期间被重试/他人确认则放弃，不覆盖新结果
                n = TrackerRow.objects.filter(
                    id=row.id, status=TrackerRow.Status.PROPOSED).update(
                    values=merged, proposed_values={},
                    status=TrackerRow.Status.DONE,
                    schema_version=tr.schema_version, error="",
                    updated_at=_tz.now())
                if not n:
                    ok, msg = False, "记录状态已变化（可能已被重新抽取），请刷新页面。"
                else:
                    n_new = sum(1 for k in choices.values() if k == "new")
                    ok, msg = True, f"已确认：采纳 {n_new} 个新值。"
        elif action == "backfill":
            if not tr.enabled or not tr.fields:
                ok, msg = False, "请先启用追踪表并配置字段，再补录。"
            else:
                n = tracker_svc.backfill_async(tr)
                ok, msg = True, (f"已排队补录 {n} 份文档，抽取完成后自动刷新。"
                                 if n else "没有需要补录的文档（无已完成文档或均已登记）。")
        elif action == "row_retry":
            # 条件重置：抽取中（running）不允许重试——否则两个线程同时抽
            # 同一文档，终态写入互相覆盖
            from django.utils import timezone as _tz
            row_id = request.POST.get("row_id")
            n = tr.rows.filter(
                id=row_id,
                document__isnull=False,
                status__in=[TrackerRow.Status.FAILED, TrackerRow.Status.DONE,
                            TrackerRow.Status.PROPOSED],
            ).update(status=TrackerRow.Status.PENDING, error="",
                     updated_at=_tz.now())
            if not n:
                ok, msg = False, "该记录不存在或正在抽取中，请稍候。"
            else:
                row = tr.rows.filter(id=row_id).first()
                if row is None:
                    ok, msg = False, "记录已被删除。"
                else:
                    tracker_svc.run_extraction_async(row.document_id, tr.id)
                    ok, msg = True, "已重新排队抽取。"
        elif action == "cell_edit":
            from .tracker_query import cell as tracker_cell

            field = request.POST.get("field", "")
            value = request.POST.get("value")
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
            elif len(value) > 2000:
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
                        n = TrackerRow.objects.filter(
                            pk=row.pk, tracker=tr, status=TrackerRow.Status.DONE,
                            updated_at=row.updated_at, values=row.values,
                        ).update(values=values)
                        if n:
                            ok, msg = True, "单元格已更新。"
                            response_data = {"row_id": row.pk, "field": field,
                                             "value": value, "updated_at": row.updated_at.isoformat()}
                        else:
                            ok, msg, error_status = False, "记录已被其他操作更新，请刷新后重试。", 409
        elif action == "rows_delete":
            try:
                raw_ids = json.loads(request.POST.get("row_ids", ""))
                if (not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 500
                        or any(type(item) is not int or item <= 0 for item in raw_ids)
                        or len(set(raw_ids)) != len(raw_ids)):
                    raise ValueError
            except (TypeError, ValueError):
                ok, msg, error_status = False, "请选择 1 至 500 条有效记录。", 400
            else:
                with transaction.atomic():
                    rows = (_editable_tracker_rows(tr, kb, request.user)
                            .select_for_update().filter(pk__in=raw_ids))
                    if rows.count() != len(raw_ids):
                        ok, msg, error_status = False, "部分记录不存在或无权删除，请刷新后重试。", 404
                    elif rows.filter(status__in=[TrackerRow.Status.PENDING,
                                                 TrackerRow.Status.RUNNING]).exists():
                        ok, msg, error_status = False, "部分记录仍在抽取中，请处理完成后再删除。", 409
                    else:
                        _, details = rows.filter(status__in=[
                            TrackerRow.Status.DONE, TrackerRow.Status.PROPOSED,
                            TrackerRow.Status.FAILED]).delete()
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
                    elif row.status in (TrackerRow.Status.PENDING, TrackerRow.Status.RUNNING):
                        ok, msg, error_status = False, "记录仍在抽取中，请处理完成后再删除。", 409
                    else:
                        deleted, _ = _editable_tracker_rows(tr, kb, request.user).filter(
                            pk=row_id, status__in=[TrackerRow.Status.DONE,
                                                  TrackerRow.Status.PROPOSED,
                                                  TrackerRow.Status.FAILED]).delete()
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
        # 真 .xlsx（openpyxl）：中文无编码坑，双击即开；带表头样式与自适应列宽
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        def _safe_cell(v):
            # 公式注入防护：以 = + - @ 开头的字符串强制为文本（openpyxl 默认
            # 会把 = 开头当公式写入，=WEBSERVICE/HYPERLINK/DDE 可外泄数据）
            if kb.table_query and isinstance(v, (int, float, bool)):
                return v
            s2 = "" if v is None else str(v)
            return "'" + s2 if s2[:1] in ("=", "+", "-", "@") else s2

        wb = Workbook()
        ws = wb.active
        ws.title = "追踪表"
        # 表头同样过 _safe_cell：字段名可以以 = + - @ 开头（sanitize 只剥尖括号）
        headers = (["文档名"] + (["工作表", "原始行号"] if kb.table_query else []) + [_safe_cell(label) for label in displayed_fields]
                   + ["状态", "字段已变更", "记录时间", "错误"])
        ws.append(headers)
        head_fill = PatternFill("solid", fgColor="1F2937")
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=c)
            cell.font = Font(bold=True, color="FFFFFF", size=11)
            cell.fill = head_fill
            cell.alignment = Alignment(vertical="center")
        ws.row_dimensions[1].height = 22

        smap = dict(TrackerRow.Status.choices)

        for r in tr.rows.select_related("document").order_by("-created_at","-pk"):
            if kb.table_query and any(isinstance(r.values.get(label), str) and len(r.values[label]) > 32767
                                      for label in displayed_fields):
                return JsonResponse({"ok": False, "message": "单元格超过 Excel 的 32767 字符上限，无法完整导出为 XLSX；完整原值已保留，请下载原始文件。"}, status=400)
            ws.append([_safe_cell(r.record_name)]
                      + ([_safe_cell(r.source_sheet), r.source_row] if kb.table_query else [])
                      + [_safe_cell(r.values.get(label, "")) for label in displayed_fields]
                      + [smap.get(r.status, r.status),
                         "是" if r.schema_version < tr.schema_version else "",
                         r.updated_at.strftime("%Y-%m-%d %H:%M"),
                         _safe_cell(r.error)])
        widths = {}
        for row in ws.iter_rows(values_only=True):
            for i, v in enumerate(row):
                w = min(max(len(str(v or "")) * 1.9, 10), 46)
                widths[i] = max(widths.get(i, 0), w)
        for i, w in widths.items():
            ws.column_dimensions[get_column_letter(i + 1)].width = w
        ws.freeze_panes = "A2"

        import io as _io
        buf = _io.BytesIO()
        wb.save(buf)
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument"
                         ".spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = f'attachment; filename="tracker-{slug}.xlsx"'
        return resp

    done_doc_ids = list(tr.rows.filter(status=TrackerRow.Status.DONE)
                        .values_list("document_id", flat=True))
    field_labels = displayed_fields
    # 追跟表可能上千行（每行还要渲染字段 chip、明细行与确认弹窗 JSON），
    # 整表输出是几 MB 的 HTML，浏览器解析/展开/轮询刷新都卡 → 服务端分页。
    # Excel 导出不受影响（上面那个分支本来就是全量）。
    from django.core.paginator import Paginator
    try:
        per_page = int(request.GET.get("per") or _TRACKER_PER_PAGE)
    except (TypeError, ValueError):
        per_page = _TRACKER_PER_PAGE
    if per_page not in _TRACKER_PER_PAGE_CHOICES:
        per_page = _TRACKER_PER_PAGE
    paginator = Paginator(tr.rows.select_related("document")
                          .order_by("-created_at", "-pk"), per_page)
    page_obj = paginator.get_page(request.GET.get("page"))
    rows = []
    for r in page_obj.object_list:
        cells = [r.values.get(k, "") for k in field_labels]
        proposed = [r.proposed_values.get(k, "") for k in field_labels]
        # 卡片式字段 chip：标签+值成对，跳过空值；待确认行里与登记值不同的
        # 新值高亮（与确认弹窗的 diff 语义一致）
        pairs = []
        for k, v, pv in zip(field_labels, cells, proposed):
            changed = (r.status == TrackerRow.Status.PROPOSED
                       and pv and pv != v)
            pairs.append({"label": k, "value": v or pv, "changed": changed})
        rows.append({
            "id": r.id,
            "doc_name": r.record_name,
            "is_feed": bool(r.feed_id),
            "status": r.status,
            "error": r.error,
            "updated_at": r.updated_at,
            "pairs": pairs,
            "stale": not kb.table_query and r.schema_version < tr.schema_version,
            # 确认弹窗数据（HTML 属性内联 JSON，autoescape 处理引号）
            "payload": _json_dumps({"row": r.id, "doc": r.record_name,
                                    "fields": field_labels,
                                    "old": cells, "new": proposed}),
        })
    return render(request, "kb/tracker.html", {
        "kb": kb,
        "tracker": tr,
        "displayed_fields": displayed_fields,
        "rows": rows,
        "can_manage": can_manage,
        # 趋势分析不跑模型（只是表内已完成采集行的 DB 聚合），能看追跟表就能用；
        # 判定不能采样 rows（分页后那只是当页），要直接问库。
        "show_analysis": not kb.feeds.exists() and (kb.category == "business" or tr.rows.filter(feed__isnull=False).exists()),
        "fields_text": "\n".join(f["label"] for f in tr.fields),
        "total_rows": paginator.count,
        "page_obj": page_obj,
        "paginator": paginator,
        "page_numbers": _page_numbers(page_obj),
        "per_page": per_page,
        "per_page_choices": _TRACKER_PER_PAGE_CHOICES,
        # 其余额外参数（如 ?xlsx）在页码间原样保留；per 与 page 各自重建。
        "page_query": _qs_without(request, "page"),
        "per_query": _qs_without(request, "page", "per"),
        "completed_n": docs_qs.filter(status=Document.Status.COMPLETED).count(),
        "missing_n": docs_qs.filter(status=Document.Status.COMPLETED)
                            .exclude(id__in=done_doc_ids).count(),
    })


@_is_manager
@login_required
def doc_status_api(request, slug):
    """AJAX：返回该 KB 下所有文档的最新状态（供前端轮询）+ 进度百分比。

    文件夹则跨其所有子库扁平返回（用户只看到文档，不感知子库）。
    """
    from . import access as kb_access
    # status → progress 百分比映射
    PROGRESS_MAP = {
        "pending": 0, "ocr": 25, "indexing": 75,
        "completed": 100, "failed": 100,
    }
    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not kb_access.kb_accessible(request.user, kb):
        raise Http404("知识库不存在")
    def document_progress(doc):
        if doc.status == "indexing":
            match = re.search(r"正在向量化 (\d+)/(\d+)", doc.stage_detail or "")
            if match and int(match[2]):
                return min(95, 30 + int(65 * int(match[1]) / int(match[2])))
        return PROGRESS_MAP.get(doc.status, 0)
    feed_owned_child_ids = _feed_owned_child_ids(kb, request.user)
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
        }
        for d in _scope_docs(kb,request.user)
    ]
    kb.refresh_from_db()
    docs_total, chunks_total = kb.aggregate_counts()
    return JsonResponse({
        "docs": docs_data,
        "doc_count": docs_total,
        "chunk_count": chunks_total,
    })


@login_required
def doc_image(request, doc_id, name):
    """文档图片（MinerU 提取的插图）。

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
    doc = get_object_or_404(Document, id=doc_id)
    if not kb_access.kb_accessible(request.user, doc.kb):
        raise Http404("文档不存在")
    if not doc.html_content and doc.md_content:
        from .pipeline import build_doc_html
        build_doc_html(doc)
    doc.refresh_from_db()
    # 支持多个 ?h= 参数：每个是待高亮的文本片段（来源出处点击后携带）。
    # 限量防滥用（≤12 个 × ≤160 字符，与前端 slice(0,12) 对齐）；
    # 模板用 |json_script 渲染（XSS 安全，勿改回 |safe + json.dumps）。
    highlights = [h.strip()[:160] for h in request.GET.getlist("h") if h.strip()][:12]
    from .pipeline import mount_doc_images, rewrite_img_srcs
    html_body = mount_doc_images(rewrite_img_srcs(doc.html_content or "", doc.id))
    # 原文对照（只有 PDF 有）：右侧渲染原页，正文里插页码锚点，点正文跳到所在页
    page_count = _pdf_page_count(doc)
    if page_count:
        from .doc_pages import annotate_document
        html_body = annotate_document(doc, html_body)
    feed_record=None
    if doc.kb.slug.startswith('syncitem-'):
        from .models import FeedRecord
        feed_record=FeedRecord.objects.filter(document=doc).select_related('feed').first()
    return render(request, "kb/document_html.html", {
        'feed_record':feed_record,
        "doc": doc,
        "html_body": html_body,
        "highlights": highlights,
        "page_count": page_count,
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
    from .provenance import get_chunk_text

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
        "location_precision": "region",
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

    chunks = keyword_index.get_chunks(doc.kb.slug, doc.original_name)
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

    选库由 agent 自主完成（list_knowledge_bases + kb_search），无需前端手动选择。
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
    embedded=request.GET.get('embed')=='1'
    response=render(request, "kb/ask.html" if embedded else "kb/assistant.html", {
        "pyodide_index_url": settings.PYODIDE_INDEX_URL,
        "conversations": conversations,
        "active_thread": active,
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
    for kb in KnowledgeBase.objects.filter(kb_access.kb_q(user)).prefetch_related("documents"):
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

    message = (request.POST.get("message") or "").strip()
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

        user_depts = kb_access.user_departments(request.user)
        # A general chat has no assigned KB. Only an explicit manual overview
        # may preload that named document; it never becomes a conversation default.
        from .manual_overview import is_manual_overview
        overview_kb=_route_kb_by_question(message,request.user) if is_manual_overview(message) else None
        # 首条消息 → 创建会话；标题取消息前 30 字
        conv, created = Conversation.objects.get_or_create(
            thread_id=thread_id,
            defaults={
                "user": request.user,
                "kb": None,
                "title": message[:30],
            },
        )
        # 安全：会话必须属于当前用户
        if conv.user_id != request.user.id:
            return None, None, False, "forbidden"
        # Existing chats keep their old access guard, without using that KB
        # as a search target or exposing it as a default in the model prompt.
        if not kb_access.conversation_accessible(request.user,conv):
            return None, None, False, "forbidden"
        from .answer_tasks import ACTIVE, reconcile
        reconcile(list(conv.messages.filter(completion_status__in=ACTIVE)))
        if conv.messages.filter(completion_status__in=ACTIVE).exists():
            return conv, None, False, "answer active"
        from .publication import visible_citations
        current_llm = llm_settings()
        from .chat_attachments import prepare_uploads, save_attachments, attachment_info, validate_conversation_context
        prepared_uploads = prepare_uploads(uploads, vision=bool(current_llm.get("vision"))) if uploads else []
        validate_conversation_context(conv, prepared_uploads, vision=bool(current_llm.get("vision")))
        from .history import conversation_history
        conversation_context, published_history = conversation_history(
            conv, request.user, enhanced=current_llm.get("qa_enhance", False))
        # 记录用户消息
        user_message = Message.objects.create(conversation=conv, role=Message.Role.USER, content=message)
        if prepared_uploads:
            saved_uploads.extend(save_attachments(user_message, prepared_uploads))
        conv.save(update_fields=["updated_at"])  # 刷新排序
        answer = Message.objects.create(conversation=conv, role=Message.Role.AI, content="", completion_status="queued")
        # All tools enforce the same current-user allowlist; no KB is preselected.
        allowed_slugs = sorted(kb_access.accessible_doc_slugs(request.user))
        cfg = {
            "conversation_id": str(conv.pk),
            "allowed_kb_slugs": allowed_slugs,
            "answer_id": answer.pk,
            "llm": current_llm,
            "published_history": published_history,
            "conversation_context": conversation_context,
            "user_id": request.user.id,
            "top_k": retrieval_settings()["top_k"],
            "department": user_depts,
            "overview_kb_slug":overview_kb.slug if overview_kb else "",
            "attachment_ids": [str(attachment.pk) for attachment in saved_uploads],
            "attachment_info": [attachment_info(attachment) for attachment in saved_uploads],
            "user_message_id": user_message.pk,
        }
        return conv, cfg, created, None

    try:
        prepared = await sync_to_async(_prepare)()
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
    if prep_err == "answer active":
        return JsonResponse({"message": "该会话已有回答任务，请等待或停止后再提问。"}, status=409)
    if conv is None:
        return HttpResponse("forbidden", status=403)

    full_thread = conv.thread_id  # 会话的稳定 thread_id（直接用作 checkpointer key）

    async def event_stream():
        from .streaming import bounded_events
        ai_chunks = []
        turn_citations = []
        turn_verify = None
        failed = False
        complete = False
        import asyncio
        import time
        last_save = 0
        failure_reason = ""
        finalized = False
        async def save_snapshot():
            text = "".join(ai_chunks).strip()
            @transaction.atomic
            def persist():
                Message.objects.filter(pk=agent_config["answer_id"]).update(
                    content=text, citations=turn_citations,
                    failure_reason="" if complete else failure_reason[:500],
                    completion_status=("complete" if complete else "incomplete") if finalized else "running",
                    verified=bool(complete and agent_config["llm"].get("qa_enhance") and turn_verify and turn_verify.get("ok")),
                )
                if complete and agent_config.get("next_context"):
                    Conversation.objects.filter(pk=conv.pk, user_id=request.user.pk).update(
                        agent_context=agent_config["next_context"])
            await sync_to_async(persist)()
        try:
            yield "event: attachments\ndata: " + json.dumps({
                "message_id": agent_config["user_message_id"],
                "attachments": agent_config["attachment_info"],
            }, ensure_ascii=False) + "\n\n"
            from contextlib import aclosing
            async with aclosing(bounded_events(run_agent_stream(
                message, full_thread, "", agent_config,
            ), timeout=settings.QA_TURN_TIMEOUT)) as events:
                async for event_type, payload in events:
                    if event_type == "error":
                        failed = True
                        failure_reason = payload.get("message") or "问答服务返回错误。"
                    elif event_type == "token":
                        ai_chunks.append(payload.get("text", ""))
                    elif event_type == "citations":
                        from .publication import citation_key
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
            complete = not failed and bool("".join(ai_chunks).strip())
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
        yield "event: done\ndata: {}\n\n"

    from .answer_tasks import start
    run = start(agent_config["answer_id"], event_stream)
    resp = StreamingHttpResponse(run.subscribe(), content_type="text/event-stream")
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
    records = conv.messages.prefetch_related("attachments").order_by("created_at", "pk")
    msgs = [{"role": item.role, "content": item.content, "citations": item.citations,
             "completion_status": item.completion_status, "failure_reason": item.failure_reason,
             "attachments": [attachment_info(attachment) for attachment in item.attachments.all()]}
            for item in records]
    from .publication import visible_citations
    for msg in msgs:
        if msg["role"] == Message.Role.AI and msg["citations"] and not visible_citations(msg["citations"], request.user):
            msg["content"] = "此回答的来源已不可访问或已变化，请重新检索。"
            msg["citations"] = []
    from .citation_numbers import annotate_citations, visible_kb_names
    citation_names = visible_kb_names([citation for msg in msgs for citation in msg['citations']], request.user)
    for msg in msgs:
        if msg['role'] == Message.Role.AI and msg['citations']:
            annotate_citations(msg['citations'], kb_names=citation_names, display_only=True)
    return JsonResponse({"thread_id": conv.thread_id, "title": conv.title,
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
    reconcile(list(Message.objects.filter(conversation__in=conversations, completion_status__in=ACTIVE)))
    rows = conversations.annotate(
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
    datasets = (
        StructuredDataset.objects.filter(active=True)
        .select_related("imported_by").order_by("kind", "-created_at")
    )
    from django.db.models import Q
    from .models import DEPARTMENT_GENERAL
    datasets = datasets.filter(Q(kb__isnull=True) | kb_access.kb_q(request.user,"kb__"))
    return render(request, "kb/asset_lookup.html", {
        "q": q,
        "lookup": lookup,
        "semantic_matches": semantic_matches,
        "image_matches": image_matches,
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
# 检查项提取（自动筛选文档中的检查内容）
# ------------------------------------------------------------------
@login_required
def inspection_list(request):
    """检查项总览页：列出所有已完成文档，可选择文档查看提取的检查项。

    GET → 渲染文档列表（按用户部门过滤：通用 ∪ 本部门）。
    GET ?doc=<uuid> → AJAX 返回该文档提取的检查项 JSON（同受部门过滤）。
    """
    from . import access as kb_access
    from .models import Document

    doc_id = request.GET.get("doc", "").strip()
    is_ajax = (request.headers.get("x-requested-with") == "XMLHttpRequest"
               or "application/json" in (request.META.get("HTTP_ACCEPT") or ""))
    docs_qs = kb_access.accessible_docs(request.user)

    # 指定文档 → 提取检查项并返回
    if doc_id:
        doc = get_object_or_404(docs_qs, id=doc_id)
        from .inspection import extract_inspection_items
        items = extract_inspection_items(doc.md_content or "", doc.original_name)
        if is_ajax:
            return JsonResponse({
                "doc_id": str(doc.id),
                "doc_name": doc.original_name,
                "kb_name": doc.kb.name if doc.kb else "",
                "items": items,
                "total": len(items),
            })
        # 非 AJAX：渲染带数据的页面
        return render(request, "kb/inspection.html", {
            "doc": doc,
            "items": items,
            "total": len(items),
            "docs": docs_qs.only("id", "original_name", "kb__name"),
        })

    # 无指定文档：渲染文档选择页
    docs = (
        docs_qs
        .only("id", "original_name", "kb__name", "chunk_count")
        .order_by("-updated_at")
    )
    return render(request, "kb/inspection.html", {
        "docs": docs,
        "doc": None,
        "items": [],
        "total": 0,
    })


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
    ("llm_temperature", "llm_temperature", "float", "LLM_TEMPERATURE"),
    ("llm_vision", "llm_vision", "bool", "LLM_VISION"),
    ("qa_enhance", "qa_enhance", "bool", "QA_ENHANCE"),
    ("embedding_base_url", "embedding_base_url", "text", "EMBEDDING_BASE_URL"),
    ("embedding_api_key", "embedding_api_key", "password", "EMBEDDING_API_KEY"),
    ("embedding_model", "embedding_model", "text", "EMBEDDING_MODEL"),
    ("embedding_dimensions", "embedding_dimensions", "int", "EMBEDDING_DIMENSIONS"),
    ("kb_chunk_size", "kb_chunk_size", "int", "KB_CHUNK_SIZE"),
    ("kb_chunk_overlap", "kb_chunk_overlap", "int", "KB_CHUNK_OVERLAP"),
    ("kb_top_k", "kb_top_k", "int", "KB_TOP_K"),
    ("mineru_api_base", "mineru_api_base", "text", "MINERU_API_BASE"),
    ("mineru_api_key", "mineru_api_key", "password", "MINERU_API_KEY"),
    ("mineru_backend", "mineru_backend", "text", "MINERU_BACKEND"),
    ("mineru_lang", "mineru_lang", "text", "MINERU_LANG"),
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
    from .models import ConfigPreset, PRESET_CATEGORIES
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
            "mineru": cfg_mod.mineru_settings(),
            "rerank": cfg_mod.rerank_settings(),
        }

    if request.method == "POST":
        action = request.POST.get("action", "save")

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

        # ---- 保存为预设（按分类）：只存该分类的字段 ----
        if action == "preset_save":
            name = (request.POST.get("preset_name") or "").strip()
            category = request.POST.get("category", "")
            if not name:
                msg = "请填写配置名称。"
                if is_ajax: return _json_response(False, msg)
                messages.error(request, msg); return redirect("kb:settings")
            if category not in PRESET_CATEGORIES:
                msg = "分类无效。"
                if is_ajax: return _json_response(False, msg)
                messages.error(request, msg); return redirect("kb:settings")
            fields = PRESET_CATEGORIES[category]
            _apply_form_to_cfg(cfg, request.POST, category)
            cfg.save()
            preset, created = ConfigPreset.objects.update_or_create(
                name=name, category=category,
                defaults={"data": cfg.snapshot(fields)},
            )
            # 当前生效配置即该预设 → 标记为激活
            setattr(cfg, f"active_preset_{category}", name)
            cfg.save(update_fields=[f"active_preset_{category}"])
            msg = f"{dict(ConfigPreset.Category.choices)[category]} 配置「{name}」已{'保存' if created else '更新'}并启用。"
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
            cfg.apply(preset.data, fields)
            setattr(cfg, f"active_preset_{preset.category}", preset.name)
            cfg.save()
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
            for cat, fields in PRESET_CATEGORIES.items():
                if cfg.snapshot(fields) != before[cat]:
                    setattr(cfg, f"active_preset_{cat}", "")
            cfg.save()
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
        "mineru": cfg_mod.mineru_settings(),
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
    for _cat in ("llm", "embedding", "retrieval", "mineru", "rerank"):
        _name = getattr(cfg, f"active_preset_{_cat}")
        _p = (ConfigPreset.objects.filter(category=_cat, name=_name)
              .values_list("id", flat=True).first()) if _name else None
        active_pid[_cat] = str(_p) if _p else ""
    return render(request, "kb/settings.html", {
        "eff": eff,
        # 弹窗实时数据：生效值 + 每分类当前激活的配置名（编辑弹窗预填用）。
        # 模板用 |json_script 渲染（XSS 安全，勿改回 |safe + json.dumps）
        "eff_payload": {
            "eff": eff,
            "active": {
                "llm": cfg.active_preset_llm,
                "embedding": cfg.active_preset_embedding,
                "retrieval": cfg.active_preset_retrieval,
                "mineru": cfg.active_preset_mineru,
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
            "mineru": cfg.active_preset_mineru,
            "rerank": cfg.active_preset_rerank,
        },
        "active_pid": active_pid,
    })


def _apply_form_to_cfg(cfg, post, category: str = ""):
    """把 POST 表单值写入 SiteConfig（空值清空以回退 .env）。

    指定 category 时只应用该分类的字段（弹窗按分类提交，未提交的其它分类
    保持原值不被清空）；不指定则应用全部字段（整表提交的旧路径）。
    """
    from .config import normalize_openai_base_url
    from .models import PRESET_CATEGORIES

    allowed = set(PRESET_CATEGORIES[category]) if category in PRESET_CATEGORIES else None

    for form_name, model_field, ftype, _env in _CONFIG_FIELDS:
        if allowed is not None and model_field not in allowed:
            continue
        if ftype == "bool":  # checkbox：勾选=任意真值，未勾选=缺省
            setattr(cfg, model_field, bool((post.get(form_name) or "").strip()))
            continue
        raw = (post.get(form_name) or "").strip()
        if raw == "":
            setattr(cfg, model_field, "" if ftype in ("text", "password") else None)
            continue
        if ftype == "float":
            setattr(cfg, model_field, float(raw))
        elif ftype == "int":
            setattr(cfg, model_field, int(raw))
        else:
            if model_field == "llm_base_url":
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
    if target not in ("", "all", "llm", "embedding", "mineru", "rerank"):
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
                "temperature": 0,
                "max_tokens": 64,
                "stream": False,
            }
            cfg_mod.validate_answer_endpoint(llm)
            payload.update(cfg_mod.answer_extra_body(llm))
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

    def _ping_mineru(base_url, api_key):
        # 只探根 /health 不够：3.x 也有 /health，却撑不起 4.x 的解析协议。
        # 读服务端版本号，顺带把将要使用的协议（4.0 File API / 4.1 Tasks API）报出来。
        from .pipeline import mineru_probe
        return mineru_probe(base_url, api_key)

    llm = cfg_mod.llm_settings()
    emb = cfg_mod.embedding_settings()
    mineru = cfg_mod.mineru_settings()

    if target in ("", "all", "llm"):
        results["llm"] = _ping_llm(llm["base_url"], llm["api_key"], llm["model"])
    if target in ("", "all", "embedding"):
        results["embedding"] = _ping_embedding(
            emb["base_url"], emb["api_key"], emb["model"],
        )
    if target in ("", "all", "mineru"):
        results["mineru"] = _ping_mineru(mineru["api_base"], mineru["api_key"])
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


def home(request):
    """落地页：品牌 + 一句话说明 + 三项能力 + 真实库数据统计。"""
    from django.db.models import Sum

    from .models import Document, KnowledgeBase
    from . import access
    visible=KnowledgeBase.objects.filter(access.kb_q(request.user) if request.user.is_authenticated else access.shared_q())
    return render(request, "home.html", {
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
