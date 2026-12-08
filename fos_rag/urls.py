"""fos_rag URL Configuration."""
from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView

from accounts.views import admin_login_view
from kb import views
from kb import desktop_releases

# 后台不另设登录页：MyID 开启时交给 accounts.login_view（须在 admin.site.urls 之前）
admin.site.login = admin_login_view
from .interface_language import catalogue

urlpatterns = [
    path("desktop/releases/publish/", desktop_releases.publish, name="desktop_release_publish"),
    path("desktop/releases/latest/<str:target>/", desktop_releases.latest, name="desktop_release_latest"),
    path("desktop/releases/<str:version>/<str:target>/download/", desktop_releases.download, name="desktop_release_download"),
    path("desktop/releases/<str:version>/<str:target>/installer/", desktop_releases.download,
         {"installer": True}, name="desktop_release_installer"),
    path("health/", lambda r: __import__("django.http", fromlist=["HttpResponse"]).HttpResponse("ok", content_type="text/plain"), name="health"),
    path("health/queue/", views.queue_health, name="queue_health"),   # 队列体检：网关 Basic 挡着，见 kb/views.py
    path("i18n/catalog.js", catalogue, name="interface_catalogue"),
    path("admin/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("kb/", include("kb.urls")),
    path("dashboard/", include("dashboard.urls")),
    path("feedback/", include("feedback.urls")),
    # 运维数据工作台：站点已恢复；仅员工或「运维数据工作台」组成员可打开与查询（见其 views.can_query）。
    path("tools/operations/", include("operations_workbench.urls")),
    # 首页：简单导航
    path("", views.home, name="home"),
    # 设计原型（可移除）
    path("prototype/", TemplateView.as_view(template_name="prototype.html"), name="prototype"),
]
