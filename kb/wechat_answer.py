"""Generate one WeChat answer in a disposable process with its own file table."""
import asyncio
import json
import logging
import os
import sys
from contextlib import redirect_stdout, suppress

from django.conf import settings

logger = logging.getLogger(__name__)


async def isolated_answer(thread, cfg):
    # Only the authenticated receiver handles iLink and decides whether to
    # publish. Keep message text out of argv, environment variables and files.
    turn = {k: v for k, v in cfg.items() if k != "llm"}
    payload = json.dumps([thread, turn], ensure_ascii=False).encode()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "kb.wechat_answer", cwd=settings.BASE_DIR,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        # bounded_events enforces the model deadline. Also bound startup and
        # shutdown in case a native index or a background thread stops responding.
        async with asyncio.timeout(settings.QA_TURN_TIMEOUT + 15):
            output, _ = await process.communicate(payload)
    except TimeoutError:
        logger.warning("微信问答进程超时，已停止本轮问答。")
        return None
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
    if process.returncode:
        logger.warning("微信问答进程退出，状态码 %s。", process.returncode)
        return None
    result = json.loads(output)
    if result is None:
        return None
    answer, citations = result
    if not isinstance(answer, str) or not isinstance(citations, list):
        raise ValueError("Invalid answer payload")
    return answer, citations


def main():
    # Reserve stdout for a single JSON reply. The child never reads an iLink
    # token and never sends messages, including on failure or cancellation.
    with redirect_stdout(sys.stderr):
        import django
        from django.core.serializers.json import DjangoJSONEncoder

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fos_rag.settings")
        django.setup()
        from .config import llm_settings
        from .wechat_chat import WeChatChat

        thread, cfg = json.load(sys.stdin.buffer)
        cfg["llm"] = {**llm_settings(), "wechat_chat": True}
        cfg["published_history"] = [tuple(pair) for pair in cfg["published_history"]]
        result = asyncio.run(WeChatChat()._generate(thread, cfg))
        output = json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False).encode()
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
