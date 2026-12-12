"""Account-owned delivery workflows shared by report tasks and knowledge bases."""
from cryptography.fernet import InvalidToken
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from kb.feed_credentials import _cipher
from .models import PersonalTeamsWorkflow

Target = PersonalTeamsWorkflow.Target
TEAMS_TARGETS = (Target.CHAT, Target.CHANNEL)


def teams_choices():
    return [(target.value, target.label) for target in TEAMS_TARGETS]


def choices_for(user):
    saved = set(PersonalTeamsWorkflow.objects.filter(user=user).values_list("target", flat=True))
    return [{"target": target, "label": label, "saved": target in saved}
            for target, label in teams_choices()]


def email_choice_for(user):
    support = PersonalTeamsWorkflow.objects.filter(user=user, target=Target.EMAIL).values_list(
        "html_attachments_supported", flat=True).first()
    return {"target": Target.EMAIL.value, "label": Target.EMAIL.label, "saved": support is not None,
            "html_attachments_supported": bool(support)}


def _matches(kind, target):
    return ((kind == "email" and target == Target.EMAIL)
            or (kind == "teams" and target in TEAMS_TARGETS))


def task_reference(user, target, previous, *, kind="teams"):
    if target == "task" and kind in ("teams", "email"):
        return None
    if not _matches(kind, target):
        raise ValueError("请选择有效的邮件工作流。" if kind == "email" else "请选择有效的 Teams 工作流。")
    reference = {"owner": user.pk, "target": target}
    # An unrelated edit must not detach a missing personal link or activate a task URL.
    if reference != previous and not PersonalTeamsWorkflow.objects.filter(user=user, target=target).exists():
        raise ValueError("请先在个人信息中保存邮件工作流。" if kind == "email" else "请先在个人信息中保存所选的 Teams 工作流。")
    return reference


def linked_workflow(reference, owner_id, *, kind="teams"):
    """Resolve one owner's selected endpoint and its own attachment capability together."""
    if (not owner_id or not isinstance(reference, dict) or reference.get("owner") != owner_id
            or not _matches(kind, reference.get("target"))):
        return "", False
    row = PersonalTeamsWorkflow.objects.filter(user_id=owner_id, target=reference["target"]).values_list(
        "encrypted_url", "html_attachments_supported").first()
    if not row or not row[0]:
        return "", False
    try:
        return _cipher().decrypt(row[0].encode()).decode(), kind == "email" and row[1]
    except InvalidToken:
        raise ValueError("无法解密邮件工作流，请在个人信息中重新保存链接。" if kind == "email"
                         else "无法解密 Teams 工作流，请在个人信息中重新保存链接。") from None


def linked_url(reference, owner_id):
    return linked_workflow(reference, owner_id)[0]


@transaction.atomic
@sensitive_variables("post", "url")
def _save(user, post):
    from kb.feed_reports import workflow_url

    support = post.get("html_attachments_supported") == "on"
    for target in Target.values:
        url = post.get(f"{target}_workflow_url", "").strip()
        remove = post.get(f"remove_{target}") == "on"
        if url and remove:
            raise ValueError("请选择替换或移除同一个工作流。")
        if remove:
            PersonalTeamsWorkflow.objects.filter(user=user, target=target).delete()
        elif url:
            url = workflow_url(url)
            encrypted = _cipher(create=True).encrypt(url.encode()).decode()
            PersonalTeamsWorkflow.objects.update_or_create(user=user, target=target, defaults={
                "encrypted_url": encrypted,
                "html_attachments_supported": target == Target.EMAIL and support,
            })
        elif target == Target.EMAIL and (support or post.get("html_attachments_present") == "1"):
            # Don't let a Teams-only edit in a stale browser tab overwrite an updated mail setting.
            if post.get("html_attachments_initial") == ("1" if support else "0"):
                continue
            saved = PersonalTeamsWorkflow.objects.filter(user=user, target=target)
            if support and not saved.exists():
                raise ValueError("请先填写邮件工作流链接，再确认附件映射。")
            saved.exclude(html_attachments_supported=support).update(html_attachments_supported=support)


@login_required
@require_http_methods(["GET", "POST"])
@never_cache
@sensitive_post_parameters("email_workflow_url", "chat_workflow_url", "channel_workflow_url")
def update(request):
    if request.method == "GET":
        return JsonResponse({"email_choice": email_choice_for(request.user), "teams_choices": choices_for(request.user)})
    try:
        _save(request.user, request.POST)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "投递工作流已保存。")
    return redirect(reverse("accounts:profile") + "#teams-workflows")
