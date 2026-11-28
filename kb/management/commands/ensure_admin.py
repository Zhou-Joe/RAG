"""按环境变量确保超级管理员存在（幂等；容器每次启动调用）。

ADMIN_USERNAME / ADMIN_PASSWORD 从平台 /uc<NN>/_settings/ 页面注入
（契约规则 5：明文密码绝不进 git）。缺任一变量时静默跳过，本地开发
不受影响。
"""
from __future__ import annotations

import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Ensure a superuser exists per ADMIN_USERNAME/ADMIN_PASSWORD env vars."

    def handle(self, *args, **options):
        name = os.environ.get("ADMIN_USERNAME", "").strip()
        password = os.environ.get("ADMIN_PASSWORD", "")
        if not name or not password:
            self.stdout.write("ensure_admin: ADMIN_USERNAME/ADMIN_PASSWORD 未设置，跳过")
            return
        user_model = get_user_model()
        user, created = user_model.objects.get_or_create(username=name)
        user.is_staff = True
        user.is_superuser = True
        user.set_password(password)
        user.save()
        self.stdout.write(
            f"ensure_admin: {name} {'created' if created else 'updated'} (superuser)"
        )
