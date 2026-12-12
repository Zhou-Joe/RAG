"""Dedicated Teams Socket Mode process. Does not start schedulers or listen on HTTP."""
import asyncio
import os
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from kb.teams_chat import TeamsChat
from kb.teams_socket import serve


class Command(BaseCommand):
    help = "使用 Teams Socket Mode 接收私聊与群聊中对 EnGenie 的提及。"

    def add_arguments(self, parser):
        parser.add_argument("--check-config", action="store_true", help="仅检查本机配置和 SDK，不连接 Teams。")

    def handle(self, *args, **options):
        try:
            tenant = UUID(settings.TEAMS_TENANT_ID)
            app = UUID(settings.TEAMS_APP_ID)
            if not tenant.int or not app.int:
                raise ValueError
        except ValueError:
            raise CommandError("请设置有效的 FOS_TEAMS_APP_ID 和 FOS_TEAMS_TENANT_ID。") from None
        secret = os.environ.get("FOS_TEAMS_CLIENT_SECRET", "").strip()
        filename = os.environ.get("FOS_TEAMS_CLIENT_SECRET_FILE")
        if not secret and filename:
            try:
                secret = Path(filename).read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                raise CommandError("无法读取 Teams 密钥文件，请检查路径和权限。") from None
        if not secret:
            raise CommandError("请为机器人进程设置 FOS_TEAMS_CLIENT_SECRET_FILE 或 FOS_TEAMS_CLIENT_SECRET。")
        if options["check_config"]:
            try:
                from microsoft_teams.apps import App  # noqa: F401
                from microsoft_teams.apps.socket_mode import SocketModeAdapter  # noqa: F401
            except ImportError:
                raise CommandError("请安装 requirements-teams.txt 中的依赖。") from None
            self.stdout.write("Teams 配置和 SDK 已就绪，尚未连接。")
            return
        try:
            asyncio.run(serve(app_id=str(app), tenant_id=str(tenant), client_secret=secret, handler=TeamsChat()))
        except KeyboardInterrupt:
            return
        except RuntimeError as exc:
            raise CommandError(str(exc)) from None
