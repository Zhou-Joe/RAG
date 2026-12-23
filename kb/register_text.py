"""Validate model facts separately from compact register display text."""
from datetime import date
import re
import unicodedata

CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
# Words of a language written in Latin letters that belong together: "Co., Ltd", "PAB & TD", and the number a
# name starts with: "610-PROJECT". A word that stands alone is left for _name to judge.
LATIN = re.compile(r"(?:\d+\s*[-–]\s*)?(?:[A-Za-z]&)*[A-Za-z]{2,}[A-Za-z0-9&.'’\-/]*"
                   r"(?:[,\s]+(?:&\s+)?[A-Za-z][A-Za-z0-9&.'’\-/]*)*")
BRACKET = re.compile(r"[（(]([^（）()]*)[）)]")
EMPTY_BRACKET = re.compile(r"[（(]\s*[）)]")
SLASH = re.compile(r"[\s,，]*([／/])[\s,，]*")
SPACE = re.compile(r"\s+")
EDGE = re.compile(r"^[\s\-–—/、,，;；:：.&+]+|[\s\-–—/、,，;；:：.&+]+$")
LIST = re.compile(r"[;；|｜]")
# The end of a first clause: a sentence, or the place where a description goes on to what else the document holds.
CLAUSE = re.compile(r"[。；;\n]|，?\s*(?:另含|另附|另包括|另涉及|还包括|以及另)")
MARKS = re.compile(r"[\s_\-—–:：()（）]")
MONTHS = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}
LABEL, TEXT, LISTED, ENTRIES = 40, 300, 40, 30  # a field name, one value, values in a list, fields a project keeps
SHORT = 80  # compact display only
TECHNICAL = re.compile(r"(?i)\b(?:phase|package|rev(?:ision)?|ASTM|DIN|ISO|ANSI|ASME|JIS|GB/T)\b|[a-z]\d|\d[a-z]")
# A field that only repeats the name or the ID of the project, which the register keeps in their own columns.
OWN = {"项目名", "项目名称", "项目", "名称", "编号", "项目编号", "项目号", "项目代码", "项目id", "code", "project",
       "projectname", "projectno", "projectnumber", "projectid", "id"}


def distinct(*groups, size, cap):
    """In order of appearance, ignoring case: one document never removes what another added."""
    seen, result = set(), []
    for group in groups:
        for item in group if isinstance(group, list) else []:
            value = " ".join(str(item).split())[:size]
            if value and value.casefold() not in seen:
                seen.add(value.casefold())
                result.append(value)
    return result[:cap]


NOT_HAN = re.compile(r"[^\u3400-\u9fff\uf900-\ufaff]")
NOT_DIGIT = re.compile(r"[^0-9]")
NOT_LETTER = re.compile(r"[^a-z]")
# What makes a company another company: its parent's name with one of these behind it.
BRANCH = re.compile(r"(?:分公司|分厂|办事处|支行|分店|项目经理部|项目部)$")


def spelled(value):
    """What a value names apart from how it is written: its Chinese characters on their own, its digits on their
    own, and the letters of its Latin words on their own. "项目行政楼", "PAB（项目行政楼）" and "610 - PROJECT
    ADMINISTRATION BUILDING 项目行政楼，BACK OF HOUSE 后勤区" all name 项目行政楼."""
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    return NOT_HAN.sub("", text), NOT_DIGIT.sub("", text), NOT_LETTER.sub("", text)


def same(value, other):
    """Recognize a place with a bilingual gloss or a legal suffix, never a shared prefix alone."""
    if value.casefold() == other.casefold():
        return True
    han, digits, letters = spelled(value)
    other_han, other_digits, other_letters = spelled(other)
    if han or other_han:
        # Single letters often distinguish buildings, phases and drawing revisions.
        if not (LATIN.search(value) or LATIN.search(other)) or TECHNICAL.search(value) or TECHNICAL.search(other):
            return False
        longer, brief = (han, other_han) if len(han) >= len(other_han) else (other_han, han)
        return (len(han) >= 2 and len(other_han) >= 2 and brief in longer
                and not BRANCH.search(longer.replace(brief, "", 1))
                and not (digits and other_digits and digits != other_digits))
    if digits or other_digits:
        return False
    suffix = r"(?i)[ ,]+(?:co[., ]+)?(?:ltd|limited|inc)\.?$"
    return re.sub(suffix, "", value).casefold() == re.sub(suffix, "", other).casefold()


def shorter(value, other):
    """Whether the first of two spellings of one thing says less around what it names."""
    han, _, letters = spelled(value)
    other_han, _, other_letters = spelled(other)
    if han != other_han:
        return len(han) < len(other_han) if han or other_han else len(letters) < len(other_letters)
    return len(letters) < len(other_letters)


