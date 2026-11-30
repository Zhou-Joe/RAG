import asyncio
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from kb import access
from kb.agent import _build_agent
from kb.chat_scope import resolve
from kb.models import Conversation, Document, KbTracker, KnowledgeBase, TrackerItem, TrackerRow
from kb.publication import validate_sources


class RecordScopeTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.other = get_user_model().objects.create_user("other")
        self.kb = KnowledgeBase.objects.create(name="Inspections", slug="inspections", visibility="individual",
                                               created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Unit"}])
        item = TrackerItem.objects.create(tracker=self.tracker, name="First inspection")
        self.row = TrackerRow.objects.create(tracker=self.tracker, item=item, values={"Unit": "R-107"}, status="done")
        self.docs = [Document.objects.create(kb=self.kb, tracker_item=item, original_name=name,
                        status="completed", md_content=body) for name, body in
                     [("report.txt", "R-107 brake clearance was measured."), ("certificate.txt", "Cert 528")]]
        self.sibling = Document.objects.create(kb=self.kb, original_name="report.txt", status="completed",
                                               md_content="Only the sibling has this text.")
        TrackerRow.objects.create(tracker=self.tracker, document=self.sibling, values={"Unit":"R-108"}, status="done")
        self.client.force_login(self.owner)

    def test_record_tools_only_offer_the_selected_rows_values_and_exact_documents(self):
        bound = resolve(self.owner, self.kb.slug, self.row.pk)
        evidence, citations = [], []
        with patch("langchain.agents.create_agent") as create, patch("kb.agent._get_llm"):
            _build_agent("", "test", {}, 5, None, citations=citations, evidence=evidence,
                         relationship_user_id=self.owner.pk, allowed_kb_slugs=bound.slugs(self.owner),
                         search_scope=bound.public())
        tools = {tool.__name__: tool for tool in create.call_args.kwargs["tools"]}
        self.assertNotIn("tracker_analyze", tools)
        self.assertNotIn("kb_search", tools)
        info = json.loads(tools["record_sources"]())
        self.assertCountEqual([s["id"] for s in info["sources"]], [str(d.pk) for d in self.docs])
        fields = json.loads(tools["read_record_fields"]())
        self.assertEqual([r["values"]["Unit"] for r in fields["rows"]], ["R-107"])
        self.assertTrue(validate_sources(evidence, self.owner.pk))
        denied = tools["read_record_source"](str(self.sibling.pk))
        self.assertNotIn("sibling has", denied)
        result = tools["read_record_source"](str(self.docs[0].pk), "clearance")
        self.assertIn("C1", result)
        tools["kb_read_chunks"](["C1"])
        selected = json.loads(tools["kb_select_evidence"](["C1"]))
        self.assertEqual(selected["selected_chunks"], 1)
        self.assertTrue(validate_sources(evidence, self.owner.pk))
        self.assertEqual(citations[-1]["doc_id"], str(self.docs[0].pk))
        Document.objects.filter(pk=self.docs[0].pk).update(tracker_item=None)
        self.assertFalse(validate_sources(evidence, self.owner.pk))
        self.assertIn("error", json.loads(tools["kb_select_evidence"](["C1"])))

    def test_scoped_library_lookup_omits_a_restricted_childs_single_document_row(self):
        root = KnowledgeBase.objects.create(name="Work", slug="work", is_folder=True)
        hidden = KnowledgeBase.objects.create(name="Other", slug="hidden", parent=root, department="Mechanical",
                                              created_by=self.other)
        shared = KnowledgeBase.objects.create(name="Visible", slug="visible", parent=root)
        tracker = KbTracker.objects.create(kb=root, enabled=True, fields=[{"label":"Result"}])
        for library, value in [(shared, "public result"), (hidden, "private result")]:
            document = Document.objects.create(kb=library, original_name=value, status="completed")
            TrackerRow.objects.create(tracker=tracker, document=document, status="done", values={"Result": value})
        bound = resolve(self.owner, root.slug)
        self.assertEqual(bound.slugs(self.owner), {"work", "visible"})
        with patch("langchain.agents.create_agent") as create, patch("kb.agent._get_llm"):
            _build_agent("", "scoped", {}, 5, None, relationship_user_id=self.owner.pk,
                         allowed_kb_slugs=bound.slugs(self.owner), search_scope=bound.public())
        tools = {tool.__name__: tool for tool in create.call_args.kwargs["tools"]}
        result = json.loads(tools["tracker_lookup"](kb_slug=root.slug))
        self.assertEqual(result["total_matched"], 1)
        self.assertNotIn("private result", str(result))
        self.assertNotIn("private result", create.call_args.kwargs["system_prompt"])

    def test_cross_kb_requests_and_removed_records_never_broaden_a_saved_scope(self):
        conv = Conversation.objects.create(user=self.owner, kb=self.kb, scope_kind="record",
                                          scope_row=self.row, thread_id="record-thread")
        ask = reverse("kb:ask")
        foreign = KnowledgeBase.objects.create(name="Another", slug="other", created_by=self.owner, visibility="individual")
        self.assertEqual(self.client.get(ask, {"scope_kb": foreign.slug, "scope_row": self.row.pk}).status_code, 404)
        self.assertEqual(self.client.get(ask, {"scope_row": self.row.pk}).status_code, 404)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(ask, {"scope_kb": self.kb.slug, "scope_row":self.row.pk}).status_code, 404)
        self.row.delete()
        conv.refresh_from_db()
        self.assertFalse(access.conversation_accessible(self.owner, conv))
        self.assertFalse(Conversation.objects.filter(access.conversation_q(self.owner), pk=conv.pk).exists())


class ScopedChatRoundTripTests(TransactionTestCase):
    def test_scope_persists_on_followups_and_cannot_change_inside_a_thread(self):
        user = get_user_model().objects.create_user("tester")
        self.client.force_login(user)
        self.async_client.cookies = self.client.cookies
        kb = KnowledgeBase.objects.create(name="Ride", slug="ride", is_folder=True, created_by=user, visibility="individual")
        KnowledgeBase.objects.create(name="Manual", slug="ride-manual", parent=kb, created_by=user)
        other = KnowledgeBase.objects.create(name="Other", slug="other", created_by=user, visibility="individual")
        seen = []
        async def events(message, thread, slug, config):
            seen.append(config)
            yield "token", {"text":"Sample answer"}
            yield "complete", {}
        async def send(**extra):
            response = await self.async_client.post(reverse("kb:stream"), {
                "thread_id":"explicit", "message":"Which procedure applies?", **extra})
            if response.streaming:
                _ = [chunk async for chunk in response.streaming_content]
            return response.status_code
        with patch("kb.agent.run_agent_stream", side_effect=events):
            self.assertEqual(asyncio.run(send(scope_kb=kb.slug)), 200)
            self.assertEqual(asyncio.run(send()), 200)
            self.assertEqual(asyncio.run(send(scope_kb=other.slug)), 400)
        self.assertEqual(len(seen), 2)
        for cfg in seen:
            self.assertEqual(cfg["allowed_kb_slugs"], ["ride", "ride-manual"])
            self.assertEqual(cfg["search_scope"]["kb"], "ride")
        saved = self.client.get(reverse("kb:conv_messages", args=["explicit"])).json()
        self.assertEqual(saved["search_scope"]["name"], "Ride")
