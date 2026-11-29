from __future__ import annotations

"""从用户自己的话中识别简称与全称。省略的名称由同一会话的明确主题补全。"""
import re
import unicodedata
from dataclasses import dataclass, replace


def _clean(value: str) -> str:
    return value.strip().strip("。.!！?？").strip().strip("‘’“”\"'「」『』《》\x60").strip()


def same_name(a: str, b: str) -> bool:
    def normalized(value: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", _clean(value)).casefold().split())
    return bool(a and b) and normalized(a) == normalized(b)


_NAME = r"[^，,；;。！？?!：:\n]{1,100}?"
_SHORT = rf"(?P<short>{_NAME})"
_FULL = rf"(?P<full>{_NAME})"
_LABEL = r"(?:简称|缩写|别名|内部叫法|班组叫法)"
_MEANS = r"(?:指的是|是指|改指|指代|代表的是|代表|指(?!向|着|望|出|南|标|令|导|定|明|示|挥|引|数|纹|针))"
_CORRECT = re.compile(r"^(?:(?:不对|不是的|说错了|说反了|搞错了|你(?:说错|理解错|搞错)了|纠正(?:一下)?|更正(?:一下)?|"
                      r"准确地说|其实|actually\b|correction\b|no\b|that's incorrect\b|that’s incorrect\b)[\s,，:：。.!！]*)+", re.I)
_PERSONAL = re.compile(r"^(?:(?:以后|今后|从现在起)[，,\s]*)?(?:我们(?:班组?|团队|部门|组|这边|这里)?(?:里|内部)?说的|我(?:们)?说的|我说|"
                       r"when I say\s+)", re.I)
_NONLITERAL = re.compile(
    r"不要(?:记|存|保存)|别(?:记|存|保存)|不用(?:记|存|保存)|仅(?:在|限|用于)这次|只在(?:这次|本次|这段)|"
    r"这次(?:先|暂)|(?:仅限|只用于)(?:本轮|本次)|临时|暂时|假设|假如|如果|举例|比如|例如|(?:文件|手册|文档|资料|表格|工单)(?:上|里|中|写|说)|"
    r"可能是|也许|似乎|好像|据说|有人说|(?:请|帮我)(?:把.{0,30})?(?:翻译|改写)|"
    r"\b(?:for example|suppose|hypothetically|temporarily|maybe|might mean|only (?:this time|for now)|"
    r"just (?:this once|for this)|do(?:n't|n’t| not) (?:save|remember)|the (?:manual|document) says|translate)\b", re.I)
_ASKING = re.compile(r"是不是|可不可以|能不能|请问|我想知道|(?:吧|吗|么|呢)[。！!]?$|\b(?:can you|could you|does .+ mean)\b", re.I)
_PRONOUN = re.compile(r"(?:它|这个|那个|这台|那台|这种|那种|该|这条|刚才说的)(?:设备|机器|设施|机组|简称|缩写|别名)?|"
                      r"我|我们|设备|机器|简称|缩写|别名|它的全称|it|this|that|its|(?:this|that|the) (?:ride|device|name|nickname)", re.I)
_MULTIPLE = re.compile(r"、|分别|它们|两台|两个|或者|以及|(?<=\w)和(?=\w)|\b(?:and|or|respectively)\b", re.I)
_CLAUSE = re.compile(r"^(?:你说|请|帮我|你知道|谁|什么|怎么|哪个|哪些|哪台|what\b|which\b|how\b|why\b)|"
                     r"叫什么|是多少|指什么|什么(?:意思|设备)|[【】\n]|\x60\x60\x60", re.I)


@dataclass(frozen=True)
class AliasChange:
    short: str = ""
    full: str = ""
    rejected: str = ""
    value: str = ""            # “不对，是二号车”，尚未确定改的是哪一侧。
    naming_short: bool = False
    replaces_short: bool = False
    needs_topic: bool = False  # “X不是A，是B”也可以是普通事实纠正。

    def note(self) -> str:
        if re.search(r"[\u3400-\u9fff]", self.short + self.full):
            return f"{self.short}指{self.full}"
        return f"{self.short} means {self.full}"


# 标志为真表示后面的对比或排除针对简称。
_DEFINITIONS = [
    (rf"(?:我们(?:班组?|团队|部门|组|这儿|这里|这边)?(?:内部|平时|一般|通常)?|我)?(?:把|将|管){_FULL}(?:简称(?:为)?|称(?:作|为)|叫(?:作|做)?){_SHORT}", True),
    (rf"(?:请?(?:把|将))?{_FULL}的?{_LABEL}\s*(?:应该是|应为|更正为|改成|改为|是|为|叫做|叫|[:：])?\s*{_SHORT}", True),
    (rf"{_SHORT}\s*(?:是|就是)\s*{_FULL}的{_LABEL}", False),
    (rf"{_SHORT}的?全称(?:应该是|是|为|叫作)\s*{_FULL}", False),
    (rf"{_SHORT}\s*在我们(?:这里|这边|这儿|园区|班组|现场)\s*(?:是指|指的是|代表|是){_FULL}", False),
    (rf"{_SHORT}\s*(?:这个简称|这个缩写)?(?:现在|其实)?{_MEANS}\s*{_FULL}", False),
    (rf"(?:the\s+)?(?:abbreviation|short name|nickname) for\s+{_FULL}\s+is\s+{_SHORT}", True),
    (rf"{_FULL}\s+is (?:abbreviated|shortened) (?:as|to)\s+{_SHORT}", True),
    (rf"we call\s+{_FULL}\s+[\"“‘'](?P<short>[^\"”’'\n]+)[\"”’']", True),
    (rf"{_SHORT}(?:,?\s+I mean|\s+(?:means|refers to|stands for|is short for))\s+{_FULL}", False),
]
_DEFINITIONS = [(re.compile(pattern, re.I), naming_short) for pattern, naming_short in _DEFINITIONS]


def definition(text: str) -> AliasChange | None:
    """识别两端俱全的一句简称定义，也能读取旧版保存的自由文本。"""
    text = text.strip().rstrip("。.!！").strip()
    if len(text) > 320:
        return None
    text, personal = _PERSONAL.subn("", text, count=1)
    for pattern, naming_short in _DEFINITIONS:
        if match := pattern.fullmatch(text):
            break
    else:
        if not personal or not (match := re.fullmatch(rf"{_SHORT}(?:就是|是){_FULL}", text)):
            return None
        naming_short = False
    short, full = _clean(match["short"]), _clean(match["full"])
    if short and full and not (_CLAUSE.search(short) or _CLAUSE.search(full)):
        return AliasChange(short, full, naming_short=naming_short)
    return None


_NEGATIVE_FIRST = re.compile(rf"^(?P<subject>.*?)(?P<neg>并不是|不是|并非|不叫做|不叫)\s*(?P<old>{_NAME})\s*[，,]?\s*"
                             rf"(?:而是|而?应该叫|而?应该是|正确的是|是|叫)\s*(?P<new>{_NAME})$", re.I)
_NEGATIVE_LAST = re.compile(rf"^(?P<yes>.+?)(?:\s*[，,]\s*(?:不是|而不是|不叫|not\b)|\s*而不是)\s*(?P<old>{_NAME})$", re.I)
_RENAME = re.compile(rf"^(?:请?(?:把|将))?{_FULL}的?{_LABEL}(?:由|从)(?P<old>{_NAME})(?:改成|改为|更正为){_SHORT}$")
_MISTAKEN_NAME = re.compile(rf"^(?:你(?:刚才|上轮)?[用给说写]的)?(?P<device>[^，,。！？?!]{{0,100}}?)的?{_LABEL}"
                            rf"(?:你(?:刚才)?)?(?:[写说记搞用]错了|错了|不对|有误)[，,：:]\s*"
                            rf"(?:正确的?(?:简称)?(?:是|叫)|应该(?:是|叫)|应为|是|叫)\s*{_SHORT}$")
_SHORT_SUBJECT = re.compile(rf"(?:的?{_LABEL})$")
_MEANING_SUBJECT = re.compile(r"(?:指的|指|代表的|代表)$")
_VALUE = re.compile(rf"^(?P<kind>指的是|是指|这个简称指的是|简称(?:应该)?是|应该叫|叫作|"
                    rf"应该是|是|it means\s+|it stands for\s+|it(?:'s|’s| is) called\s+|"
                    rf"it(?:'s|’s| is)\s+)(?P<new>{_NAME})$", re.I)


def discussion_only(text: str) -> bool:
    return bool(_NONLITERAL.search(text) or _ASKING.search(text))


def parse_alias_change(text: str) -> AliasChange | None:
    """只接受陈述或纠正，拒绝猜测、临时用法和引用中的示例。"""
    if len(text) > 320 or discussion_only(text) or re.search(r"[?？]|(?:吗|么|呢)[。！!]?$", text):
        return None
    sentence = text.strip().rstrip("。.!！").strip()
    correction = _CORRECT.match(sentence)
    if correction:
        sentence = sentence[correction.end():].strip()
    sentence = re.sub(r"^在我们(?:这里|这边|这儿|园区|班组|现场)[，,]\s*", "", sentence)
    sentence = re.sub(r"[，,。]\s*(?:以后(?:都|就)?(?:这么叫|用这个简称|按这个叫法)|之前说错了)$", "", sentence)
    rejected = ""
    if match := _NEGATIVE_LAST.fullmatch(sentence):
        sentence, rejected = match["yes"].strip(), _clean(match["old"])
    if match := _MISTAKEN_NAME.fullmatch(sentence):
        change = AliasChange(_clean(match["short"]), _clean(match["device"]), naming_short=True, replaces_short=True)
    elif match := _RENAME.fullmatch(sentence):
        change = AliasChange(_clean(match["short"]), _clean(match["full"]), naming_short=True)
        rejected = _clean(match["old"])
    elif match := _NEGATIVE_FIRST.fullmatch(sentence):
        subject, rejected, new = match["subject"].strip(), _clean(match["old"]), _clean(match["new"])
        if _SHORT_SUBJECT.search(subject) or match["neg"].startswith("不叫"):
            change = AliasChange(short=new, full=_clean(_SHORT_SUBJECT.sub("", subject)), naming_short=True)
        elif _MEANING_SUBJECT.search(subject) or _PERSONAL.match(subject):
            change = AliasChange(short=_clean(_MEANING_SUBJECT.sub("", _PERSONAL.sub("", subject))), full=new)
        elif subject:
            change = AliasChange(short=_clean(subject), full=new, needs_topic=True)
        else:
            change = AliasChange(value=new, needs_topic=True)
    elif binding := definition(sentence):
        change = binding
    elif match := _VALUE.fullmatch(sentence):
        kind, new = match["kind"].lower(), _clean(match["new"])
        if kind.startswith("简称") or kind in ("应该叫", "叫作") or "called" in kind:
            change = AliasChange(short=new, naming_short=True)
        elif "指" in kind or "means" in kind or "stands for" in kind:
            change = AliasChange(full=new)
        elif correction or rejected:
            change = AliasChange(value=new, needs_topic=True)
        else:
            return None
    elif correction and (match := re.fullmatch(rf"{_FULL}(?:应该叫|我们叫|应该简称为?){_SHORT}", sentence)):
        change = AliasChange(_clean(match["short"]), _clean(match["full"]), naming_short=True)
    elif correction and (match := re.fullmatch(rf"{_SHORT}(?:应该是|其实是|是){_FULL}", sentence)):
        change = AliasChange(_clean(match["short"]), _clean(match["full"]), needs_topic=True)
    else:
        return None
    short = "" if _PRONOUN.fullmatch(change.short) else change.short
    full = "" if _PRONOUN.fullmatch(change.full) else change.full
    if not any((short, full, change.value)) or any(_CLAUSE.search(name) or _MULTIPLE.search(name)
                                                   for name in (short, full, change.value, rejected)):
        return None
    implicit = not (short and full) and not re.search(_LABEL + r"|全称|应该叫|nickname|abbreviation|short name", text, re.I)
    renaming = change.naming_short and (correction is not None or bool(re.search(r"改成|改为|更正为|应该叫|简称应该是", text)))
    return replace(change, short=short, full=full, rejected=rejected,
                   replaces_short=change.replaces_short or renaming, needs_topic=change.needs_topic or implicit)


_QUESTIONS = [
    (rf"(?:请问)?{_FULL}的?{_LABEL}(?:是什么|叫(?:什么|啥)|怎么(?:写|说)|是哪个)", "full"),
    (rf"what(?:'s|’s| is) (?:the )?(?:abbreviation|short name|nickname) for\s+{_FULL}", "full"),
    (rf"(?:请问|我说的)?{_SHORT}(?:这个(?:简称|缩写))?(?:到底|具体|现在)?(?:指的?是?|是指|代表)(?:哪|什么).*", "short"),
    (rf"{_SHORT}是(?:哪(?:个|台|辆|种)(?:设备|设施|机组|泵|车|站台)|什么(?:设备|的简称))", "short"),
    (rf"{_SHORT}(?:这个简称|这个缩写)?是什么意思", "short"),
    (rf"{_SHORT}的?全称(?:是什么|叫什么)", "short"),
    (rf"what does\s+{_SHORT}\s+(?:mean|stand for|refer to)", "short"),
]


def conversation_topic(user_text: str) -> AliasChange | None:
    """从上一条用户原话确定唯一简称或设备，避免把助手猜的名称写入记忆。"""
    text = user_text.strip().rstrip("。.!！?？").strip()
    if _MULTIPLE.search(text) or _NONLITERAL.search(text):
        return None
    text = re.sub(r"^(?:(?:按|根据|按照)[^，,。？?]{1,36}[，,]\s*|(?:再问一下|请问|我想确认一下)[，,\s]*)", "", text)
    # 先匹配完整的“设备的简称是什么”，避免误读为“设备的简称”是一个简称。
    for pattern, field in _QUESTIONS:
        if match := re.fullmatch(pattern, text, re.I):
            name = _clean(match[field])
            if not (_PRONOUN.fullmatch(name) or _CLAUSE.search(name)):
                return AliasChange(**{field: name})
    if "?" in user_text or "？" in user_text:
        return None
    text = re.sub(r"^(?:请?记住[\s:：，,]*|(?:please )?remember (?:that )?)", "", text, flags=re.I)
    binding = parse_alias_change(text)
    return binding if binding and binding.short and binding.full and not binding.needs_topic else None


def discussed_name(user_text: str, answer: str, change: AliasChange) -> AliasChange | None:
    """助手提过的对应关系只能定位用户亲自提及的名称，不能提供要写入的新名称。"""
    if not user_text or not answer or _MULTIPLE.search(user_text) or _NONLITERAL.search(user_text):
        return None
    clauses = [part.strip(" -*\t") for part in re.split(r"[。！？\n，,：:]|(?<=\.)\s+", answer.replace("**", "")) if part.strip()]
    topics = set()
    for clause in clauses:
        binding = definition(clause)
        if not binding:
            continue
        for field, other in (("short", "full"), ("full", "short")):
            name, opposite = getattr(binding, field), getattr(binding, other)
            literal = re.escape(name)
            if name.isascii():
                literal = r"(?<![\w-])" + literal + r"(?![\w-])"
            if not (match := re.search(literal, user_text, re.I)):
                continue
            if change.rejected and not same_name(change.rejected, opposite):
                continue
            if change.value and not change.rejected and len(clauses) != 1:
                continue
            topics.add(AliasChange(**{field: match[0]}))
    return topics.pop() if len(topics) == 1 else None


def complete_change(change: AliasChange, topic: AliasChange | None) -> AliasChange | None:
    """按用户已确定的主题补齐缺失的一侧，不能唯一确定时交回聊天。"""
    if change.short and change.full:
        if change.needs_topic and (not topic or not same_name(change.short, topic.short)):
            return None
        return change
    if not topic:
        return None
    if change.value:
        if topic.short and (not topic.full or same_name(topic.full, change.rejected) or not change.rejected and not topic.naming_short):
            return replace(change, short=topic.short, full=change.value)
        if topic.full and (not topic.short or same_name(topic.short, change.rejected) or not change.rejected and topic.naming_short):
            return replace(change, short=change.value, full=topic.full, rejected=change.rejected or topic.short,
                           naming_short=True, replaces_short=True)
        return None
    short, full = change.short or topic.short, change.full or topic.full
    if short and full:
        old = change.rejected or (topic.short if change.naming_short and not same_name(short, topic.short) else "")
        return replace(change, short=short, full=full, rejected=old)
    return None
