"""Run the standalone personal WeChat receiver, without starting other schedulers."""
import asyncio
import signal

from django.core.management.base import BaseCommand, CommandError

from kb import wechat


def _ensure_file_limit():
    """Leave room for the Chroma cache, the long poll and concurrent searches."""
    try:
        import resource
    except ImportError:  # Windows
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
    if soft != resource.RLIM_INFINITY and soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        soft = target
    return soft


class Command(BaseCommand):
    help = "接收个人微信 ClawBot 私聊，并按绑定账号的权限回答。"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="为每个已绑定用户收取一批消息并回复。")
        parser.add_argument("--check-config", action="store_true", help="仅检查服务开关和连接数，不联系微信。")

    def handle(self, *args, **options):
        if not wechat.deployment_allows():
            if options["check_config"]:
                raise CommandError("微信接入已停用。")
            return
        if options["check_config"]:
            if not wechat.enabled():
                self.stdout.write("微信接入已在站点设置中关闭。")
                return
            self.stdout.write(f"微信接入已启用，已连接 {wechat._connected().count()} 个账号。")
            return
        if options["once"]:
            count = asyncio.run(wechat.run(once=True))
            self.stdout.write(f"已回答 {count} 条消息。")
            return
        try:
            limit = _ensure_file_limit()
            if limit is not None:
                self.stdout.write(f"微信接收进程文件描述符上限为 {limit}。")
        except (OSError, ValueError):
            self.stderr.write("无法提高微信接收进程的文件描述符上限，请检查服务配置。")
        self.stdout.write("微信私聊接收服务已启动。")
        asyncio.run(self.serve())

    async def serve(self):
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(wechat.run())
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        except (NotImplementedError, RuntimeError):
            pass
        try:
            await task
        except asyncio.CancelledError:
            pass
