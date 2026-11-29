"""识别用户希望 EnGenie 如何称呼自己。名字保留输入的大小写和拼写。"""
from __future__ import annotations

import hashlib
import re


ADDRESS_KEY = hashlib.sha256(b"preference:form-of-address").hexdigest()
_FUTURE = r"(?:以后|今后|往后|从今以后|从现在(?:起|开始))[\s，,]*"
_ADDRESS = re.compile(
    rf"^(?:(?:{_FUTURE})?(?:请你|请|你可以|麻烦你|我希望你|我想让你|你)?(?:{_FUTURE})?"
    r"(?:就|都|直接|改|统一)?(?:叫我|喊我|称呼我(?:为)?|称我为)|"
    rf"(?:{_FUTURE})?(?:我的昵称|我希望的称呼|我的首选称呼)(?:是|改为|改成)|"
    r"(?:请)?(?:把|将)我的(?:称呼|昵称)(?:改成|改为)|"
    r"(?:from now on[\s,]+)?(?:please\s+|you can\s+|(?:i'd|i’d|i would) like you to\s+)?"
    r"(?:call me|address me as)\s+|(?:my preferred name is|my nickname is|i prefer to be called)\s+)"
    r"\s*[：:]?\s*(?P<value>.*)$", re.I,
)
_STOP_ADDRESS = re.compile(rf"^(?:{_FUTURE})?(?:请)?(?:不要|别)(?:再)?(?:叫我|喊我|称呼我为?)\s*(.+?)了?$|"
                           r"^(?:please\s+)?(?:stop calling me|don['’]t call me)\s+(.+)$", re.I)
_TEMPORARY = re.compile(r"这次|这一次|这轮|这段对话|这场对话|临时|暂时|只限|仅限|(?:先|今天)叫我|"
                        r"for (?:now|today|this (?:chat|conversation))|just this (?:once|time)|temporarily", re.I)
_OPT_OUT = re.compile(r"(?:别|不用|不要|不必|不需要)(?:把.{0,24})?(?:记住|记下|记[入进到]|记[了。！!，, ]|记$|记录|存|保存|写[入进])|"
                      r"\b(?:do not|don['’]t) (?:remember|save|store|memorize)\b", re.I)
_NOT_A_NAME = re.compile(r"^(?:什么|啥|怎么|的|去|来(?:一|帮|开会)|帮(?:你|我|忙)|参加|过来|起床|开会|接电话|"
                         r"回来|一起来|一下|一声|负责|检查|修理|修设备|吃饭|跟进|注意|做[点个]|"
                         r"(?:later|tomorrow|tonight|back|at|on|if|when|after|before|once|every|whenever|to)\b|"
                         r"(?:a|an) (?:taxi|cab|ambulance)\b)|(?:的时候|之前|之后|怎么办)$", re.I)
_QUOTES = {'「': '」', '『': '』', '“': '”', '‘': '’', '"': '"', "'": "'"}


def declines_storage(message: str) -> bool:
    return bool(_OPT_OUT.search(message))


def _name(raw: str) -> str:
    value = raw.strip().rstrip("。.!！").strip()
    value = re.sub(r"(?:就好(?:了)?|就行(?:了)?|就可以了|吧|[, ]+from now on)$", "", value, flags=re.I).strip()
    if not value or any(c in value for c in "\r\n<>") or not any(c.isalnum() for c in value):
        return ""
    if value[0] in _QUOTES:
        if value[-1] != _QUOTES[value[0]] or len(value) < 3:
            return ""
        value = value[1:-1].strip()
    elif _NOT_A_NAME.search(value) or re.search(r"[,，；;：:。！？?!「」『』“”]|(?:吗|呢)$", value):
        return ""
    return value if len(value) <= 100 else ""


def preferred_name(text: str) -> str | None:
    """None 表示普通聊天，空字符串表示叫人的动作或不完整的称呼请求。"""
    match = _ADDRESS.fullmatch(text.strip())
    if not match:
        return None
    if declines_storage(text) or _TEMPORARY.search(text):
        return ""
    return _name(match["value"])


def withdrawn_name(text: str) -> str:
    if declines_storage(text) or _TEMPORARY.search(text):
        return ""
    match = _STOP_ADDRESS.fullmatch(text.strip().rstrip("。.!！"))
    return _name(match[1] or match[2]) if match else ""
