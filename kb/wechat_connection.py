"""Private state shared by the WeChat profile page and the outbound listener."""
import json
from datetime import timedelta

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, Subquery
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from accounts.models import WeChatConnection
from .feed_credentials import CredentialKeyReadError, _cipher
from .models import SiteConfig

State = WeChatConnection.State
PENDING = (State.WAITING, State.SCANNED, State.PIN)
LEASE = timedelta(seconds=100)


class InvalidBinding(ValueError):
    """The encrypted binding failed validation, as distinct from a storage outage."""


def deployment_allows():
    return settings.WECHAT_ENABLED and not settings.LOCAL_ONLY


def enabled():
    return deployment_allows() and SiteConfig.objects.filter(wechat_enabled=True).exists()


def pairing_allowed(started_at):
    """Called inside the write transaction after iLink returns, never lock across network I/O."""
    if not deployment_allows():
        return False
    cfg = SiteConfig.objects.select_for_update().filter(wechat_enabled=True).only("wechat_enabled_since").first()
    return bool(cfg and (not cfg.wechat_enabled_since or cfg.wechat_enabled_since <= started_at))


def active_connections():
    # Re-evaluate policy in the same DB statement as each lease, access or delivery check.
    if not deployment_allows():
        return WeChatConnection.objects.none()
    policy = SiteConfig.objects.filter(wechat_enabled=True)
    return WeChatConnection.objects.filter(
        Exists(policy), state=State.CONNECTED, user__is_active=True, linked_at__isnull=False,
    ).annotate(enabled_since=Subquery(policy.values("wechat_enabled_since")[:1]))


@transaction.atomic
def set_enabled(value):
    if value and not deployment_allows():
        raise PermissionError("当前部署禁止微信接入。")
    # SiteConfig is a singleton. A repeated enable must not move the message cutoff.
    cfg, _ = SiteConfig.objects.select_for_update().get_or_create()
    now = timezone.now()
    SiteConfig.objects.filter(pk=cfg.pk, wechat_enabled=not value).update(
        wechat_enabled=value, wechat_enabled_since=now if value else None, updated_at=now)
    if not value:
        invalidate(WeChatConnection.objects.filter(state__in=PENDING), State.EXPIRED)
        # Fence in-flight polls and replies even if the site is immediately re-enabled.
        WeChatConnection.objects.filter(state=State.CONNECTED).update(
            lease_owner=None, lease_until=None, last_seen=None)


@sensitive_variables()
def seal(link, config, *, create=False):
    """Protect the login ticket, access token and updates cursor, including their binding."""
    payload = [link.user_id, link.session_key.hex, config]
    return _cipher(create=create).encrypt(json.dumps(payload, separators=(",", ":")).encode()).decode()


@sensitive_variables()
def unseal(link):
    try:
        user_id, key, config = json.loads(_cipher().decrypt(link.encrypted_config.encode()))
    except CredentialKeyReadError:
        raise
    except (InvalidToken, TypeError, ValueError):
        raise InvalidBinding("微信连接凭据不可用。") from None
    if (user_id, key) != (link.user_id, link.session_key.hex) or not isinstance(config, dict):
        raise InvalidBinding("微信连接凭据不匹配。")
    return config


def invalidate(query, state=State.INVALID, reason=""):
    """Remove all credentials and release the verified identities for a new login."""
    return query.update(state=state, encrypted_config="", bot_id=None, peer_id=None, linked_at=None,
                        expires_at=None, lease_owner=None, lease_until=None, seen=[], last_seen=None,
                        last_error=reason)


def expire_pending():
    invalidate(WeChatConnection.objects.filter(state__in=PENDING, expires_at__lte=timezone.now()), State.EXPIRED)
