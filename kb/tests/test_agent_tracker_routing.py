"""First-turn tool selection with real KB permissions, catalog and tracker lookups."""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from kb.agent import _build_agent
from kb.agent_budget import RetrievalBudget
from kb.models import KbTracker, KnowledgeBase, TrackerSheet
from kb.prompt_context import CATALOG_CHARS, CATALOG_END, CATALOG_LIMIT, CATALOG_START
from kb.tests.test_memory_oneshot import prompt_data
from kb.tests.test_prompt_catalog import agent_options


class InspectionFixture:
    def setUp(self):
        self.reader = get_user_model().objects.create_user("table-reader")
        self.kb = KnowledgeBase.objects.create(name="Ride Inspections", slug="ride-checks", is_folder=True)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, instruction="PRIVATE_PROMPT",
            fields=[{"label": "Asset", "hint": "PRIVATE_HINT"}, {"label": "Status"},
                    {"label": "停机时长", "type": "number"}, {"label": "检查项目", "type": "subtable",
                     "fields": [{"label": "销轴间隙", "type": "number"}]}])
        self.tracker.rows.create(status="done", values={"Asset": "PRIVATE_VALUE", "Status": "Open", "停机时长": 4})
        self.tracker.rows.create(status="done", values={"Asset": "Other", "Status": "Closed", "停机时长": 6})
        self.manual = KnowledgeBase.objects.create(name="Maintenance Guide", slug="ride-maintenance")


class FirstToolTests(InspectionFixture, TestCase):
    def first(self, question, **params):
        options = agent_options(self.reader, catalog_question=question, **params)
        budget = next(m for m in options["middleware"] if isinstance(m, RetrievalBudget))
        request = ModelRequest(model=None, messages=[HumanMessage(content=question)],
                               tools=options["tools"], system_message=SystemMessage(content=options["system_prompt"]))
        return budget.prepare(request)

    def test_unknown_subject_has_a_bounded_visible_index_before_any_search(self):
        prompt = self.first("What information is available?").system_message.content
        row = next(r for r in prompt_data(prompt, CATALOG_START, CATALOG_END)["libraries"]
                   if r["kb_slug"] == self.kb.slug)
        self.assertEqual(row["query_mode"], "mixed")
        self.assertTrue(row["has_tracker"])
        self.assertEqual(row["tracker_fields"], ["Asset", "Status", "停机时长"])
        self.assertEqual(row["tracker_subtables"], {"检查项目": ["销轴间隙"]})
        for secret in ("PRIVATE_PROMPT", "PRIVATE_HINT", "PRIVATE_VALUE"):
            self.assertNotIn(secret, prompt)

    def test_named_selected_field_and_detail_requests_offer_tracker_queries_first(self):
        for question, scope in (("How many open cases in RIDE INSPECTIONS?", None),
                                ("哪些项目已逾期？", {"kb": self.kb.slug}),
                                ("统计本月停机时长", None), ("列出各检查项目的销轴间隙", None)):
            with self.subTest(question=question):
                request = self.first(question, search_scope=scope)
                names = {t.__name__ for t in request.tools}
                self.assertIn("tracker_lookup", names)
                self.assertNotIn("kb_search", names)
                self.assertEqual(request.tool_choice, "required")
                self.assertIn(self.kb.slug, request.system_message.content.split(CATALOG_END)[-1])
                table = prompt_data(request.system_message.content, CATALOG_START, CATALOG_END)["libraries"][0]
                self.assertEqual(table["tracker_headers"]["tables"][0]["fields"]["停机时长"], "number")

    def test_documents_attachments_and_ambiguous_intent_keep_normal_tool_choice(self):
        for question, params in (
            ("Which page of Ride Inspections shows the latest status?", {}),
            ("List the files in Ride Inspections", {}),
            ("Don't use the tracker. Find the latest status in Ride Inspections", {}),
            ("请为 Ride Inspections 创建追踪表", {}),
            ("查停机时长的原文和照片", {"search_scope": {"kb": self.kb.slug}}),
            ("How many entries in Ride Inspections?", {"has_attachments": True}),
            ("Compare Ride Inspections with Maintenance Guide", {}),
            ("What is the latest status?", {}),
            ("How many faults?", {"search_scope": {"kb": self.manual.slug}}),
            ("Hello", {"search_scope": {"kb": self.kb.slug}}),
        ):
            with self.subTest(question=question):
                request = self.first(question, **params)
                self.assertIn("kb_search", {t.__name__ for t in request.tools})
                self.assertIsNone(request.tool_choice)

    def test_named_subtable_with_document_words_routes_only_data_questions(self):
        self.tracker.fields[-1]["label"] = "归档文档"
        self.tracker.save(update_fields=["fields"])
        for question in ("查看归档文档子表", "Show the 归档文档 subtable"):
            self.assertEqual(self.first(question).tool_choice, "required")
        for question in ("看归档文档子表里的原文", "解释归档文档子表", "查最新的归档文档截图"):
            self.assertIsNone(self.first(question, search_scope={"kb": self.kb.slug}).tool_choice)

    def test_private_disabled_and_hidden_columns_cannot_win_or_confuse_routing(self):
        other = get_user_model().objects.create_user("other-owner")
        hidden = KnowledgeBase.objects.create(name="Someone else", slug="theirs", visibility="individual", created_by=other)
        KbTracker.objects.create(kb=hidden, enabled=True, fields=[{"label": "停机时长"}, {"label": "SECRET"}])
        KbTracker.objects.create(kb=self.manual, enabled=False, fields=[{"label": "停机时长"}, {"label": "OFF"}])
        self.kb.category, self.kb.active_fields = "business", ["停机时长"]
        self.kb.save()
        request = self.first("汇总停机时长")
        self.assertEqual(request.tool_choice, "required")
        for secret in ("SECRET", "OFF", "销轴间隙", "Asset", "检查项目"):
            self.assertNotIn(secret, request.system_message.content)
        self.assertIsNone(self.first("列出销轴间隙").tool_choice)
        self.assertIsNone(self.first("汇总停机时长", allowed_kb_slugs=[self.manual.slug]).tool_choice)

    def test_equal_field_matches_do_not_assign_a_default_library(self):
        KbTracker.objects.create(kb=self.manual, enabled=True, fields=[{"label": "停机时长"}])
        self.assertIsNone(self.first("统计停机时长").tool_choice)
        self.assertEqual(self.first("统计停机时长", search_scope={"kb": self.kb.slug}).tool_choice, "required")

    def test_current_design_takes_precedence_over_obsolete_columns(self):
        TrackerSheet.objects.create(tracker=self.tracker, definition={
            "source": "documents", "name": "Daily Checks", "grain": "one shift",
            "fields": [{"label": "Fault count", "type": "number"}], "view": {}})
        request = self.first("What was the average fault count?")
        self.assertEqual(request.tool_choice, "required")
        row = prompt_data(request.system_message.content, CATALOG_START, CATALOG_END)["libraries"][0]
        self.assertEqual(row["current_sheet"]["fields"], {"Fault count": "number"})
        # The old main column is still valid as a filter inherited by the detail table.
        self.assertIn("停机时长", row["current_sheet"]["subtables"][0]["inherits"])
        self.assertIsNone(self.first("统计停机时长").tool_choice)

    def test_field_match_can_reach_a_tracker_outside_the_catalog_cutoff(self):
        siblings = KnowledgeBase.objects.bulk_create([
            KnowledgeBase(name=f"Archive {i}", slug=f"arch-{i}", is_folder=True) for i in range(CATALOG_LIMIT + 1)])
        KbTracker.objects.bulk_create([KbTracker(kb=k, enabled=True, fields=[{"label": "Other"}]) for k in siblings])
        request = self.first("平均停机时长")
        catalog = prompt_data(request.system_message.content, CATALOG_START, CATALOG_END)
        self.assertFalse(catalog["complete"])
        self.assertEqual(catalog["libraries"][0]["kb_slug"], self.kb.slug)
        self.assertLessEqual(len(json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))), CATALOG_CHARS)
        self.assertEqual(request.tool_choice, "required")


