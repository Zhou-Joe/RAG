"""Account-owned Teams destinations used by Auto Data Engine report tasks."""
from cryptography.fernet import InvalidToken
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from kb.feed_credentials import _cipher
from .models import PersonalTeamsWorkflow


def choices_for(user):
    saved = set(PersonalTeamsWorkflow.objects.filter(user=user).values_list("target", flat=True))
    return [{"target": target, "label": label, "saved": target in saved}
            for target, label in PersonalTeamsWorkflow.Target.choices]


def task_reference(user, target, previous):
    if target == "task":
        return None
    if target not in PersonalTeamsWorkflow.Target.values:
        raise ValueError("请选择有效的 Teams 工作流。")
    reference = {"owner": user.pk, "target": target}
    if reference != previous and not PersonalTeamsWorkflow.objects.filter(user=user, target=target).exists():
        raise ValueError("请先在个人信息中保存所选的 Teams 工作流。")
    return reference


def linked_url(reference, owner_id):
    if not owner_id or reference.get("owner") != owner_id:
        return ""
    encrypted = PersonalTeamsWorkflow.objects.filter(user_id=owner_id, target=reference["target"]).values_list(
        "encrypted_url", flat=True).first()
    if not encrypted:
        return ""
    try:
        return _cipher().decrypt(encrypted.encode()).decode()
    except InvalidToken:
        raise ValueError("无法解密 Teams 工作流，请在个人信息中重新保存链接。") from None


@transaction.atomic
@sensitive_variables("post", "url")
def _save(user, post):
    from kb.feed_reports import workflow_url

    for target in PersonalTeamsWorkflow.Target.values:
        url = post.get(f"{target}_workflow_url", "").strip()
        remove = post.get(f"remove_{target}") == "on"
        if url and remove:
            raise ValueError("请选择替换或移除同一个工作流。")
        if remove:
            PersonalTeamsWorkflow.objects.filter(user=user, target=target).delete()
        elif url:
            url = workflow_url(url)
            encrypted = _cipher(create=True).encrypt(url.encode()).decode()
            PersonalTeamsWorkflow.objects.update_or_create(user=user, target=target, defaults={"encrypted_url": encrypted})


@login_required
@require_POST
@never_cache
@sensitive_post_parameters("chat_workflow_url", "channel_workflow_url")
def update(request):
    try:
        _save(request.user, request.POST)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Teams 工作流设置已保存。")
    return redirect(reverse("accounts:profile") + "#teams-workflows")
