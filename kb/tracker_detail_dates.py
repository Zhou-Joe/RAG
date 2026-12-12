"""Choose the parent business date shared by all items in a tracker detail field."""
import re
import unicodedata


# Only match clear event dates. A generic *日期 or *Date suffix would also
# match birthdays, deadlines, future appointments and expiry dates.
_DATE_NAMES = (
    r"(?:本次|实际)?(?:体检|检查|检验|检测|就诊|测量|业务|交易|发生|巡检|监测|采样|签订|订单|运营|观测)(?:日期|日|时间)"
    r"|(?:exam(?:ination)?|healthcheck(?:up)?|checkup|visit|test|inspection|measurement|sample|"
    r"business|event|transaction|order|trading)date"
    r"|dateof(?:exam(?:ination)?|visit|test|inspection|measurement|service)",
    r"日期|年月日|日期时间|统计日期|记录日期|date|day|datetime|recorddate",
    r"(?:报告|出具|单据|开具|采集)(?:日期|日|时间)|(?:report|document|invoice|collection)date|dateofreport",
)


def _rank(label):
    name = unicodedata.normalize("NFKC", label).casefold()
    name = re.sub(r"\s*\(\s*yyyy[-/.]?mm[-/.]?dd\s*\)\s*$", "", name)
    name = re.sub(r"[\s_-]+", "", name)
    for rank, pattern in enumerate(_DATE_NAMES):
        if re.fullmatch(pattern, name):
            return rank
    return len(_DATE_NAMES)


def default_date_field(fields, subtable_labels, previous=""):
    """Keep a valid explicit choice, otherwise prefer the event date over the report date.

    An empty result tells the existing query layer to use the parent record time.
    Preserve field order to break ties without depending on the order of uploads.
    """
    excluded = set(subtable_labels)
    parents = [f["label"] for f in fields if f["label"] not in excluded
               and f.get("type") != "subtable" and not f.get("spreadsheet")]
    if previous and previous in parents:
        return previous
    rank, best = len(_DATE_NAMES), ""
    for label in parents:
        if (candidate := _rank(label)) < rank:
            rank, best = candidate, label
    return best
