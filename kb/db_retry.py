"""SQLite 写锁竞争的有限重试。

WAL 允许读写并发，但**写者只有一个**：上传高峰期入库 worker 正在批量写
status/分块/溯源，管理操作（上传、重命名、删除）可能等满 busy timeout 后抛
OperationalError「database is locked」，用户端表现为批次里"有几个文件失败"。
这类失败是瞬时的——重试就能过去，不该让整个请求变成 500。
"""
from __future__ import annotations

import functools
import logging
import random
import time

from django.db import OperationalError

logger = logging.getLogger(__name__)

BUSY_MESSAGE = '系统正忙（数据库写入排队中），请稍几秒后重新上传这个文件。'


def is_lock_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return 'database is locked' in text or 'database table is locked' in text or 'database is busy' in text


def retry_on_db_lock(attempts: int = 4, base_delay: float = 0.5, message: str = BUSY_MESSAGE):
    """重试被写锁挡住的调用；耗尽后转成 ValueError。

    刻意转成 ValueError：上传/重命名等视图已经 `except ValueError`，
    这样最坏情况是一句可读的中文提示，而不是 Django 调试页 500。
    非锁类 OperationalError（如约束错误）原样抛出，不吞、不重试。
    """
    def decorator(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            for attempt in range(attempts):
                try:
                    return fn(*args, **kwargs)
                except OperationalError as exc:
                    if not is_lock_error(exc):
                        raise
                    if attempt == attempts - 1:
                        logger.error("数据库写锁重试 %d 次仍失败：%s", attempts, fn.__qualname__)
                        raise ValueError(message) from exc
                    delay = base_delay * (2 ** attempt) * (1 + random.random() * 0.3)
                    logger.warning("数据库写锁冲突（%s 第 %d/%d 次，%.1fs 后重试）",
                                   fn.__qualname__, attempt + 1, attempts, delay)
                    time.sleep(delay)
        return wrapped
    return decorator
