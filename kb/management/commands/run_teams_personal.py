from django.core.management.base import BaseCommand, CommandError

from kb import teams_personal, teams_signin


class Command(BaseCommand):
    help = "使用各用户自己的 Teams 登录，在选定的聊天中响应 Hi EnGenie。"

    def add_arguments(self, parser):
        parser.add_argument("--check-config", action="store_true", help="只检查 Teams 命令行是否已安装。")
        parser.add_argument("--once", action="store_true", help="轮询一次后退出。")

    def handle(self, *args, **options):
        if not teams_signin.installed():
            raise CommandError(teams_signin.MISSING)
        if options["check_config"]:
            self.stdout.write("Teams 命令行已安装。")
            return
        count = teams_personal.run(once=options["once"])
        if options["once"]:
            self.stdout.write(f"已回答 {count} 条消息。")
