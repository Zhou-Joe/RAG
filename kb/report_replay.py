"""Read-only report simulations. Never call models, claim a check, publish or deliver."""

from collections import Counter
from datetime import UTC, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count
from django.utils import timezone

from . import feed_reports as reports
from .feed_cron import CronSchedule
from .report_conditions import digest_condition, evaluate_trigger, notification_reason, trigger_matching_rows
from .report_sources import TrackerReportScope, plan_source, scope_accessible


def _example(row):
    # Only display the selected report output, never the full underlying record.
    values = []
    for label, value in row.items():
        if value is None or value == "" or isinstance(value, (list, dict)):
            continue
        values.append(f"{label} {value}")
        if len(values) == 3:
            break
    return " · ".join(" ".join(part.split())[:48] for part in values).replace("`", "ˋ")


def _window(source, spec, at, scope):
    _, rows = reports.table(source, spec, as_of=at, allow_empty=True, tracker_scope=scope)
    trigger = spec.get("trigger")
    matched = evaluate_trigger(trigger, rows)["matched"] if trigger else bool(rows)
    examples = []
    if matched:
        examples = trigger_matching_rows(trigger, rows) if trigger else rows
    return matched, [_example(row) for row in examples[:3]]


def summarize(plan, reload_plan, *, now=None):
    """Use current authorized data for each calendar window. Do not mutate trigger state."""
    source = plan_source(plan)
    reports.require_feed(plan.created_by, source)
    reports.validate_report_visibility(source, plan.spec)
    end = (now or timezone.now()).astimezone(UTC)
    start = end - timedelta(days=7)
    history = dict(
        plan.deliveries.filter(created_at__gt=start, created_at__lte=end)
        .values("status")
        .annotate(total=Count("pk"))
        .values_list("status", "total")
    )
    actual = (
        f"近 7 天实际记录（含测试） · 已受理 {history.get('accepted', 0)} 次，"
        f"跳过 {history.get('skipped', 0)} 次，失败 {history.get('failed', 0)} 次，"
        f"其他状态 {sum(n for k, n in history.items() if k not in ('accepted', 'skipped', 'failed'))} 次。"
    )
    if plan.schedule_mode != "cron" or "documents" in plan.spec or digest_condition(plan.spec.get("trigger")):
        return actual + "\n此任务依赖文档解析、语义判断或非定时事件，回放只显示实际记录，未调用模型或发送。"
    spec = reports.normalize(plan.spec, source)
    trigger = spec.get("trigger")
    cron = CronSchedule(plan.cron, plan.timezone)
    zone = ZoneInfo(spec.get("schedule", {}).get("timezone") or source.timezone)
    scope = TrackerReportScope(source) if plan.tracker_id else None
    cache, samples, by_day = {}, [], Counter()
    checks = matches = 0
    notified, last = False, None
    # Iterating UTC minutes also covers both occurrences of a repeated local hour.
    minute = start.replace(second=0, microsecond=0)
    for offset in range(1, 7 * 24 * 60 + 1):
        at = minute + timedelta(minutes=offset)
        if not cron.matches(at):
            continue
        checks += 1
        window = reports.date_window(spec["range"], at, zone)
        if window not in cache:
            cache[window] = _window(source, spec, at, scope)
        matched, examples = cache[window]
        if not matched:
            notified = False
            continue
        matches += 1
        if trigger and notification_reason(trigger, matched=True, notified=notified, last=last, now=at):
            continue
        notified, last = True, at
        by_day[at.astimezone(cron.zone).strftime("%m-%d")] += 1
        for example in examples:
            if example and len(samples) < 3 and example not in samples:
                samples.append(example)

    current = reload_plan()
    current_source = plan_source(current)
    reports.require_feed(current.created_by, current_source)
    reports.validate_report_visibility(current_source, spec)
    if scope and not scope_accessible(current_source, scope.snapshot(spec)):
        raise ValueError("追踪表可见范围已变化，请重新回放。")
    lines = [
        actual,
        "按当前可见数据和规则模拟最近 7 天，假设全程启用、起始未通知。历史改值无法还原。",
        f"检查 {checks} 次，命中 {matches} 次，预计投递 {sum(by_day.values())} 次。未实际发送。",
    ]
    if by_day:
        lines.append("预计投递日期（任务时区） · " + "、".join(f"{day} × {n}" for day, n in by_day.items()))
    if samples:
        lines.append("命中示例\n" + "\n".join(f"- `{sample}`" for sample in samples))
    return "\n".join(lines)
