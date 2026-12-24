"""Project membership and review for mixed reference libraries."""
import re
from collections import Counter

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import access, archive, archive_tracker, register_text
from .archive_reader import parse_pages
from .models import ArchivePolicy, ArchiveProject, ArchiveRecord, KnowledgeBase
from .pdf_pages import PdfError, PdfPages

STATES = {"unread": "未分析", "waiting": "已暂停", "pending": "排队中", "running": "分析中",
          "deep_pending": "排队中", "deep_running": "分析中", "reading": "分析中",
          "matching": "待对照项目", "checking": "待对照项目", "ready": "已分析", "failed": "分析失败"}
FILTERS = {"all": "全部资料", "unfiled": "待归档", "review": "待确认建议", "errors": "需核对",
           "active": "处理中", "unread": "未分析"}


def _settings(post, kb):
    instructions = post.get("instructions", "").strip()
    if len(instructions) > 800:
        raise ValueError("归档说明最多 800 字。")
    suggest = "suggest" in post or "registry" in post
    enabled = "enabled" in post
    defaults = {
        "enabled": enabled, "suggest": suggest, "pre_read": "pre_read" in post,
        "auto_file": suggest and "auto_file" in post, "instructions": instructions,
        "registry": suggest and "registry" in post,
        # Reading every page in detail follows a filing only where the register files.
        "auto_deep": suggest and "registry" in post and "auto_deep" in post,
    }
    # The notes are typed only while the register is on: switching it off keeps what was learned.
    if "notes" in post:
        defaults["notes"] = archive.distinct(post.get("notes", "").splitlines(), size=archive.NOTE, cap=archive.NOTES)
    policy, _ = ArchivePolicy.objects.update_or_create(kb=kb, defaults=defaults)
    if "notes" in post and not policy.notes:
        policy.note_sources.all().delete()
    if not enabled:
        scope = archive.documents(kb, KnowledgeBase.objects.all())
        ArchiveRecord.objects.filter(document__in=scope, status__in=archive.ACTIVE).update(status="waiting")


def _typed_fields(text, previous):
    """Fields as a manager types them, one a line: 名称 = 值, several values parted by ; or ；."""
    fields = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = re.split(r"\s*[=＝:：]\s*", line.strip(), maxsplit=1)
        if len(parts) != 2 or not parts[0]:
            raise ValueError("项目字段请每行写一个：名称 = 值。")
        label, raw = parts
        if label in previous and raw == archive.shown(previous[label]):
            fields[label] = previous[label]
            continue
        values = [value.strip() for value in re.split(r"\s*[;；]\s*", raw) if value.strip()]
        if values:
            values = archive.distinct(values, size=max(map(len, values)), cap=len(values))
            fields[label] = values[0] if len(values) == 1 else values
    return fields


def _selected(post, docs):
    selected = set(post.getlist("document"))
    if not 1 <= len(selected) <= 50:
        raise ValueError("请选择本页需要处理的文件。")
    from uuid import UUID
    try:
        keys = [UUID(s) for s in selected]
    except ValueError:
        raise Http404
    subset = docs.filter(pk__in=keys)
    if subset.count() != len(selected):
        raise Http404
    return subset


def _hints(kb, docs, policy, candidates, projects, complete):
    """Suggestions awaiting confirmation: from filed neighbours and from rows a comparison found close."""
    rows = {p.pk: p for p in projects}
    hints = archive.project_hints(kb, docs, rows) if policy and policy.suggest else {}
    if policy and policy.registry and complete:
        loose = ArchiveRecord.objects.filter(document__in=candidates, status="ready", project_locked=False, projects=None)
        for item in loose.only("pk", "result"):
            decision = (item.result or {}).get("registry") or {}
            row = rows.get(decision.get("candidate")) if type(decision.get("candidate")) is int else None
            if row is not None and item.pk not in hints:
                hints[item.pk] = {"target": row.pk, "name": row.name, "quote": decision.get("quote", ""),
                                  "reason": decision.get("reason") or "等待新线索，自动重试"}
    return hints