def joined(existing, incoming, *, aliases=True):
    """Validate incoming data separately. Never truncate or re-merge earlier entries during an append."""
    result = list(existing)
    known = {v.casefold() for v in result}
    for value in incoming:
        if value.casefold() in known:
            continue
        index = next((i for i, kept in enumerate(result) if same(value, kept)), None) if aliases else None
        if index is None:
            result.append(value)
        elif shorter(value, result[index]):
            result[index] = value
        known.add(value.casefold())
    return result


def append_values(label, existing, incoming):
    places = re.fullmatch(r"(?i)(?:项目|工程|施工)?地点|site|location", label)
    return joined(existing if isinstance(existing, list) else [existing],
                  incoming if isinstance(incoming, list) else [incoming], aliases=bool(places))


def extend_period(label, current, incoming):
    """Combine comparable project dates without inferring missing days or interpreting free text."""
    if not re.fullmatch(r"(?i)(?:项目|工程)?工期|project period|construction period", label):
        return current
    dates = [*current.split(" 至 "), incoming]
    if len({len(v) for v in dates}) != 1 or len(incoming) not in (7, 10):
        return current
    try:
        for value in dates:
            date.fromisoformat(value + "-01" if len(value) == 7 else value)
    except ValueError:
        return current
    return f"{min(dates)} 至 {max(dates)}" if min(dates) != max(dates) else current


def own_label(label):
    """True for a field that only repeats the name or the ID of the project, which have their own columns."""
    return MARKS.sub("", str(label)).casefold() in OWN


def _name(run):
    """Whether words in Latin letters name something in another language, rather than standing for a code, a
    date or a unit: a name has several words, and a month is not one of them."""
    if TECHNICAL.search(run):
        return False
    words = [word for word in re.split(r"[\s,&+]+", run) if re.search(r"[A-Za-z]", word)]
    return len([word for word in words if word.strip(".-'’").casefold() not in MONTHS]) >= 2


def _chinese(text):
    """The Chinese of a value printed in two languages: a bracket that glosses in the other language goes
    whole, then every name in that language, then what they left behind. Codes, dates and units stay."""
    while True:
        reduced = BRACKET.sub(lambda m: "" if any(_name(run) for run in LATIN.findall(m.group(1))) else m.group(0), text)
        if reduced == text:
            break
        text = reduced
    text = LATIN.sub(lambda m: " " if _name(m.group(0)) else m.group(0), text)
    text = SLASH.sub(r"\1", text)
    text = EMPTY_BRACKET.sub("", text)
    text = SPACE.sub(" ", text)
    text = re.sub(r"\s+(?=[，。；：、）（])|(?<=[（])\s+", "", text)
    return EDGE.sub("", text).strip()


def tidy(value):
    """One value as the register keeps it: the first clause, short, and Chinese alone where it was printed in
    two languages."""
    text = SPACE.sub(" ", str(value)).strip()
    if CJK.search(text) and not TECHNICAL.search(text):
        text = _chinese(text)
    text = CLAUSE.split(text, maxsplit=1)[0].strip("，,、 ") or text
    if len(text) > SHORT:
        cut = max(text.rfind("，", 0, SHORT), text.rfind(",", 0, SHORT))
        text = text[:cut].strip("，,、 ") if cut > SHORT // 2 else text[:SHORT].rstrip("，,、 ")
    return text


def stored_fields(value):
    """Keep engineering identifiers and bilingual values intact for matching and editing."""
    fields = {}
    for label, item in (value.items() if isinstance(value, dict) else []):
        label = " ".join(str(label).split())
        if not label or len(label) > LABEL or own_label(label) or len(fields) >= ENTRIES:
            continue
        if isinstance(item, list):
            if len(item) > LISTED or any(type(v) not in (str, int, float) or len(str(v)) > TEXT for v in item):
                continue
            # A pair in different scripts may represent two independent suppliers.
            # The model resolves translations while it still has the context.
            if listed := distinct(item, size=TEXT, cap=LISTED):
                fields[label] = listed
        elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
            text = " ".join(str(item).split())
            if text and len(text) <= TEXT:
                fields[label] = text
    return fields


def clean_fields(value):
    """Compact table cells only. Never persist these descriptions or use them for identity."""
    fields = {}
    for label, item in (value.items() if isinstance(value, dict) else []):
        label = " ".join(str(label).split())[:LABEL]
        if not label or own_label(label) or len(fields) >= ENTRIES:
            continue
        if isinstance(item, list):
            if listed := distinct([tidy(part) for part in item], size=TEXT, cap=LISTED):
                fields[label] = listed
        elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
            # A text that names several things one after another is a list, unless a part was cut inside a bracket.
            text = str(item)
            parts = LIST.split(text)
            if any(part.count("（") != part.count("）") for part in parts):
                parts = [text]
            values = distinct([tidy(part) for part in parts], size=TEXT, cap=LISTED)
            if len(values) > 1:
                fields[label] = values
            elif values:
                fields[label] = values[0]
    return fields
