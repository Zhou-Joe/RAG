"""Resolve collection timing separately from report delivery schedules."""

import re

from django.utils import timezone

from .feed_cron import CronSchedule


_HOURS = {
    word: hour
    for hour, word in enumerate(
        "零 一 二 三 四 五 六 七 八 九 十 十一 十二 十三 十四 十五 十六 十七 十八 十九 二十 二十一 二十二 二十三".split()
    )
}
_HOURS["两"] = 2
_CLOCK = re.compile(
    r"(?P<frequency>每天|每日|每个?工作日|每早|每晚|daily|every day|weekdays?)\s*(?:at\s*)?"
    r"(?P<period>早上|上午|下午|晚上|早晨|中午|凌晨)?\s*"
    r"(?P<hour>[0-9]{1,2}|[一二三四五六七八九十零两]{1,3})\s*"
    r"(?:(?:点|时)\s*(?P<cn>半|[0-9]{1,2}分?)?|[:：](?P<minute>[0-9]{2})|(?=[ap]m\b))\s*"
    r"(?P<ampm>[ap]m\b)?",
    re.I,
)


def _clock_cron(text):
    """Only fill in an unambiguous daily/weekday clock. Leave other rules to the model."""
    matches = list(_CLOCK.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    # Avoid turning a report delivery time, a negated instruction or a time
    # range into a new collection schedule.
    if re.search(r"不要|取消|不再|改掉|instead of|cancel", text, re.I) or re.match(
        r"\s*(?:到|至|[-~、]|和|及|或|[零一二三四五六七八九十]+分|发送|投递|推送|发给|send|deliver)",
        text[match.end() :],
        re.I,
    ):
        return None
    hour = match["hour"]
    hour = int(hour) if hour.isdecimal() else _HOURS.get(hour, -1)
    minute = match["cn"] or match["minute"] or "0"
    minute = 30 if minute == "半" else int(minute.rstrip("分"))
    period = (match["ampm"] or match["period"] or "").lower()
    frequency = match["frequency"].lower()
    if not 0 <= hour < 24 or not 0 <= minute < 60:
        return None
    if period in ("pm", "下午", "晚上", "中午") or frequency == "每晚":
        if hour < 12:
            hour += 12
    elif period in ("am", "凌晨") and hour == 12:
        hour = 0
    days = "1-5" if "工作日" in frequency or frequency.startswith("weekday") else "*"
    return f"{minute} {hour} * * {days}"


def collection_schedule(spec, requirement, previous, feed):
    """Omitted fields keep the live feed schedule, or the last draft before activation."""
    result = dict(spec)
    if not result.get("cron"):
        cron = _clock_cron(requirement)
        if not cron and re.search(
            r"每(?:天|日|周|月|晚|早|个?工作日|隔)|\b(?:daily|weekly|monthly|every day)\b", requirement, re.I
        ):
            raise ValueError("请按用户已指定的采集频率补齐 spec.cron（五字段），不要使用报告投递时间。")
        result["cron"] = cron or getattr(feed, "cron", None) or previous.get("cron") or "0 * * * *"
    result.setdefault(
        "timezone", getattr(feed, "timezone", None) or previous.get("timezone") or "Asia/Shanghai"
    )
    return result


def schedule_preview(spec):
    schedule = CronSchedule(spec["cron"], spec["timezone"])
    return {
        "cron": spec["cron"],
        "timezone": spec["timezone"],
        "next_run_at": schedule.next_after(timezone.now()).astimezone(schedule.zone).isoformat(),
    }