@transaction.atomic
def _change(request, kb, docs):
    post = request.POST
    action = post.get("action")
    policy = ArchivePolicy.objects.select_for_update().filter(kb=kb).first()
    readable = docs_for_user(kb, request.user)
    accessible = archive.visible_projects(kb, readable)
    if action == "settings":
        if "notes" in post and not archive.notes_visible(policy, readable, archive.complete_register(kb, accessible)):
            raise Http404
        _settings(post, kb)
        archive_tracker.sync(kb)
        return "设置已保存。"
    if not policy:
        raise Http404
    if action == "reset":
        if not policy.registry:
            raise ValueError("请先开启「维护项目信息表」。")
        rows, cleared = archive.reset_register(kb, request.user)
        return f"项目信息表已清空 · {rows} 个项目 · {cleared} 份文件的项目归属已清除，改好说明后重新对照即可生成"
    if action in ("history", "retry", "correct", "deep") and not policy.enabled:
        raise ValueError("请先开启自动分类。")
    if action in ("history", "retry", "correct", "deep"):
        from .ingestion import start
        transaction.on_commit(start, robust=True)
    if action == "history":
        if post.get("scope") == "unread":
            docs = docs.filter(Q(archive_record__isnull=True) | Q(archive_record__status__in=["waiting", "failed"]))
        elif post.get("scope") in ("projects", "incremental"):
            if not policy.registry:
                raise ValueError("请先开启「维护项目信息表」。")
            # Seeding comes first so every comparison is queued with the same stamp and runs in upload order.
            filed = archive.seed_register(kb, docs)[1] if "seed" in post else 0
            if filed:
                archive_tracker.sync(kb)
            if post.get("scope") == "incremental":
                full, compare = archive.queue_incremental(docs, policy)
                return f"增量归档 · 分析 {full} 份 · 仅匹配项目 {compare} 份"
            count = archive.queue_register(docs)
            return f"已加入项目信息表对照 · {count}" + (f"（已按追踪记录归入项目 · {filed}）" if "seed" in post else "")
        elif post.get("scope") != "all":
            raise ValueError("请选择分析范围。")
        count = archive.queue(docs)
        return f"已加入分析队列 · {count}"
    if action in ("project", "unlock"):
        target = post.get("project", "")
        if not target.isdecimal() or len(target) > 18:
            raise ValueError("请选择要编辑的项目。")
        row = get_object_or_404(accessible.select_for_update(), pk=target)
        if action == "unlock":
            row.locked = []
            row.save(update_fields=["locked"])
            archive_tracker.sync(kb, {row.pk})
            return "已解除锁定，归档分析可以继续补充这个项目。"
        name = " ".join(post.get("name", row.name).split())[:archive.NAME]
        if not name:
            raise ValueError("请填写项目名称。")
        code = " ".join(post.get("code", row.code).split())[:archive.CODE]
        if code and any(value.casefold() == code.casefold() for value in
                        ArchiveProject.objects.filter(kb=kb).exclude(pk=row.pk).values_list("code", flat=True)):
            raise ValueError("项目编号重复，请先核对项目信息表。")
        if (row.code.casefold() != code.casefold() or row.name != name and not code) and not row.key.startswith("record:"):
            # Retire legacy name/code lookup keys. Tracker seed keys are stable identities.
            row.key = f"project:{row.pk}"
        row.name, row.code = name, code
        if "fields" in post:
            if "original_fields" in post:
                # A background comparison may have updated other lines while the
                # form was open. Only apply the lines the manager changed.
                original = _typed_fields(post["original_fields"], row.fields)
                edited = _typed_fields(post["fields"], original)
                for label in original.keys() - edited.keys():
                    row.fields.pop(label, None)
                row.fields.update({k: v for k, v in edited.items() if v != original.get(k)})
            else:
                row.fields = _typed_fields(post["fields"], row.fields)
        # A form with no checked boxes unlocks everything. Legacy edits omit the
        # marker and leave the manager's choices for surviving fields alone.
        locks = post.getlist("locked") if "locks_present" in post or "locked" in post else row.locked
        if "original_locks_present" in post:
            initial, selected = set(post.getlist("original_locked")), set(locks)
            locks = (set(row.locked) - (initial - selected)) | (selected - initial)
        row.locked = sorted({"name", "code", *row.fields}.intersection(locks or []))
        row.save()
        archive.retry_related(row)
        archive_tracker.sync(kb, {row.pk})
        return "项目信息已保存。"
    hints = _hints(kb, readable, policy, docs, accessible,
                   archive.complete_register(kb, accessible)) if action == "accept" else {}
    docs = _selected(post, docs)
    if action == "deep":
        if not policy.registry:
            raise Http404
        return f"已加入分析队列 · {archive.queue(docs, deep=True)}"
    if action == "retry":
        return f"已加入分析队列 · {archive.queue(docs)}"
    if action == "correct":
        if docs.count() != 1:
            raise Http404
        doc = docs.get()
        kind = post.get("kind", "")
        ranges = post.get("drawing_pages", "").strip()
        if (doc.is_spreadsheet or kind and (kind not in archive.KINDS or kind in ("mixed", "spreadsheet"))
                or kind == "drawing" and doc.file_type not in ("pdf", "image", "ppt", "pptx")):
            raise ValueError("请核对文件格式和文档类型。")
        if ranges:
            if doc.file_type != "pdf" or len(ranges) > 300:
                raise ValueError("请核对图纸页码。")
            with PdfPages(doc.file.path) as pdf:
                parse_pages(ranges, len(pdf))
        ArchiveRecord.objects.update_or_create(document=doc, defaults={"override": kind, "drawing_pages": ranges})
        archive.queue(docs, deep=policy.registry)
        return "已保存人工分类并安排重新分析。"
    if action not in ("move", "link", "clear", "accept", "release"):
        raise Http404
    if action in ("move", "link"):
        name = post.get("name", "").strip()
        if name:
            project = archive.project_for(kb, name)
        else:
            target = post.get("project", "")
            if not target.isdecimal() or len(target) > 18:
                raise ValueError("请选择已有项目或填写新项目名称。")
            project = get_object_or_404(accessible.distinct(), pk=target, records__document__in=readable)
    affected = set()
    for doc in docs.order_by("pk"):
        item, _ = ArchiveRecord.objects.select_for_update().get_or_create(document=doc, defaults={"status": "waiting"})
        affected.update(item.projects.values_list("pk", flat=True))
        if action == "accept":
            candidate = hints.get(item.pk) or item.result.get("suggestion", {})
            if (item.status != "ready" or not candidate.get("name") or item.project_locked
                    or request.POST.get(str(doc.pk)) != item.updated_at.isoformat()):
                raise ValueError("只可采纳当前待确认的建议，请刷新后重试。")
            if candidate.get("target"):
                if post.get("target_" + str(doc.pk)) != str(candidate["target"]):
                    raise ValueError("匹配的项目已改变，请刷新后重试。")
                project = get_object_or_404(accessible, pk=candidate["target"])
            else:
                project = archive.project_for(kb, candidate["name"], candidate.get("code", ""))
        if action in ("link", "move", "accept") and not accessible.filter(pk=project.pk).exists():
            raise Http404
        if action == "link":
            item.projects.add(project)
        elif action in ("clear", "release"):
            item.projects.clear()
        else:
            item.projects.set([project])
        item.project_locked = action != "release"
        item.save(update_fields=["project_locked", "updated_at"])
        affected.update(item.projects.values_list("pk", flat=True))
    archive_tracker.sync(kb, affected)
    return "项目关联已更新。"


