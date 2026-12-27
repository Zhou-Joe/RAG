"""Inspect durable document cleanup jobs, optionally retry one bounded batch."""
from django.core.management.base import BaseCommand, CommandError

from kb.document_cleanup import run_cleanup
from kb.models import DocumentCleanup


class Command(BaseCommand):
    help = "查看待清理文档。仅指定 --retry 时重试，默认只读。"

    def add_arguments(self, parser):
        parser.add_argument("--kb", help="仅检查指定物理知识库 slug")
        parser.add_argument("--limit", type=int, default=20, help="最多检查或重试的任务数量")
        parser.add_argument("--retry", action="store_true", help="立即尝试一次，包括退避期内的任务")

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("--limit must be positive")
        pending = DocumentCleanup.objects.filter(completed_at__isnull=True)
        if options["kb"]:
            pending = pending.filter(kb_slug=options["kb"])
        self.stdout.write(f"pending={pending.count()}")
        jobs = list(pending.order_by("next_attempt_at", "pk").only(
            "pk", "kb_slug", "attempts", "next_attempt_at", "index_cleaned")[:limit])
        for job in jobs:
            self.stdout.write(f"{job.pk} kb={job.kb_slug} attempts={job.attempts} "
                              f"index_cleaned={job.index_cleaned} next={job.next_attempt_at.isoformat()}")
        if options["retry"]:
            for job in jobs:
                run_cleanup(job.pk)
            remaining = pending.filter(pk__in=[job.pk for job in jobs]).count()
            self.stdout.write(f"selected={len(jobs)} completed={len(jobs) - remaining} pending={pending.count()}")
            if remaining:
                raise CommandError(f"{remaining} selected jobs remain pending")
