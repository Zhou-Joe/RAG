"""Authenticated, same-origin operations pages and read-only queries."""
from functools import wraps
import hashlib
import json
import logging
import re
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from fos_rag.isolated_model import AnalysisError
from kb.access import is_global_admin

from . import ai, runtime, sources
from .access import can_query
from .forms import OracleConnectionForm, SplunkConnectionForm

logger = logging.getLogger(__name__)


def api(view):
    @wraps(view)
    @never_cache
    def guarded(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"detail": "请先登录工作台。"}, status=401)
        if not can_query(request.user):
            return JsonResponse({"detail": "此账号需要运维数据工作台访问权限。"}, status=403)
        try:
            return view(request, *args, **kwargs)
        except (sources.SourceError, AnalysisError) as exc:
            return JsonResponse({"detail": str(exc)}, status=exc.status)
        except Exception as exc:
            logger.error("Operations query failed (%s)", type(exc).__name__)
            return JsonResponse({"detail": "运维服务暂时无法完成请求，请稍后重试。"}, status=503)
    return guarded


def json_body(request, limit=16384):
    if request.content_type != "application/json":
        raise AnalysisError("请使用 JSON 查询参数。", 415)
    if len(request.body) > limit:
        raise AnalysisError("查询条件过长。", 413)
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise AnalysisError("查询参数格式无效。") from exc
    if not isinstance(data, dict):
        raise AnalysisError("查询参数必须是对象。")
    return data


@require_GET
@login_required
@never_cache
@ensure_csrf_cookie
def index(request):
    if not can_query(request.user):
        return render(request, "operations_workbench/access.html", {"operations_workspace": True}, status=403)
    assets = Path(settings.BASE_DIR) / "static" / "operations_workbench"
    digest = hashlib.sha256()
    for asset in sorted(assets.glob("**/*")):
        # Vendored libraries carry their version in the directory name.
        if asset.is_file() and "vendor" not in asset.relative_to(assets).parts:
            digest.update(asset.read_bytes())
    return render(request, "operations_workbench/index.html", {"operations_workspace": True,
                  "asset_version": digest.hexdigest()[:12]})


@require_http_methods(["GET", "POST"])
@login_required
@never_cache
@sensitive_post_parameters("DOWNTIME_DB_PASSWORD", "SPLUNK_PASSWORD")
@sensitive_variables()
def connection_settings(request):
    if not request.user.is_active or not is_global_admin(request.user):
        raise PermissionDenied
    sections = {
        "oracle": ("Maximo / Downtime", OracleConnectionForm),
        "splunk": ("Splunk Apex", SplunkConnectionForm),
    }
    selected = request.POST.get("source") if request.method == "POST" else None
    if request.method == "POST" and selected not in sections:
        return HttpResponseBadRequest("请选择有效的数据源。")
    forms = {
        source: (label, form_class(request.POST if source == selected else None))
        for source, (label, form_class) in sections.items()
    }
    status = 200
    if selected:
        form = forms[selected][1]
        if form.is_valid():
            try:
                runtime.save_connection_options(form.updates())
            except (OSError, ValueError):
                form.add_error(None, "无法保存本机配置，请检查部署目录和文件权限。")
                status = 503
            else:
                messages.success(request, "连接配置已保存。")
                return redirect("operations_workbench:connection_settings")
        else:
            status = 400
    return render(request, "operations_workbench/settings.html", {
        "operations_workspace": True, "connection_forms": forms,
    }, status=status)


@require_GET
@api
def catalog(request):
    return JsonResponse(sources.catalog())


@require_POST
@api
def query(request):
    data = json_body(request)
    action = data.get("action")
    params = data.get("params", {})
    if not isinstance(action, str) or not isinstance(params, dict):
        raise AnalysisError("请选择操作，并填写有效的查询条件。")
    result = sources.run_action(action, params)
    return JsonResponse({"action": action, "source": action.partition(".")[0], "data": result})


@require_POST
@api
def export(request):
    data = json_body(request)
    action, params = data.get("action"), data.get("params", {})
    if not isinstance(action, str) or not isinstance(params, dict):
        raise AnalysisError("请选择操作，并填写有效的查询条件。")
    return JsonResponse(sources.export(action, params))


@require_POST
@api
def ask(request):
    return JsonResponse(ai.ask(json_body(request, limit=65536)))


@require_GET
@api
def pdf(request, kind, code):
    lang = request.GET.get("lang", "CN")
    content = sources.render_pdf(kind, code, lang)
    response = HttpResponse(content, content_type="application/pdf")
    name = "-".join(re.sub(r"[^A-Za-z0-9._-]", "_", part)[:40] for part in (kind, code, lang))
    disposition = "attachment" if request.GET.get("download") == "1" else "inline"
    response["Content-Disposition"] = f'{disposition}; filename="{name}.pdf"'
    response["Content-Length"] = str(len(content))
    response["X-Content-Type-Options"] = "nosniff"
    return response
