"""站点级模板上下文。"""
from __future__ import annotations

import os


def app_base(request):
    """平台部署前缀（/uc<NN>；本地为空）。模板/JS 拼接根相对 URL 时带上。"""
    from django.conf import settings

    # MYID_DOOR：工作站上由 Disney 账号（MyID）登录，模板据此隐藏密码相关的入口
    return {"APP_BASE_PATH": os.environ.get("APP_BASE_PATH") or "",
            "MYID_DOOR": bool(getattr(settings, "MYID_DOOR", False))}
