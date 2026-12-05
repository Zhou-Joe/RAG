"""Owner-scoped Entra credentials for SharePoint and OneDrive folder monitors."""
from secrets import compare_digest

from cryptography.fernet import InvalidToken
from django.contrib.auth import get_user_model
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from . import access
from .feed_credentials import _cipher
from .models import PersonalEntraConnection, SharePointSource
from .sharepoint_client import FolderError, application_ids, credential_value, form_config, unpack


MISSING_PROFILE = "请先在个人信息中配置 Entra 连接。"


def profile_summary(user):
    return PersonalEntraConnection.objects.filter(user=user).values("tenant_id", "client_id").first()


def importable_sources(user):
    return (SharePointSource.objects.filter(access.managed_q(user, "kb__"), kb__created_by=user,
                                            kb__parent__isnull=True, kb__purpose="sharepoint",
                                            entra_owner__isnull=True, auth_mode="application")
            .exclude(connection="").order_by("kb__name", "pk"))


@sensitive_variables("secret")
@transaction.atomic
def save_profile(user, tenant, client, secret, *, create_only=False):
    ids = application_ids(tenant, client)
    if not all(ids.values()):
        raise FolderError("请填写租户 ID 和应用 ID。")
    secret = credential_value(secret)
    # Serialize first-use saves from different wizards as well as edits to an existing profile.
    get_user_model().objects.select_for_update().only("pk").get(pk=user.pk)
    row = PersonalEntraConnection.objects.filter(user=user).first()
    if row and create_only:
        if _matches_supplied(_credentials(row), {**ids, "secret": secret}):
            return
        raise FolderError("个人 Entra 连接已保存，请刷新后使用。")
    if not secret and (not row or any(str(getattr(row, key)) != value for key, value in ids.items())):
        raise FolderError("首次设置或更改应用身份时，请填写客户端密钥值。")
    row = row or PersonalEntraConnection(user=user)
    row.tenant_id, row.client_id = ids["tenant_id"], ids["client_id"]
    if secret:
        row.encrypted_secret = _cipher(create=True).encrypt(secret.encode()).decode()
    row.save()


def _matches_supplied(saved, supplied):
    return all(not value or compare_digest(saved[key].encode(), value.encode()) for key, value in supplied.items())


@sensitive_variables("secret")
def _credentials(row):
    try:
        secret = _cipher().decrypt(row.encrypted_secret.encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise FolderError("无法解密连接配置，请恢复服务器的凭据密钥。") from exc
    return {"tenant_id": str(row.tenant_id), "client_id": str(row.client_id), "secret": secret}


def runtime_config(source):
    config = unpack(source)
    if source.auth_mode != "application" or not source.entra_owner_id:
        return config
    if source.entra_owner_id != source.kb.created_by_id:
        raise FolderError("知识库所有者已变更，请重新授权个人 Entra 连接。")
    row = PersonalEntraConnection.objects.filter(user_id=source.entra_owner_id).first()
    if not row:
        raise FolderError(MISSING_PROFILE)
    return {**config, **_credentials(row)}


@sensitive_variables("inline", "effective")
def connection_from_form(post, user, source=None, *, saving=False):
    """Return source fields, storable workflow settings, and the effective client configuration."""
    mode = post.get("sp_auth", source.auth_mode if source else "application")
    scope = post.get("sp_entra_scope")
    if mode == "application" and scope is None:
        if source and source.auth_mode == mode:
            scope = "personal" if source.entra_owner_id else "library"
        else:
            # Pre-profile clients send their own credentials without a scope selector.
            scope = "library" if any(post.get(k) for k in ("sp_tenant_id", "sp_client_id", "sp_secret")) else "personal"
    if mode == "application" and scope not in ("personal", "library"):
        raise FolderError("请选择有效的 Entra 凭据来源。")
    personal = mode == "application" and scope == "personal"
    fields, stored = form_config(post, source, personal_entra=personal)
    fields["entra_owner_id"] = user.pk if personal else None
    if not personal:
        return fields, stored, stored

    if source and source.entra_owner_id and source.entra_owner_id != user.pk:
        if post.get("sp_entra_scope") != "personal" or not post.get("sp_list_url") or (
                stored["layout"] == "separate" and not post.get("sp_content_url")):
            raise FolderError("知识库所有者已变更，请重新填写工作流地址并授权个人 Entra 连接。")
    inline = application_ids(post.get("sp_tenant_id", ""), post.get("sp_client_id", ""))
    inline["secret"] = credential_value(post.get("sp_secret", ""))
    row = PersonalEntraConnection.objects.filter(user=user).first()
    if row:
        effective = _credentials(row)
        if not _matches_supplied(effective, inline):
            raise FolderError("个人 Entra 连接已保存，请在个人信息中修改。")
    else:
        if any(inline.values()):
            if not all(inline.values()):
                raise FolderError("请填写租户 ID、应用 ID 和客户端密钥值。")
            if saving:
                save_profile(user, inline["tenant_id"], inline["client_id"], inline["secret"], create_only=True)
        elif not saving or post.get("sp_start") == "on":
            raise FolderError(MISSING_PROFILE)
        effective = inline
    return fields, stored, {**stored, **effective}
