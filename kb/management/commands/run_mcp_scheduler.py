"""Independent MCP polling. Never starts reporting, folder, API or browser collection loops."""
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from kb.feeds import run_due
from kb.models import FeedSchedulerState


def heartbeat():
    FeedSchedulerState.objects.update_or_create(key="mcp", defaults={"heartbeat_at": timezone.now()})


def scan():
    close_old_connections()
    try:
        run_due(mcp_only=True)
    finally:
        close_old_connections()


class Command(BaseCommand):
    help = "独立运行已到期的 MCP 采集任务。"

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=int, default=30)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        interval = options["interval"]
        if not 5 <= interval <= 60:
            raise CommandError("扫描间隔必须为5至60秒。")
        if options["once"]:
            heartbeat()
            run_due(mcp_only=True)
            return

        self.stdout.write("MCP scheduler started.")
        # Keep the heartbeat current while slow tools run. Never queue a second sweep behind one.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-scheduler") as worker:
            current = None
            try:
                while True:
                    close_old_connections()
                    try:
                        heartbeat()
                        if current is not None and current.done():
                            finished, current = current, None
                            finished.result()
                        if current is None:
                            current = worker.submit(scan)
                    except Exception as exc:
                        self.stderr.write("MCP scheduler tick failed: " + type(exc).__name__)
                    finally:
                        close_old_connections()
                    time.sleep(interval)
            except KeyboardInterrupt:
                self.stdout.write("MCP scheduler stopped.")
