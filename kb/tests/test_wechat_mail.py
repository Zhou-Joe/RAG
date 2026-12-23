"""The file, not a generated draft, supplies the text of a WeChat mail original."""
import tempfile
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import WeChatConnection
from kb.models import Document, KnowledgeBase, SharePointFile, SharePointSource, SiteConfig
from kb.publication import digest, visible_citations
from kb.tests.test_outlook_messages import files
from kb.wechat_chat import WeChatChat
from kb.wechat_mail import UNCONFIRMED, original_reply


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False)
class WeChatMailTests(TransactionTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=root))
        self.user = get_user_model().objects.create_user("mail-owner")
        SiteConfig.objects.create(wechat_enabled=True)
        self.link = WeChatConnection.objects.create(user=self.user, state="connected", linked_at=timezone.now(),
                                                    bot_id="bot", peer_id="test-peer")
        self.box = KnowledgeBase.objects.create(slug="mail", name="mail", is_folder=True,
                                                created_by=self.user, visibility="individual")
        self.source = SharePointSource.objects.create(kb=self.box, provider="outlook")
        self.body = "Thank you.\r\nI am away until Monday.\r\n```\r\nEnd of message."
        self.item, self.ref = self.add_mail("first", self.body)
        self.cfg = {"question": "给我第 1 封邮件的完整内容", "user_id": self.user.pk,
                    "allowed_kb_slugs": ["mail", "first", "second"]}
        self.draft = "第 1 封（自动答复）完整内容：\n收件人：Imaginary\n正文：Contact a fictional manager."

    def add_mail(self, slug, body, **kwargs):
        email = files("body", body=body, isHtml=False, subject="Subject_01 [Status]", **kwargs)[0]
        kb = KnowledgeBase.objects.create(parent=self.box, slug=slug, name=slug)
        raw = email.content()
        doc = Document.objects.create(kb=kb, original_name=email.name, file_type="txt", status="completed",
                                      md_content=raw.decode().replace("\r\n", "\n"), file=ContentFile(raw, name=email.name))
        item = SharePointFile.objects.create(source=self.source, current=doc, remote_id=slug, current_version=email.version)
        return item, {"doc_id": str(doc.pk), "source": doc.original_name, "kb_slug": slug, "citation_number": 1,
                      "document_digest": digest(doc.md_content)}

    async def test_real_chat_replaces_fabricated_body_and_reuses_verified_number_without_model(self):
        chat = WeChatChat()
        prior = ("找到一封 [1]", [self.ref])
        with patch("kb.teams_chat._answer", new_callable=AsyncMock, side_effect=[prior, (self.draft, [self.ref])]) as model:
            await chat(self.link.session_key, self.link.peer_id, 1, "今天的邮件")
            exact = await chat(self.link.session_key, self.link.peer_id, 2, "第一封原文")
            self.assertEqual(model.await_count, 1)
            via_draft = await chat(self.link.session_key, self.link.peer_id, 3, "自动答复说什么？")
        self.assertEqual(model.await_count, 2)
        self.assertEqual(exact, via_draft)
        self.assertIn(self.body.replace("\r\n", "\n"), exact)
        self.assertIn("Subject_01 [Status]", exact)
        self.assertNotIn("Imaginary", exact)
        self.assertNotIn("fictional", repr(chat.history))
        self.assertNotIn("收件人", exact)

    def test_unknown_or_ambiguous_source_cannot_be_replaced_with_a_draft(self):
        _, other = self.add_mail("second", "Second")
        other["citation_number"] = 2
        for refs in ([], [self.ref, other], [{**self.ref, "document_digest": "invalid"}],
                     [{**self.ref, "source": "forged"}], [{**self.ref, "record_excerpt": "restricted"}]):
            self.assertEqual(original_reply(self.cfg, (self.draft, refs)), (UNCONFIRMED, []))
        prior = dict(self.cfg, previous_sources=[self.ref, other])
        self.assertIn("Second", original_reply(dict(prior, question="第2封邮件正文"))[0])
        self.assertEqual(original_reply(dict(prior, question="第3封邮件正文")), (UNCONFIRMED, []))
        self.assertEqual(original_reply(dict(prior, question="这封邮件全文")), (UNCONFIRMED, []))

    def test_display_order_is_distinct_from_citation_numbers(self):
        _, second = self.add_mail("second", "Second mail")
        second["citation_number"] = 2
        cfg = dict(self.cfg, previous_sources=[self.ref, second],
                   published_history=[("ai", "1. Newest [2]\n2. Earlier [1]\n\n[1] first\n[2] second")])
        self.assertIn("Second mail", original_reply(cfg)[0])
        self.assertIn("until Monday", original_reply(dict(cfg, question="给我 [1] 的原文"))[0])
        cfg["published_history"] = [("ai", "1. Combined [1][2]")]
        self.assertEqual(original_reply(cfg), (UNCONFIRMED, []))

    def test_source_change_file_corruption_and_access_revocation_fail_closed(self):
        result = self.draft, [self.ref]
        _, citations = original_reply(self.cfg, result)
        self.assertTrue(visible_citations(citations, self.user))
        other = get_user_model().objects.create_user("other")
        for changed in ({"user_id": other.pk}, {"allowed_kb_slugs": []}):
            self.assertEqual(original_reply(dict(self.cfg, **changed), result), (UNCONFIRMED, []))
        SharePointFile.objects.filter(pk=self.item.pk).update(current_version="new")
        self.assertFalse(visible_citations(citations, self.user))
        self.assertEqual(original_reply(self.cfg, result), (UNCONFIRMED, []))
        self.item.save(update_fields=["current_version"])
        with self.item.current.file.open("wb") as stream:
            stream.write(b"changed after indexing")
        self.assertEqual(original_reply(self.cfg, result), (UNCONFIRMED, []))

    def test_long_mail_is_labeled_and_unrelated_tasks_are_preserved(self):
        _, other = self.add_mail("second", "abc" * 6000 + "tail")
        answer, _ = original_reply(self.cfg, (self.draft, [other]))
        self.assertIn("正文节选", answer)
        self.assertNotIn("tail", answer)
        for task in ("总结这封邮件的内容", "翻译邮件全文", "帮我写一封邮件正文", "今天有什么邮件"):
            self.assertIsNone(original_reply(dict(self.cfg, question=task), ("结果", [other])))