def docs_for_user(kb, user, *, writable=False):
    permission = access.managed_q(user) if writable else access.kb_q(user)
    return archive.documents(kb, KnowledgeBase.objects.filter(permission))


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def home(request, slug):
    kb = get_object_or_404(KnowledgeBase, slug=slug, parent=None)
    if not archive.supported(kb) or not access.kb_accessible(request.user, kb):
        raise Http404
    manager = access.can_manage_kb(request.user, kb)
    if request.method == "POST":
        if not manager:
            raise Http404
        try:
            message = _change(request, kb, docs_for_user(kb, request.user, writable=True))
        except (ValueError, PdfError, OSError) as exc:
            if not isinstance(exc, ValueError):
                return HttpResponseBadRequest("无法读取原 PDF。")
            return HttpResponseBadRequest(str(exc), content_type="text/plain; charset=utf-8")
        if request.headers.get("X-Archive-Action"):
            return JsonResponse({"ok": True, "message": message})
        messages.success(request, message)
        return redirect("kb:archive", slug=slug)
    policy = ArchivePolicy.objects.filter(kb=kb).first()
    if not manager and not policy:
        raise Http404
    docs = docs_for_user(kb, request.user)
    # An unchanged poll only needs one aggregate in the viewer's document scope.
    stats = docs.aggregate(total=Count("pk"), latest=Max("archive_record__updated_at"),
                           changed=Max("updated_at"), busy=Count("pk", filter=Q(
                               archive_record__status__in=archive.ACTIVE)))
    revision = archive.digest(str((request.user.pk, manager, stats)))
    poll = request.headers.get("X-Archive-Revision")
    if poll == revision and stats["busy"]:
        return HttpResponse(status=204)
    project = request.GET.get("project", "")
    kind = request.GET.get("kind", "")
    state = request.GET.get("state", "all")
    query = request.GET.get("q", "").strip()[:160]
    filters = dict(FILTERS)
    if policy and policy.registry:
        filters.pop("review")
        filters.update(by_kind="按类型归档", unfiled="未完成归档", errors="处理提示")
        if state == "review":  # Bookmarks from before automatic filing.
            state = "by_kind"
    if (project and (not project.isdecimal() or len(project) > 18)
            or kind and kind not in archive.KINDS or state not in filters):
        return HttpResponseBadRequest()
    accessible = archive.visible_projects(kb, docs)
    complete = archive.complete_register(kb, accessible)
    projects = list(accessible.filter(records__document__in=docs).distinct())
    project_ids = {p.pk for p in projects}
    hints = {} if policy and policy.registry else _hints(kb, docs, policy, docs, projects, complete)
    counts = Counter()
    project_counts = Counter()
    by_kind = Counter()
    matches = []
    items = docs.select_related("kb__parent", "archive_record").defer("md_content", "html_content").prefetch_related(
        "archive_record__projects", "archive_record__sheets")
    for doc in items:
        item = getattr(doc, "archive_record", None)
        status = item.status if item else "unread"
        ready = status == "ready"
        result = item.result if ready else {}
        if not complete and "registry" in result:
            result = {key: value for key, value in result.items() if key != "registry"}
        if ready and item.pk in hints:
            result = {**result, "suggestion": hints[item.pk]}
        linked = [p for p in item.projects.all() if p.pk in project_ids] if item else []
        flags = {"all"}
        decision = (item.result.get("registry") or {}) if ready else {}
        typed = bool(ready and policy and policy.registry and not linked and not item.project_locked
                       and (decision.get("filed_by_kind") or decision.get("pending_evidence")))
        if typed:
            flags.add("by_kind")
            result = {**result, "suggestion": {},
                      "warnings": [w for w in result.get("warnings", []) if w not in (archive.CONFLICT, archive.AMBIGUOUS)]}
        elif not linked:
            flags.add("unfiled")
        if (ready and not linked and not item.project_locked and not (policy and policy.registry)
                and result.get("suggestion", {}).get("name")):
            flags.add("review")
        if status in archive.ACTIVE:
            flags.add("active")
        if status in ("unread", "waiting"):
            flags.add("unread")
        if result.get("warnings") or status == "failed":
            flags.add("errors")
        counts.update(flags)
        project_counts.update(p.pk for p in linked)
        if state not in flags or project and not any(str(p.pk) == project for p in linked):
            continue
        if ready:
            present = {item.kind, *(s["kind"] for s in result.get("sections", []))}
            present.update(s["kind"] for s in result.get("parts", []))
            if result.get("drawing_pages"):
                present.add("drawing")
            by_kind.update(present)
        if kind and (not ready or kind not in present):
            continue
        if query and query.casefold() not in " ".join([doc.original_name, *(p.name for p in linked), str(result)]).casefold():
            continue
        sections = [(archive.KINDS[s["kind"]], s) for s in result.get("sections", [])]
        matches.append({"doc": doc, "item": item, "linked": linked, "sections": sections,
                        "by_kind": typed,
                        "status": STATES[status], "label": archive.KINDS.get(item.kind) if ready else "",
                        "parts": [(archive.KINDS[s["kind"]], s) for s in result.get("parts", [])],
                        "result": result, "review": "review" in flags, "ready": ready,
                        "registry": result.get("registry") if ready else None,
                        "facts": [(label, archive.shown(value)) for label, value in (
                            ((result.get("registry") or {}).get("facts") or {}).get("fields") or {}).items()] if ready else [],
                        "editable": manager and access.can_manage_kb(request.user, doc.kb)})
    editor_data = {}
    for p in projects:
        p.count = project_counts[p.pk]
        p.locks = archive.lock_labels(p)
        p.pairs = archive.shown_fields(p)
        if manager:
            editor_data[p.pk] = {"name": p.name, "code": p.code, "locked": p.locked,
                                 "fields": "\n".join(f"{label} = {text}" for label, text in p.pairs)}
    # The table shows the fields the projects share, in the order they first appeared.
    columns = list(dict.fromkeys(label for p in projects for label, _ in p.pairs))[:12]
    for p in projects:
        compact = register_text.clean_fields(p.fields)
        p.cells = [archive.shown(compact.get(label, p.fields.get(label, ""))) for label in columns]
    configured = bool(policy)
    selected = next((p for p in projects if str(p.pk) == project), None)
    history = []
    if manager and selected:
        entries = list(selected.changes.order_by("-pk")[:30])
        sources = dict(docs.filter(pk__in=[e.document_id for e in entries]).values_list("pk", "original_name"))
        history = [(entry, sources[entry.document_id]) for entry in entries if entry.document_id in sources]
    policy = policy or ArchivePolicy(kb=kb)
    show_notes = manager and policy.registry and archive.notes_visible(policy, docs, complete)
    if show_notes:
        policy.note_lines = "\n".join(note for note in (policy.notes if isinstance(policy.notes, list) else []) if isinstance(note, str))
    page = Paginator(matches, 40).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "kb/archive.html#archive_body" if poll else "kb/archive.html", {
        "revision": revision, "editor_data": editor_data,
        "kb": kb, "can_manage": manager, "policy": policy, "configured": configured, "show_notes": show_notes,
        "can_reset": manager and policy.registry and bool(projects) and archive.can_reset_register(kb, request.user),
        "columns": columns, "projects": projects, "filters": [(k, label, counts[k]) for k, label in filters.items()],
        "page": page, "project": project, "state": state, "kind": kind, "query": query,
        "overview": [(label, by_kind[k]) for k, label in archive.KINDS.items() if by_kind[k]],
        "selected": selected, "history": history,
        "kinds": archive.KINDS.items(), "params": params.urlencode(), "active": counts["active"],
        "count": counts["all"], "unfiled": counts["unfiled"], "filed_by_kind": counts["by_kind"], "errors": counts["errors"],
    })
