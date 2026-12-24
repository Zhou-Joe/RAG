"""accounts app: 登录/注册/登出/用户部门管理 URL"""
from django.urls import path

from . import entra, mcp, memory, services, teams_link, teams_personal, teams_workflows, views, wechat

app_name = "accounts"

urlpatterns = [
    # 工作站上由 MyID 单点登录（accounts/myid.py）；本地开发仍是账号密码
    path("login/", views.login_view, name="login"),
    # 登出必须 POST；MyID 开启时再到门口退出
    path("logout/", views.logout_view, name="logout"),
    path("register/", views.register_view, name="register"),
    path("services/", services.services, name="services"),
    path("profile/", views.profile, name="profile"),
    path("profile/mcp/", mcp.update, name="mcp_connections"),
    path("profile/mcp/callback/", mcp.oauth_callback, name="mcp_oauth_callback"),
    path("profile/entra/", entra.connection, name="entra_connection"),
    path("profile/wechat/", wechat.page, name="wechat"),
    path("profile/wechat/api/", wechat.api, name="wechat_api"),
    path("profile/teams/", teams_personal.page, name="teams_personal"),
    path("profile/teams/api/", teams_personal.api, name="teams_personal_api"),
    path("profile/teams-chat/", teams_link.pairing, name="teams_link"),
    path("profile/teams-workflows/", teams_workflows.update, name="teams_workflows"),
    path("memory/", memory.manage, name="memory"),
    path("memory/agent.md", memory.download, name="agent_md"),
    path("password/change/", views.password_change, name="password_change"),
    path("users/", views.user_list, name="user_list"),
]
