"""accounts app: 登录/注册/登出/用户部门管理 URL"""
from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    # 工作站上由 MyID 单点登录（accounts/myid.py）；本地开发仍是账号密码
    path("login/", views.login_view, name="login"),
    # 登出必须 POST；MyID 开启时再到门口退出
    path("logout/", views.logout_view, name="logout"),
    path("register/", views.register_view, name="register"),
    path("profile/", views.profile, name="profile"),
    path("password/change/", views.password_change, name="password_change"),
    path("users/", views.user_list, name="user_list"),
]
