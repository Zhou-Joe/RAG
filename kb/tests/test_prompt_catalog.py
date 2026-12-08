from __future__ import annotations

"""首轮知识库清单只包含当前账号、当前来源范围内的导航信息。"""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from langchain_core.utils.function_calling import convert_to_openai_tool

from kb.agent import _build_agent
from kb.models import Document, KnowledgeBase
from kb.prompt_context import CATALOG_CHARS, CATALOG_END, CATALOG_LIMIT, CATALOG_START
from kb.tests.test_memory_oneshot import prompt_data


def agent_options(user, *, enhanced=False, **kwargs):
    with patch("langchain.agents.create_agent") as create, patch("kb.agent._get_llm"):
        _build_agent("", "catalog-test", {"qa_enhance": enhanced}, 5, None, relationship_user_id=user.pk, **kwargs)
    return create.call_args.kwargs


class PromptCatalogTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("catalog-owner")
        self.peer = get_user_model().objects.create_user("catalog-peer")
        self.shared = KnowledgeBase.objects.create(name="公共手册", slug="public-manual", description="日常保养和检修。")
        self.private = KnowledgeBase.objects.create(name="本人资料", slug="own-private", visibility="individual", created_by=self.owner)
        self.hidden = KnowledgeBase.objects.create(name="PEER_PRIVATE_LIBRARY", slug="peer-private", visibility="individual", created_by=self.peer)
        self.department = KnowledgeBase.objects.create(name="OTHER_DEPARTMENT_LIBRARY", slug="other-department", department="机械")

    def prompt(self, **kwargs) -> str:
        return agent_options(self.owner, **kwargs)["system_prompt"]

    def test_prompt_names_available_tools_for_each_scope_and_mode(self):
        for scope in (None, {"kb": self.private.slug}, {"kb": self.private.slug, "row": 1}):
            for enhanced in (False, True):
                with self.subTest(scope=scope, enhanced=enhanced):
                    options = agent_options(self.owner, enhanced=enhanced, search_scope=scope)
                    schemas = [convert_to_openai_tool(tool) for tool in options["tools"]]
                    names = {tool["function"]["name"] for tool in schemas}
                    prompt = options["system_prompt"]
                    for retired in ("list_knowledge_bases", "kb_graph_search"):
                        self.assertNotIn(retired, json.dumps(schemas))
                        self.assertNotIn(retired, prompt)
                    library_chat = not (scope and scope.get("row"))
                    self.assertEqual("kb_relationships" in names, library_chat)
                    self.assertEqual("kb_relationships" in prompt, library_chat)
                    for tool in ("write_analysis", "check_analysis"):
                        self.assertEqual(tool in names, library_chat and not enhanced)
                        self.assertEqual(tool in prompt, tool in names)

    def test_read_only_memory_does_not_instruct_writes(self):
        from kb.memory_tools import make_memory_tools
        from kb.prompt_context import memory_prompt
        read, _ = make_memory_tools(self.owner.pk, None, None, "", [], catalog_complete=True)
        prompt = self.prompt(memory_tools=(read,), personal_context=memory_prompt([], True, 0))
        self.assertIn("search_personal_memory", prompt)
        self.assertNotIn("save_personal_memory", prompt)

    def test_first_prompt_lists_public_and_own_libraries_without_body_or_other_accounts(self):
        Document.objects.create(kb=self.shared, original_name="manual.pdf", status="completed", md_content="DOCUMENT_BODY_NOT_PRELOADED")
        prompt = self.prompt()
        rows = prompt_data(prompt, CATALOG_START, CATALOG_END)
        self.assertTrue(rows["complete"])
        self.assertEqual({row["kb_slug"] for row in rows["libraries"]}, {self.shared.slug, self.private.slug})
        self.assertIn("日常保养和检修", prompt)
        for secret in (self.hidden.name, self.hidden.slug, self.department.name, self.department.slug, "DOCUMENT_BODY_NOT_PRELOADED"):
            self.assertNotIn(secret, prompt)

    def test_selected_raw_header_only_and_dynamic_tool_supplies_it_once(self):
        from kb.models import KbTracker
        self.private.category, self.private.active_fields = "business", ["设备"]
        self.private.save(update_fields=["category", "active_fields"])
        tracker = KbTracker.objects.create(kb=self.private, enabled=True, fields=[
            {"label":"设备", "hint":"HIDDEN_EXTRACTION_HINT"}, {"label":"HIDDEN_COLUMN"}])
        tracker.rows.create(values={"设备":"HIDDEN_SAMPLE_VALUE"}, status="done")
        options = agent_options(self.owner, search_scope={"kb":self.private.slug})
        data = prompt_data(options["system_prompt"], CATALOG_START, CATALOG_END)
        self.assertEqual(data["libraries"][0]["kb_slug"], self.private.slug)
        self.assertEqual(data["libraries"][0]["tracker_headers"]["tables"][0]["fields"], {"设备":None})
        for secret in ("HIDDEN_EXTRACTION_HINT", "HIDDEN_COLUMN", "HIDDEN_SAMPLE_VALUE"):
            self.assertNotIn(secret, options["system_prompt"])
        for kwargs, first in [({}, True), ({"search_scope":{"kb":self.private.slug}}, False)]:
            result = agent_options(self.owner, **kwargs)
            tool = next(fn for fn in result["tools"] if getattr(fn,"__name__",None) == "kb_search")
            self.assertEqual("tracker_headers" in json.loads(tool("设备", kb_slug=self.private.slug)), first)
            self.assertNotIn("tracker_headers", json.loads(tool("设备", kb_slug=self.private.slug)))
        tracker.enabled = False
        tracker.save(update_fields=["enabled"])
        self.assertNotIn("tracker_headers", prompt_data(self.prompt(search_scope={"kb":self.private.slug}),
                                                       CATALOG_START, CATALOG_END)["libraries"][0])

    def test_wide_selected_schema_reserves_space_without_document_body_or_suspended_child(self):
        from kb.models import KbTracker
        selected = KnowledgeBase.objects.create(name="ZZ-last", slug="wide-raw", is_folder=True,
            description="STALE_LIBRARY_SUMMARY", description_state="done")
        fields = [{"label":f"Measured field {i:03} " + "X"*40} for i in range(180)]
        KbTracker.objects.create(kb=selected, enabled=True, fields=fields)
        KnowledgeBase.objects.bulk_create([KnowledgeBase(name=f"A-{i}", slug=f"ahead-{i}", is_folder=True)
                                           for i in range(CATALOG_LIMIT+3)])
        gone = KnowledgeBase.objects.create(name="DISABLED_FILE_NAME", slug="disabled-child", parent=selected)
        Document.objects.create(kb=gone, original_name="DISABLED_FILE_NAME.pdf", status="disabled", description="DISABLED_SUMMARY")
        prompt = self.prompt(search_scope={"kb":selected.slug}, catalog_question=gone.name)
        data = prompt_data(prompt, CATALOG_START, CATALOG_END)
        schema = data["libraries"][0]["tracker_headers"]["tables"][0]
        self.assertEqual(schema["next_field_offset"],len(schema["fields"]))
        self.assertLess(schema["next_field_offset"],schema["field_count"])
        self.assertLessEqual(len(json.dumps(data,ensure_ascii=False,separators=(",",":"))), CATALOG_CHARS)
        self.assertNotIn(gone.name+ ".pdf", prompt)
        self.assertNotIn("STALE_LIBRARY_SUMMARY", prompt)
        from kb import access
        self.assertNotIn(gone.slug, access.accessible_doc_slugs(self.owner))

    def test_global_admin_still_cannot_see_another_users_private_library(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        prompt = self.prompt()
        self.assertIn(self.department.slug, prompt)
        self.assertNotIn(self.hidden.slug, prompt)

    def test_prompt_refreshes_permissions_and_respects_an_explicit_selected_library(self):
        prompt = self.prompt(allowed_kb_slugs=[self.private.slug, self.hidden.slug])
        data = prompt_data(prompt, CATALOG_START, CATALOG_END)
        self.assertEqual([row["kb_slug"] for row in data["libraries"]], [self.private.slug])
        self.private.created_by = self.peer
        self.private.save(update_fields=["created_by"])
        data = prompt_data(self.prompt(), CATALOG_START, CATALOG_END)
        self.assertNotIn(self.private.slug, [row["kb_slug"] for row in data["libraries"]])

    def test_parent_outside_the_explicit_scope_and_hidden_field_descriptions_are_not_injected(self):
        folder = KnowledgeBase.objects.create(name="范围外的父库", slug="outside-parent", is_folder=True)
        child = KnowledgeBase.objects.create(name="可查询台账", slug="selected-child", parent=folder, category="business",
            active_fields=["公开字段"], description="HIDDEN_FIELD_VALUE")
        Document.objects.create(kb=child, original_name="RESTRICTED_FILE", status="completed", description="HIDDEN_DESCRIPTION")
        prompt = self.prompt(allowed_kb_slugs=[child.slug])
        rows = prompt_data(prompt, CATALOG_START, CATALOG_END)["libraries"]
        self.assertEqual(rows, [{"name": child.name, "kb_slug": child.slug, "type": "library", "query_mode": "table"}])
        self.assertNotIn(folder.slug, prompt)
        self.assertNotIn("HIDDEN_FIELD_VALUE", prompt)
        self.assertNotIn("RESTRICTED_FILE", prompt)
        self.assertNotIn("HIDDEN_DESCRIPTION", prompt)

    def test_record_bound_chat_does_not_receive_a_broader_library_catalog(self):
        prompt = self.prompt(allowed_kb_slugs=[self.private.slug], search_scope={"kb": self.private.slug, "row": 1, "name": "指定记录"})
        self.assertNotIn(CATALOG_START, prompt)
        self.assertNotIn(self.shared.slug, prompt)

    def test_large_catalog_prioritizes_a_named_library_within_existing_bounds(self):
        KnowledgeBase.objects.bulk_create([KnowledgeBase(name=f"导航 {index:03d}", slug=f"large-catalog-{index}",
            description="当前库的主题说明。" * 40) for index in range(CATALOG_LIMIT + 10)])
        without_name = prompt_data(self.prompt(), CATALOG_START, CATALOG_END)
        self.assertNotIn("large-catalog-89", [row["kb_slug"] for row in without_name["libraries"]])
        for question in ("请查导航 089", "Check LARGE-CATALOG-89"):
            data = prompt_data(self.prompt(catalog_question=question), CATALOG_START, CATALOG_END)
            self.assertFalse(data["complete"])
            self.assertEqual(data["libraries"][0]["kb_slug"], "large-catalog-89")
            self.assertLessEqual(len(data["libraries"]), CATALOG_LIMIT)
            self.assertLessEqual(len(json.dumps(data, ensure_ascii=False, separators=(",", ":"))), CATALOG_CHARS)
