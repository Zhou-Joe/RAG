"""What a value of the project register keeps: short, in one language, without a field that repeats the name or
the ID of the project. Pure text rules with no models, so a migration can apply them to rows already filed."""
import re

CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
# A word of a language written in Latin letters, with the words that belong to it: "Co., Ltd", "PAB & TD",
# and the number a name starts with: "610-PROJECT".
FOREIGN = re.compile(r"(?:\d+\s*[-–]\s*)?(?:[A-Za-z]&)*[A-Za-z]{2,}[A-Za-z0-9&.'’\-/]*"
                     r"(?:[,\s]+[A-Za-z][A-Za-z0-9&.'’\-/]*)*")
BRACKET = re.compile(r"[（(]([^（）()]*)[）)]")
EMPTY_BRACKET = re.compile(r"[（(]\s*[）)]")
SLASH = re.compile(r"[\s,，]*([／/])[\s,，]*")
SPACE = re.compile(r"\s+")
EDGE = re.compile(r"^[\s\-–—/、,，;；:：.&+]+|[\s\-–—/、,，;；:：.&+]+$")
LIST = re.compile(r"[;；|｜]")
# The end of a first clause: a sentence, or the place where a description goes on to what else the document holds.
CLAUSE = re.compile(r"[。；;\n]|，?\s*(?:另含|另附|另包括|另涉及|还包括|以及另)")
MARKS = re.compile(r"[\s_\-—–:：()（）]")
LABEL, TEXT, LISTED, ENTRIES = 40, 300, 40, 30  # a field name, one value, values in a list, fields a project keeps
SHORT = 80  # characters of one value: a name, a number, a date or a place, never a description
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


def own_label(label):
    """True for a field that only repeats the name or the ID of the project, which have their own columns."""
    return MARKS.sub("", str(label)).casefold() in OWN


def _chinese(text):
    """The Chinese of a value printed in two languages: a bracket that glosses in the other language goes
    whole, then every other word of that language, then what they left behind."""
    while True:
        reduced = BRACKET.sub(lambda m: "" if re.search(r"[A-Za-z]", m.group(1)) else m.group(0), text)
        if reduced == text:
            break
        text = reduced
    text = FOREIGN.sub(" ", text)
    text = SLASH.sub(r"\1", text)
    text = EMPTY_BRACKET.sub("", text)
    text = SPACE.sub(" ", text)
    text = re.sub(r"\s+(?=[，。；：、）（])|(?<=[（])\s+", "", text)
    return EDGE.sub("", text).strip()


def tidy(value):
    """One value as the register keeps it: the first clause, short, and Chinese alone where it was printed in
    two languages."""
    text = SPACE.sub(" ", str(value)).strip()
    if CJK.search(text):
        text = _chinese(text)
    text = CLAUSE.split(text, maxsplit=1)[0].strip("，,、 ") or text
    if len(text) > SHORT:
        cut = max(text.rfind("，", 0, SHORT), text.rfind(",", 0, SHORT))
        text = text[:cut].strip("，,、 ") if cut > SHORT // 2 else text[:SHORT].rstrip("，,、 ")
    return text


def clean_fields(value):
    """Labelled values the model or a manager wrote: a short text, or a list of them. Anything else is dropped,
    and so is a field that repeats the name or the ID of the project."""
    fields = {}
    for label, item in (value.items() if isinstance(value, dict) else []):
        label = " ".join(str(label).split())[:LABEL]
        if not label or own_label(label) or len(fields) >= ENTRIES:
            continue
        if isinstance(item, list):
            if listed := distinct([tidy(part) for part in item], size=TEXT, cap=LISTED):
                fields[label] = listed
        elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
            # A text that names several things one after another is a list.
            parts = [part for part in LIST.split(str(item))] if isinstance(item, str) else [item]
            values = distinct([tidy(part) for part in parts], size=TEXT, cap=LISTED)
            if len(values) > 1:
                fields[label] = values
            elif values:
                fields[label] = values[0]
    return fields
