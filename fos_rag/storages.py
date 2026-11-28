"""带平台前缀的静态/媒体 URL。

平台把应用挂在 /uc<NN>/ 下（Caddy 剥前缀后转发）。Django 的
StaticFilesStorage 不读 FORCE_SCRIPT_NAME：reverse() 带前缀而
{% static %} 不带，部署后页面引用根绝对 /static/... 会被浏览器
解析到站点根而 404。这里在 storage.url() 统一补前缀；本地开发
（不设 APP_BASE_PATH）与默认行为完全一致。
"""
from __future__ import annotations

from django.conf import settings
from django.contrib.staticfiles.storage import StaticFilesStorage
from django.core.files.storage import FileSystemStorage


class PrefixedStaticFilesStorage(StaticFilesStorage):
    def url(self, name):
        return (settings.FORCE_SCRIPT_NAME or "") + super().url(name)


class PrefixedFileSystemStorage(FileSystemStorage):
    def url(self, name):
        return (settings.FORCE_SCRIPT_NAME or "") + super().url(name)
