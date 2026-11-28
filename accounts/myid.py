"""MyID 单点登录：工作站门口（/uc12/_auth/myid）登录后，应用直接认人，不再有第二个登录页。

门口（Caddy forward_auth → aigame-signin）在每个请求上带两个请求头：

- ``X-Aigame-User-Email``：Disney 账号邮箱（MyID 登录才有；门口密码登录没有）
- ``X-Aigame-User-Name``：显示名（URL 编码）

浏览器自己发来的同名请求头会在 :8080 站点入口被删掉，所以这两个头只可能来自门口。

账号对应规则（见 ``find_user``）：账号的邮箱 → 用户名就是邮箱 → 用户名是邮箱 @ 前那段。
都对不上就按原来的注册规则新建账号：只在「通用」部门、普通用户；部门和级别仍由
管理员在「用户管理」里分配（原有流程不变）。旧账号（如 Kingkong123）由全局管理员在
用户管理页填上本人的 Disney 邮箱，本人下次进来就是原来那个账号。

只在 ``settings.MYID_DOOR`` 为真时生效（工作站上 APP_BASE_PATH 有值即默认开启）；
本地 ``python manage.py runserver`` 照旧用 Django 自带的账号密码登录。
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote, unquote

from django.conf import settings
from django.contrib.auth import get_user_model, login, logout
from django.db import transaction
from django.shortcuts import render

logger = logging.getLogger(__name__)

EMAIL_HEADER = "HTTP_X_AIGAME_USER_EMAIL"
NAME_HEADER = "HTTP_X_AIGAME_USER_NAME"
BACKEND = "django.contrib.auth.backends.ModelBackend"
_EMAIL_RE = re.compile(r"^[^@\s<>,;\"']+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def door_enabled() -> bool:
    return bool(getattr(settings, "MYID_DOOR", False))


def base_path() -> str:
    return getattr(settings, "FORCE_SCRIPT_NAME", None) or ""


def door_signin_url(next_path: str) -> str:
    """门口的 MyID 登录地址；登录完回到 next_path（须是 /uc12/... 这种站内路径）。"""
    return f"{base_path()}/_auth/myid?next={quote(next_path, safe='')}"


def door_signout_url() -> str:
    return f"{base_path()}/_auth/logout"


def normalise_email(raw) -> str:
    """去空白转小写；不像邮箱的返回空串。"""
    value = (raw or "").strip().strip("<>").strip().lower()
    return value if _EMAIL_RE.match(value) else ""


def split_emails(text) -> list[str]:
    """从粘贴的一段文字里取出邮箱（Outlook/Teams 收件人「张三 <a.b@disney.com>; …」也行）。"""
    found = re.findall(r"[^\s<>,;\"'()（）；，]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text or "")
    out: list[str] = []
    for raw in found:
        email = normalise_email(raw)
        if email and email not in out:
            out.append(email)
    return out


def clean_name(raw_name, email: str = "") -> tuple[str, str]:
    """门口给的显示名 → (名, 姓)。去掉 first.x.last 这类名字里单独的中间 x。"""
    name = unquote(raw_name or "").strip()
    if not name or "@" in name:
        name = (email.split("@")[0] if email else "").replace(".", " ").replace("_", " ")
    parts = [p for p in name.split() if p.lower() != "x"]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0][:150], ""
    return " ".join(parts[:-1])[:150], parts[-1][:150]


def find_user(email: str):
    """MyID 邮箱对应的现有账号；没有返回 None。启用中的账号优先，其次最早建的。"""
    if not email:
        return None
    User = get_user_model()
    local = email.split("@")[0]
    for lookup in ({"email__iexact": email}, {"username__iexact": email},
                   # 用户名是 @ 前那段（如 chen.zhou）：只认还没填别的邮箱的账号
                   {"username__iexact": local, "email": ""}):
        user = User.objects.filter(**lookup).order_by("-is_active", "date_joined").first()
        if user is not None:
            return user
    return None


def email_owner(email: str, exclude_pk=None):
    """已经用这个邮箱登录的账号（邮箱字段或用户名等于它）。"""
    from django.db.models import Q

    User = get_user_model()
    qs = User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email))
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return qs.order_by("date_joined").first()


def create_account(email: str, raw_name: str = ""):
    """按原注册规则新建账号：用户名＝邮箱，无密码（只能 MyID 登录），只在「通用」部门。"""
    from .models import DEPARTMENT_GENERAL, UserProfile, assign_departments

    User = get_user_model()
    first, last = clean_name(raw_name, email)
    with transaction.atomic():
        user = User(username=email[:150], email=email, first_name=first, last_name=last)
        user.set_unusable_password()
        user.save()
        UserProfile.objects.update_or_create(user=user, defaults={"department": DEPARTMENT_GENERAL})
        assign_departments(user, [DEPARTMENT_GENERAL], primary=DEPARTMENT_GENERAL)
    logger.info("MyID: new account %s", email)
    return user


def user_for_identity(email: str, raw_name: str = ""):
    """门口认出的人 → 本应用账号（找不到就建）。顺手补上空着的邮箱和姓名。"""
    user = find_user(email)
    if user is None:
        return create_account(email, raw_name)
    changed = []
    if not (user.email or "").strip():
        user.email = email
        changed.append("email")
    if not (user.first_name or user.last_name):
        first, last = clean_name(raw_name, email)
        if first or last:
            user.first_name, user.last_name = first, last
            changed += ["first_name", "last_name"]
    if changed:
        user.save(update_fields=changed)
    return user


def is_myid_only_account(user) -> bool:
    """MyID 第一次进来时自动建的账号（用户名就是邮箱、没有密码）。"""
    return "@" in (user.username or "") and not user.has_usable_password()


def account_has_records(user) -> bool:
    """删掉这个账号会不会连带删掉它的数据（会话、消息、知识库等），账号本身的档案不算。"""
    from django.contrib.admin.models import LogEntry
    from django.db.models.deletion import Collector

    from .models import UserDepartment, UserProfile

    own = {get_user_model(), UserProfile, UserDepartment, LogEntry}
    from django.db.models import ProtectedError, RestrictedError

    collector = Collector(using="default")
    try:
        collector.collect([user])
    except (ProtectedError, RestrictedError):
        return True
    for batches in collector.field_updates.values():  # SET_NULL 之类（如知识库的创建人）也算
        for objs in batches:
            if objs.exists() if hasattr(objs, "exists") else len(objs):
                return True
    if any(model not in own and objs for model, objs in collector.data.items()):
        return True
    return any(model not in own and qs.exists()
               for qs in collector.fast_deletes for model in [qs.model])


class MyIDMiddleware:
    """放在 AuthenticationMiddleware 之后：请求带门口身份就以那个账号登录。

    门口没给身份（密码进门、或门口 MyID 关了）时退出应用里的旧会话：身份只认 MyID。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if door_enabled():
            response = self._sign_in(request)
            if response is not None:
                return response
        return self.get_response(request)

    def _sign_in(self, request):
        email = normalise_email(request.META.get(EMAIL_HEADER))
        if not email:
            if request.user.is_authenticated:
                logout(request)
            return None
        current = request.user
        if current.is_authenticated and (current.email or "").lower() == email and current.is_active:
            return None  # 同一个人，会话照旧
        user = user_for_identity(email, request.META.get(NAME_HEADER, ""))
        if not user.is_active:
            if current.is_authenticated:
                logout(request)
            return render(request, "accounts/myid_blocked.html", {"email": email}, status=403)
        if current.is_authenticated and current.pk == user.pk:
            return None
        login(request, user, backend=BACKEND)
        return None
