"""Teams「本人账号」通道的常驻进程：不启动调度器，不监听 HTTP。"""
from django.core.management.base import BaseCommand, CommandError

from kb.teams_owner import Channel
from kb.teams_signin import MISSING


class Command(BaseCommand):
    help = "用已登录的 Teams 账号轮询指定聊天并回答（本人账号通道）。"

    def add_arguments(self, parser):
        parser.add_argument("--check-config", action="store_true", help="检查配置、命令行、登录和监听清单，不回答任何消息。")

    def handle(self, *args, **options):
        from kb import teams_signin
        if not teams_signin.owner():
            raise CommandError("请先设置 FOS_TEAMS_OWNER_EMAIL（本人账号通道登录用的账号）。")
        if not teams_signin.installed():
            raise CommandError(MISSING)
        channel = Channel()
        if not options["check_config"]:
            channel.run_forever()
            return
        rows = channel.doctor()
        for ok, line in rows:
            self.stdout.write("%s  %s" % ("ok   " if ok else "FAIL ", line))
        if any(not ok for ok, _ in rows):
            raise CommandError("本人账号通道还没有就绪。")
