"""Separate an explicit allocation failure from cache planning and transient transport errors."""
import errno
import re

MEMORY_ERROR = "内存不足，已停止自动重试。"
_MEMORY = re.compile(
    r"out[ _-]*of[ _-]*(?:(?:device|host|gpu)[ _-]*)?memory|(?<![a-z])oom(?:killed|_kill)?(?![a-z])|"
    r"(?:insufficient|not enough) (?:free |available )?(?:(?:gpu|device|host|system|video) )?(?:memory|vram|ram)\b|"
    r"(?:cannot|could not|failed to|unable to) allocate (?:[a-z-]+ )?(?:memory|vram)\b|"
    r"(?:cannot|could not|failed to|unable to) allocate [\d.,]+\s*(?:[kmgt]i?b|bytes)\b|"
    r"(?:cuda|hip|cublas|cudnn)[_ ](?:error[_ ]|status[_ ])?(?:memory[_ ]allocation|alloc[_ ]failed)|"
    r"(?:显存|内存)(?:不足|耗尽|分配失败)|无法分配(?:显存|内存)", re.I)


def memory_failure(error):
    """Also handle providers which put a machine-readable error code only in the response body."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, MemoryError) or getattr(error, "errno", None) == errno.ENOMEM or _MEMORY.search(str(error)):
            return True
        body = getattr(error, "body", None)
        if isinstance(body, dict):
            detail = body.get("error", body)
            if isinstance(detail, dict) and any(_MEMORY.search(str(detail.get(k, ""))) for k in ("code", "type", "message")):
                return True
        error = getattr(error, "__cause__", None)
    return False
