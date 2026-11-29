"""Team contribution settings and source-backed department home links."""
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Q, Value
from django.db.models.functions import StrIndex
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from . import access
from .models import DEPARTMENT_GENERAL, Document, KnowledgeBase, KnowledgeBasePin, LibraryStarter


def readers(kb):
    users = get_user_model().objects.filter(is_active=True)
    if kb.department != DEPARTMENT_GENERAL:
        departments = [kb.department, *kb.shared_department_names]
        users = users.filter(Q(profile__department__in=departments) |
                             Q(profile__memberships__department__name__in=departments))
    return users.distinct().order_by("username")


def source_documents(kb, user):
    return access.accessible_docs(user).select_related(None).filter(Q(kb=kb) | Q(kb__parent=kb))


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def settings_view(request, slug):
    roots = KnowledgeBase.objects.filter(parent=None, visibility="shared").filter(access.managed_q(request.user))
    if request.method == "POST":
        roots = roots.select_for_update()
    kb = get_object_or_404(roots, slug=slug)
    accepts_uploads = access.file_upload_libraries().filter(pk=kb.pk).exists()
    candidates = readers(kb)
    documents = source_documents(kb, request.user)
    error = ""
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action in ("grant", "revoke"):
                member = request.POST.get("member", "")
                if not member.isascii() or not member.isdigit() or len(member) > 18:
                    raise ValueError("请选择团队成员。")
                if action == "grant":
                    account = candidates.filter(pk=member).first()
                    if account is None or not accepts_uploads:
                        raise ValueError("请选择有权查看此库的成员。")
                    kb.contributors.add(account)
                else:
                    kb.contributors.remove(member)
            elif action == "starters":
                rows = []
                for position in (1, 2):
                    question = request.POST.get(f"question_{position}", "").strip()
                    doc_id = request.POST.get(f"document_{position}", "").strip()
                    excerpt = request.POST.get(f"excerpt_{position}", "").strip()
                    if not any((question, doc_id, excerpt)):
                        continue
                    if not question or len(question) > 300 or not doc_id or not 3 <= len(excerpt) <= 160:
                        raise ValueError("请填写问题、来源文档和 3 至 160 个字符的原文。")
                    if not documents.filter(pk=doc_id).annotate(
                        match=StrIndex("md_content", Value(excerpt))).filter(match__gt=0).exists():
                        raise ValueError("在所选文档中找不到这段原文。")
                    rows.append(LibraryStarter(kb=kb, position=position, question=question,
                                               document_id=doc_id, excerpt=excerpt))
                kb.starter_questions.all().delete()
                LibraryStarter.objects.bulk_create(rows)
                kb.featured_on_home = request.POST.get("featured") == "on"
                kb.save(update_fields=["featured_on_home"])
            else:
                raise ValueError("请选择有效的操作。")
        except (ValidationError, ValueError) as exc:
            error = str(exc) if isinstance(exc, ValueError) else "请选择有效的来源文档。"
        else:
            messages.success(request, "团队设置已保存。")
            return redirect("kb:team_settings", slug=slug)
    saved = {row.position: row for row in kb.starter_questions.filter(document__in=documents)}
    slots = []
    for position in (1, 2):
        row = saved.get(position)
        slots.append({"position": position,
                      "question": request.POST.get(f"question_{position}", row.question if row else ""),
                      "document": request.POST.get(f"document_{position}", str(row.document_id) if row else ""),
                      "excerpt": request.POST.get(f"excerpt_{position}", row.excerpt if row else "")})
    return render(request, "kb/team_settings.html", {
        "kb": kb, "slots": slots, "error": error, "accepts_uploads": accepts_uploads,
        "featured": (request.POST.get("featured") == "on" if request.POST.get("action") == "starters" else kb.featured_on_home),
        "candidates": candidates.exclude(contribution_libraries=kb).only("id", "username", "first_name", "last_name"),
        "contributors": kb.contributors.order_by("username").only("id", "username"),
        "documents": documents.order_by("original_name").only("id", "original_name"),
    }, status=400 if error else 200)


def home_libraries(user):
    if not access.can_use_kbs(user):
        return []
    pins = KnowledgeBasePin.objects.filter(user=user, kb_id=OuterRef("pk"))
    visible_sources = access.accessible_docs(user)
    starters = (LibraryStarter.objects.filter(document__in=visible_sources)
                .filter(Q(document__kb_id=F("kb_id")) | Q(document__kb__parent_id=F("kb_id")))
                .annotate(match=StrIndex("document__md_content", "excerpt")).filter(match__gt=0))
    departments = [name for name in access.user_departments(user) if name != DEPARTMENT_GENERAL]
    team = KnowledgeBase.objects.filter(pk=OuterRef("pk")).filter(
        Q(department__in=departments) | Q(shared_departments__name__in=departments))
    roots = access.accessible_kbs(user).annotate(personal_pin=Exists(pins), team_match=Exists(team))
    featured = (Q(visibility="shared", featured_on_home=True) & (Q(team_match=True) | Q(department=DEPARTMENT_GENERAL)))
    selected = list(roots.filter(Q(personal_pin=True) | featured)
                    .order_by("-team_match", "-featured_on_home", "-personal_pin", "name", "pk")
                    .prefetch_related(Prefetch("starter_questions", queryset=starters, to_attr="home_questions"))[:6])
    if selected:
        return selected
    # A new department can open its existing libraries before anyone curates questions.
    return list(roots.filter(visibility="shared").filter(Q(team_match=True) | Q(department=DEPARTMENT_GENERAL))
                .order_by("-team_match", "name", "pk")[:3])


def record_source_visit(user, doc):
    from django.utils import timezone
    from .models import SourceVisitDay
    if doc.kb.visibility == "shared" and doc.status == Document.Status.COMPLETED:
        SourceVisitDay.objects.get_or_create(user=user, day=timezone.localdate())
