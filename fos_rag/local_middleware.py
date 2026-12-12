"""Browser-side companion to the optional local-process network boundary."""
import os

from django.conf import settings


class LocalResourcePolicy:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if settings.LOCAL_ONLY:
            local_policy = (
                "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                "font-src 'self' data:; connect-src 'self'; worker-src 'self' blob:; "
                "frame-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self'"
            )
            # Enforce both policies so a report or document retains its own sandbox.
            existing = response.get('Content-Security-Policy')
            response['Content-Security-Policy'] = f'{existing}, {local_policy}' if existing else local_policy
        # 平台挂载在 /uc<NN>/ 下：代理剥前缀转发，但【不重写】出站 Location。
        # 从 request.path / 登录 next 生成的根绝对重定向会逃出挂载点
        # （浏览器落到站点根 404）。这里统一补 APP_BASE_PATH 前缀。
        base = os.environ.get("APP_BASE_PATH") or ""
        location = response.get("Location") if base else None
        if (location and location.startswith("/") and not location.startswith("//")
                and location != base and not location.startswith(base + "/")):
            response["Location"] = base + location
        return response
