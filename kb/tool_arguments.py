"""Decode common model transport shapes before normal validation and authorization."""

import json
import re


def container(value):
    """Only unpack a single JSON object or array, never a scalar business identifier."""
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def unpack(arguments):
    """Merge one args/arguments wrapper without silently switching tools or sources."""
    data = container(arguments)
    if not isinstance(data, dict):
        raise ValueError("工具参数需要是 JSON 对象。")
    result = dict(data)
    for key in ("arguments", "args"):
        if key not in data:
            continue
        nested = container(result.pop(key))
        if (
            not isinstance(nested, dict)
            or {"arguments", "args", "tool"} & nested.keys()
            or any(k in result and result[k] != v for k, v in nested.items())
        ):
            raise ValueError("请将工具参数放在同一层，避免重复、冲突或多层嵌套。")
        result.update(nested)
    return result


def integer(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value.strip()):
        return int(value)
    return value


def boolean(value):
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    if type(value) is int and value in (0, 1):
        return bool(value)
    return value