class TrackerTurnTests(InspectionFixture, TransactionTestCase):
    def test_single_chat_turn_reads_full_table_then_restores_document_tools_and_citations(self):
        class ToolModel(FakeMessagesListChatModel):
            offered: list = []

            def bind_tools(self, tools, **kwargs):
                self.offered.append({tool.name for tool in tools})
                return self

        question = "How many open items in Ride Inspections?"
        model = ToolModel(responses=[
            AIMessage(content="", tool_calls=[{"name": "tracker_lookup", "id": "query", "args": {
                "kb_slug": self.kb.slug, "filters": [{"field": "Status", "op": "eq", "value": "Open"}],
                "metrics": [{"op": "count"}]}}]),
            AIMessage(content="One open item [1].")])
        citations = []
        with (patch("kb.agent._get_llm", return_value=model), patch("kb.retriever.search_folder") as vectors):
            agent = _build_agent("", "tracker-turn", {}, 5, None, relationship_user_id=self.reader.pk,
                                 citations=citations, catalog_question=question)
            result = agent.invoke({"messages": [HumanMessage(content=question)]})
        vectors.assert_not_called()
        self.assertNotIn("kb_search", model.offered[0])
        self.assertIn("tracker_lookup", model.offered[0])
        self.assertIn("kb_search", model.offered[1])
        answer = next(m for m in result["messages"] if isinstance(m, ToolMessage))
        self.assertEqual(json.loads(answer.content)["groups"][0]["metrics"]["count"], 1)
        self.assertEqual(citations[0]["kind"], "tracker")
        self.assertEqual(citations[0]["citation_number"], 1)
