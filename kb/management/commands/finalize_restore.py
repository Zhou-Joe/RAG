"""启动期完成数据恢复换入（容器 CMD 第一步，先于 migrate）。

restore 页面的 apply 只把备份解压到 staging 并写 PENDING 标记，然后
退出容器；重启后本命令在任何数据库连接建立之前完成文件换入，
避免 Windows/占用锁问题。
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from kb import restore


class Command(BaseCommand):
    requires_system_checks = []
    help = "Swap staged restore data into place if a PENDING flag exists."

    def handle(self, *args, **options):
        root = restore._restore_root()
        for kind, flag, swapper in (
            ("db", "PENDING_db", restore._swap_db_stage),
            ("media", "PENDING_media", restore._swap_media_stage),
        ):
            marker = root / flag
            if (root / f"{flag}.failed").exists():
                raise CommandError(f"上次恢复失败。请检查暂存数据及日志后将 {flag}.failed 改回 {flag} 并重新启动。")
            if not marker.exists():
                continue
            self.stdout.write(f"finalize_restore: applying {kind} …")
            try:
                swapper()
            except Exception as exc:
                raise CommandError(f"{kind} 恢复未完成，已保留暂存数据。请修复错误并重启：{exc}") from exc
            marker.unlink()
            self.stdout.write(f"finalize_restore: {kind} restored")
