"""Personal WeChat text adapter. Only the authenticated iLink receiver supplies messages."""
import re

from asgiref.sync import sync_to_async

from . import personal_services
from .search_coverage import track_coverage
from .wechat_answer import isolated_answer
from .wechat_connection import active_connections
from .wechat_mail import original_reply
from .teams_chat import GREETING, Question, TextChat, _uuid, access_scope

HELP = ("直接发送文字即可提问，也可以用「Hi EnGenie」开头。发送 /new 开始新对话，发送 /help 查看帮助。"
        "\n也可以说「每周五下午五点用 Digest 汇总本周 Outlook 邮件发给我」「库存低于 100 时通知我」"
        "或「列出我的投递任务」，然后按任务编号修改、暂停或恢复。")


class WeChatQuestion(Question):
    channel = "wechat"

    def binding(self):
        # Peer ids are specific to iLink. Display names and Teams identities are never considered.
        session_key, peer_id = self.identity
        return active_connections().filter(session_key=session_key, peer_id=peer_id).exclude(bot_id="")

    def scope(self):
        if self.group:
            return None
        link = self.binding().select_related("user").only("user", "bot_id", "linked_at").first()
        return access_scope(link, revision=link.bot_id, allow_new_mail=True) if link else None

    def llm_options(self):
        return {"wechat_chat": True}


class WeChatChat(TextChat):
    """One private conversation per verified personal binding. Rebinding creates a new session."""

    async def __call__(self, session_key, sender_id, message_id, text):
        session = _uuid(session_key)
        if not session or not isinstance(sender_id, str) or not sender_id.strip():
            return None
        if type(message_id) not in (int, str) or not str(message_id).strip():
            return None
        if not isinstance(text, str) or not text.strip():
            return None
        body = GREETING.sub("", text.strip(), count=1).strip()
        return await self._dispatch(WeChatQuestion((session, sender_id), sender_id, str(message_id), False, body))

    async def _handle(self, q, thread):
        # Verify before local commands as well as rechecking access in _prepare and _publishable.
        if not await q.binding().aexists():
            self.history.pop(thread, None)
            return None
        if not q.text or q.text.lower() == "/help" or re.match(r"^/?link(?:\s|$)", q.text, re.I):
            return HELP
        return await self._ask(q, thread)

    async def _generate(self, thread, cfg):
        original = await sync_to_async(original_reply)(cfg)
        if original is not None:
            return original
        # The background worker does not pass through the website's personal service middleware.
        routes = await sync_to_async(personal_services.load_routes)(cfg["user_id"])
        with personal_services.use_routes(routes), track_coverage() as coverage:
            result = await super()._generate(thread, cfg)
        if coverage.gaps:
            # A normal-looking answer based on a failed search can misreport
            # missing evidence as a negative finding. Discard it and its sources.
            count = len({slug for _, slug in coverage.gaps})
            lanes = "、".join(sorted({lane for lane, _ in coverage.gaps}))
            return (f"本轮有 {count} 个知识库的{lanes}检索未完成。为避免遗漏，暂不下结论，请稍后重试。", [])
        if result:
            original = await sync_to_async(original_reply)(cfg, result)
            if original is not None:
                return original
        if result and coverage.limits:
            answer, citations = result
            stages = "、".join(sorted(coverage.limits))
            return f"本轮有部分{stages}内容被截断，以下回答仅基于已读资料，可能有遗漏。\n\n" + answer, citations
        return result


class ReceiverChat(WeChatChat):
    """Keep history, concurrency control and authorization checks in the receiver."""

    async def _generate(self, thread, cfg):
        return await isolated_answer(thread, cfg)
