"""Account-scoped inference routes. The site configuration is always the fallback."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import ipaddress
import logging
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
import httpx

from .config import embedding_settings, llm_settings, normalize_openai_base_url, ocr_settings
from .feed_credentials import _cipher
from .feed_protocol import validate_url
from .models import ConfigPreset, PersonalService, SiteConfig

log = logging.getLogger(__name__)
_routes = ContextVar("personal_inference", default=None)
DEFAULTS = {"ocr": ocr_settings, "llm": llm_settings, "embedding": embedding_settings}
URL_FIELDS = {"ocr": "ocr_api_base", "llm": "llm_base_url", "embedding": "embedding_base_url"}


@dataclass(frozen=True)
class Route:
    kind: str
    base: str
    model: str
    key: str = field(repr=False)
    allow_private: bool = False
    dimensions: int | None = None


def normalize_base(value, kind):
    if not value or len(value) > 512 or any(c.isspace() or c in "\\%?#" for c in value):
        raise ValueError("请输入有效的服务地址。")
    base = normalize_openai_base_url(value, ollama=kind == "embedding")
    validate_url(base)
    if "@" in urlsplit(base).netloc:
        raise ValueError("请输入有效的服务地址。")
    if any(p in {".", ".."} for p in urlsplit(base).path.split("/")):
        raise ValueError("请输入有效的服务地址。")
    return base


def route_for(row, user, default, site):
    from .pipeline import _native_embedding_class
    kind = row.kind
    base = normalize_base(row.base_url, kind)
    hostname = urlsplit(base).hostname
    try:
        address = ipaddress.ip_address(hostname)
        loopback = address.is_loopback
    except ValueError:
        address = None
        loopback = hostname == "localhost"
    if not loopback and not (site.all_remote_apis_enabled or (kind == "llm" and site.llm_remote_enabled)):
        raise ValueError("管理员尚未开启此类远程服务。")
    system_base = default.get("api_base") or default.get("base_url")
    if kind == "embedding" and (row.model != default["model"] or row.dimensions != default["dimensions"] or
            _native_embedding_class(row.model, base) != _native_embedding_class(row.model, system_base)):
        raise ValueError("个人向量服务须使用系统当前的模型、维度和接口格式。")
    trusted = bool(user.is_staff or user.is_superuser or base == system_base)
    if not trusted:
        for preset in ConfigPreset.objects.filter(category=kind).values_list("data", flat=True):
            value = preset.get(URL_FIELDS[kind])
            if isinstance(value, str) and normalize_openai_base_url(value, ollama=kind == "embedding") == base:
                trusted = True
                break
    if not trusted and (loopback or (address and not address.is_global)):
        raise ValueError("内网服务地址需由管理员保存为该类服务的站点预设。")
    key = _cipher().decrypt(row.encrypted_key.encode()).decode() if row.encrypted_key else ""
    return Route(kind, base, row.model, key, trusted, row.dimensions)


def load_routes(user_id):
    if not user_id:
        return {}
    result = {}
    for row in PersonalService.objects.select_related("user").filter(user_id=user_id, user__is_active=True):
        try:
            result[row.kind] = route_for(row, row.user, DEFAULTS[row.kind](), SiteConfig.get())
        except (ValueError, InvalidToken, KeyError):
            log.info("Personal %s configuration unavailable, using site service", row.kind)
    return result


def document_routes(doc_id):
    from .models import Document
    owner = Document.objects.filter(pk=doc_id).values_list("uploaded_by_id", flat=True).first()
    return load_routes(owner)


def scoped_worker(func):
    routes = snapshot()
    def run(*args, **kwargs):
        with use_routes(routes):
            return func(*args, **kwargs)
    return run


def current(kind):
    return (_routes.get() or {}).get(kind)


@contextmanager
def use_routes(routes):
    token = _routes.set(routes)
    try:
        yield
    finally:
        _routes.reset(token)


def has_scope():
    return _routes.get() is not None


def snapshot():
    return dict(_routes.get() or {})


def failed(route):
    # One unavailable endpoint should cost at most one attempt per operation.
    routes = _routes.get()
    if routes and routes.get(route.kind) is route:
        routes.pop(route.kind, None)
    log.info("Personal %s request failed, using site service", route.kind)


class PersonalServiceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        interactive = ((request.method == "POST" and path.startswith("/kb/"))
                       or (path.startswith("/kb/doc/") and path.endswith("/boxes/")))
        if interactive and not path.startswith(("/kb/settings/", "/kb/restore/")) and request.user.is_authenticated:
            with use_routes(load_routes(request.user.pk)):
                return self.get_response(request)
        return self.get_response(request)


def pinned_target(route, url):
    from fos_rag.offline import inference_peer
    from .feed_http import resolve_target
    base = httpx.URL(route.base)
    if (url.scheme, url.netloc) != (base.scheme, base.netloc):
        raise ValueError("个人服务返回了其他主机地址。")
    port = base.port or (443 if base.scheme == "https" else 80)
    with inference_peer(base.host, port):
        host, address = resolve_target(str(url), route.allow_private)
    return url.copy_with(host=address), host, port


class PersonalTransport(httpx.BaseTransport):
    """Pin the validated peer for each request, while retaining the original TLS name."""
    def __init__(self, route):
        self.route = route
        self.transport = httpx.HTTPTransport(trust_env=False)

    def handle_request(self, request):
        from fos_rag.offline import inference_peer
        pinned_url, host, port = pinned_target(self.route, request.url)
        headers = {name: value for name, value in request.headers.items() if name in
                   {"accept", "content-type", "content-length", "accept-encoding", "transfer-encoding", "x-session-id"}}
        if self.route.key:
            headers["Authorization"] = "Bearer " + self.route.key
        headers["Host"] = request.url.netloc.decode("ascii")
        extensions = dict(request.extensions)
        timeouts = dict(extensions.get("timeout") or {})
        timeouts["connect"] = min(timeouts.get("connect") or 4, 4)
        extensions["timeout"] = timeouts
        pinned = httpx.Request(request.method, pinned_url,
            headers=headers, stream=request.stream, extensions={**extensions, "sni_hostname": host})
        with inference_peer(pinned_url.host, port):
            return self.transport.handle_request(pinned)

    def close(self):
        self.transport.close()


def client(route, timeout):
    headers = {"Authorization": "Bearer " + route.key} if route.key else {}
    return httpx.Client(transport=PersonalTransport(route), trust_env=False, follow_redirects=False,
                        headers=headers, timeout=httpx.Timeout(timeout, connect=min(4, timeout)))
