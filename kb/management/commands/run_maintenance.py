"""执行随部署下发的一次性维护任务（kb/maintenance_requests.json）。"""
from django.core.management.base import BaseCommand

from kb.maintenance import pending, run_pending


def _line(outcome: dict) -> str:
    parts = [f"{outcome['state']} {outcome['id']}: {outcome['done']}/{outcome['total']} 份"]
    if outcome.get("requeued"):
        parts.append(f"重新识别 {outcome['requeued']} 份")
    if outcome.get("waiting"):
        parts.append(f"其中 {outcome['waiting']} 份还在队列里")
    if outcome.get("chunks"):
        parts.append(f"{outcome['chunks']} 个片段")
    if outcome["failed"]:
        parts.append(f"失败 {outcome['failed']} 份")
    if outcome.get("error"):
        parts.append(outcome["error"])
    return "，".join(parts)


class Command(BaseCommand):
    help = "执行随部署下发的一次性维护任务，每项只执行一次，结果记在数据目录的 maintenance/ 下"

    def handle(self, *args, **options):
        if not pending():
            self.stdout.write("没有待执行的维护任务。")
            return
        for outcome in run_pending(lambda outcome: self.stdout.write(_line(outcome))):
            self.stdout.write(self.style.ERROR(_line(outcome)) if outcome["state"] == "failed" or outcome["failed"]
                              else self.style.SUCCESS(_line(outcome)))
