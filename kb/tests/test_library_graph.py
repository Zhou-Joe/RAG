from __future__ import annotations

"""跨库图的方向、可见范围、建议版本与原文入口。"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.kb_links import relationship_context
from kb.models import (Document, KbTracker, KnowledgeAssertion, KnowledgeBase, KnowledgeBaseLink,
                       KnowledgeEvidence, KnowledgeNode, KnowledgeObject)
from kb.publication import digest


class LibraryGraphTests(TestCase):
    def setUp(self):
        self.editor = get_user_model().objects.create_user("graph-editor", is_staff=True)
        self.reader = get_user_model().objects.create_user("graph-reader")
        self.client.force_login(self.editor)
        self.manual = KnowledgeBase.objects.create(name="维护手册", slug="manual", is_folder=True)
        self.log = KnowledgeBase.objects.create(name="运行台账", slug="run-log", category="business",
                                                description="保养周期请查维护手册。")
        self.url = reverse("kb:graph_connections")

    def save(self, **changes):
        payload = {"action": "save", "left": self.log.slug, "right": self.manual.slug, **changes}
        return self.client.post(self.url, payload, content_type="application/json")

    def proposals(self, kb):
        return self.client.get(reverse("kb:graph_suggestions", args=[kb.slug]))

    def test_versioned_direction_legacy_edits_and_agent_backlinks(self):
        link = self.save(kind="references", create_only=True).json()["links"][0]
        self.assertEqual((link["left"], link["right"]), (self.log.slug, self.manual.slug))
        for kb, label in ((self.manual, "被引用"), (self.log, "引用")):
            hint = relationship_context([kb], lambda node: True)["links"][0]
            self.assertEqual((hint["relation_type"], hint["relation"]), ("references", label))
        changed = self.save(left=self.manual.slug, right=self.log.slug, summary="批次说明",
                            kind="depends_on", version=link["version"]).json()["links"][0]
        self.assertEqual(changed["left"], self.manual.slug)
        self.assertEqual(self.save(kind="references", version=link["version"]).status_code, 409)
        self.assertEqual(self.save(create_only=True).status_code, 409)
        legacy = self.save(summary="旧客户端补充备注").json()["links"][0]
        self.assertEqual((legacy["kind"], legacy["left"]), ("depends_on", self.manual.slug))
        self.assertEqual(self.save(kind="unsupported").status_code, 400)
        self.assertEqual(self.client.post(self.url, {"action": "delete", "id": link["id"], "version": changed["version"]},
                                         content_type="application/json").status_code, 409)
        self.assertEqual(KnowledgeBaseLink.objects.count(), 1)

    def test_reader_sees_only_visible_edges_counts_and_read_actions(self):
        self.save(kind="references")
        private = KnowledgeBase.objects.create(name="机密项目", slug="hidden", visibility="individual", created_by=self.editor)
        self.save(left=private.slug, right=self.manual.slug, summary="受限关系")
        hidden_child = KnowledgeBase.objects.create(name="附件", slug="hidden-file", parent=self.manual, department="机电")
        Document.objects.create(kb=hidden_child, original_name="hidden.pdf", status="completed")
        self.client.force_login(self.reader)
        result = self.client.get(self.url)
        state = result.json()
        for secret in ("机密项目", "受限关系", "hidden"):
            self.assertNotIn(secret, str(state))
        self.assertEqual(len(state["links"]), 1)
        self.assertFalse(state["links"][0]["can_edit"])
        self.assertFalse(any(kb["can_edit"] or kb["document_count"] or kb["tracker_url"] for kb in state["nodes"]))
        self.assertEqual(self.save(kind="depends_on").status_code, 404)
        self.assertEqual(self.proposals(self.manual).status_code, 404)
        self.manual.department = "另一部门"
        self.manual.save(update_fields=["department"])
        self.assertEqual(self.client.get(self.url).json()["links"], [])

    def test_suggestion_requires_current_evidence_and_confirmation_is_idempotent(self):
        item = self.proposals(self.manual).json()["suggestions"][0]
        self.assertEqual((item["left"], item["right"], item["kind"]), (self.log.slug, self.manual.slug, "references"))
        self.assertEqual(self.proposals(self.log).json()["suggestions"][0], item)
        self.assertEqual(self.client.get(self.url).json()["links"], [])
        self.assertFalse(relationship_context([self.log], lambda kb: True)["links"])
        KnowledgeBase.objects.filter(pk=self.log.pk).update(description="例行巡检")
        self.assertEqual(self.save(kind=item["kind"], stamp=item["stamp"]).status_code, 409)
        self.assertFalse(KnowledgeBaseLink.objects.exists())
        KnowledgeBase.objects.filter(pk=self.log.pk).update(description="参考维护手册")
        self.assertEqual(self.save(kind=item["kind"], stamp=item["stamp"]).status_code, 409)
        refreshed, = self.proposals(self.manual).json()["suggestions"]
        self.assertEqual(refreshed["reasons"][0]["excerpt"], "参考维护手册")
        payload = {"kind": refreshed["kind"], "stamp": refreshed["stamp"]}
        self.assertEqual(self.save(**payload).json()["links"][0]["basis"], "confirmed")
        self.assertEqual(self.save(**payload).status_code, 200)
        self.assertEqual(KnowledgeBaseLink.objects.count(), 1)
        self.assertEqual(self.proposals(self.log).json()["suggestions"], [])
        KnowledgeBase.objects.filter(pk=self.log.pk).update(description="")
        edge = self.client.get(self.url).json()["links"][0]
        self.assertEqual(edge["basis"], "changed")
        self.assertNotIn("reasons", edge)

    def test_edited_suggestion_and_legacy_mismatched_edge_show_as_manual(self):
        proposal, = self.proposals(self.log).json()["suggestions"]
        for kind in ("references", "depends_on"):
            saved = self.save(left=self.manual.slug, right=self.log.slug,
                              kind=kind, stamp=proposal["stamp"])
            self.assertEqual(saved.json()["links"][0]["basis"], "manual")
            self.assertEqual(KnowledgeBaseLink.objects.get().evidence_stamp, "")
            KnowledgeBaseLink.objects.update(evidence_stamp=proposal["stamp"])
            legacy, = self.client.get(self.url).json()["links"]
            self.assertEqual(legacy["basis"], "manual")
            self.assertNotIn("reasons", legacy)
            KnowledgeBaseLink.objects.all().delete()

    def test_suggestions_exclude_hidden_fields_and_generic_column_names(self):
        second = KnowledgeBase.objects.create(name="复核台账", slug="audit", category="business")
        fields = [{"label": name} for name in ("Device ID", "ID", "Fluid", "名称", "私有编号")]
        for kb in (self.log, second):
            KbTracker.objects.create(kb=kb, fields=fields, enabled=True)
        KnowledgeBase.objects.filter(pk=self.log.pk).update(active_fields=["Device ID", "ID", "Fluid", "名称"])
        data = self.proposals(self.log).json()
        self.assertEqual(data["total"], 1)
        item = data["suggestions"][0]
        self.assertEqual(item["kind"], "shared_key")
        self.assertEqual(item["reasons"], [{"signal": "field", "left": "Device ID", "right": "Device ID"}])
        self.assertNotIn("私有编号", str(data))
        self.save(left=item["left"], right=item["right"], kind=item["kind"], stamp=item["stamp"])
        KbTracker.objects.filter(kb=second).update(enabled=False)
        self.client.force_login(self.reader)
        edge, = self.client.get(self.url).json()["links"]
        self.assertNotIn("reasons", edge)
        self.assertNotIn("Device ID", str(edge))
        self.client.force_login(self.editor)
        KnowledgeBaseLink.objects.all().delete()
        KnowledgeBase.objects.filter(pk=self.log.pk).update(active_fields=["名称", "ID", "Fluid"])
        self.assertEqual(self.proposals(second).json()["total"], 0)

    def test_code_match_has_token_boundaries(self):
        a = KnowledgeBase.objects.create(name="部件 CM-17 维护", slug="ma")
        b = KnowledgeBase.objects.create(name="CM-170 工时", slug="mb")
        self.assertEqual(self.proposals(a).json()["total"], 0)
        KnowledgeBase.objects.filter(pk=b.pk).update(name="CM-17 工时")
        item, = self.proposals(a).json()["suggestions"]
        self.assertEqual(item["reasons"], [{"signal": "identifier", "value": "CM-17"}])

    def test_existing_unicode_library_identifier_can_be_opened_from_the_graph(self):
        kb = KnowledgeBase.objects.create(name="设备手册", slug="设备-手册", is_folder=True)
        node = next(row for row in self.client.get(self.url).json()["nodes"] if row["slug"] == kb.slug)
        self.assertContains(self.client.get(node["url"]), kb.name)
        self.assertEqual(self.proposals(kb).status_code, 200)

    def test_suggestions_can_be_paged_past_the_first_twelve(self):
        for index in range(13):
            KnowledgeBase.objects.create(name=f"记录 {index}", slug=f"record-{index}", description="请参阅维护手册。")
        first = self.proposals(self.manual).json()
        url = reverse("kb:graph_suggestions", args=[self.manual.slug])
        second = self.client.get(url, {"offset": first["next_offset"]}).json()
        self.assertEqual((first["total"], len(first["suggestions"]), second["next_offset"]), (14, 12, None))
        self.assertEqual(len({item["stamp"] for item in first["suggestions"] + second["suggestions"]}), 14)
        self.assertEqual(self.client.get(url, {"offset": "-1"}).status_code, 400)

    def test_shared_reviewed_object_links_both_current_sources(self):
        KnowledgeBase.objects.filter(pk=self.log.pk).update(description="")
        obj = KnowledgeObject.objects.create(space=self.manual, key="pump", label="主泵", kind="equipment")
        node = KnowledgeNode.objects.create(object=obj, key="model", label="型号", kind="property", identity="node")
        child = KnowledgeBase.objects.create(name="手册附件", slug="child", parent=self.manual)
        for kb in (child, self.log):
            text = "主泵已在本资料中登记。"
            doc = Document.objects.create(kb=kb, original_name=kb.slug, status="completed", md_content=text)
            fact = KnowledgeAssertion.objects.create(node=node, document=doc, identity=kb.slug, subject_label=obj.label,
                path=[{"name": "型号"}], value={"type": "text", "content": "主泵"}, status="verified")
            KnowledgeEvidence.objects.create(assertion=fact, document=doc, quote=text, source_digest=digest(text))
        item, = self.proposals(self.log).json()["suggestions"]
        reason, = item["reasons"]
        self.assertEqual((reason["signal"], reason["value"]), ("object", "主泵"))
        self.assertEqual({source["kb"] for source in reason["sources"]}, {self.manual.slug, self.log.slug})
        for source in reason["sources"]:
            url = reverse("kb:graph_fact", args=[source["ref"]])
            self.assertEqual(self.client.get(url, {"v": source["version"]}).status_code, 200)
        payload = {"left": item["left"], "right": item["right"], "kind": item["kind"], "stamp": item["stamp"]}
        self.assertEqual(self.save(**payload).json()["links"][0]["basis"], "confirmed")
        doc.md_content = "更新后的版本。"
        doc.save(update_fields=["md_content"])
        edge = self.client.get(self.url).json()["links"][0]
        self.assertEqual(edge["basis"], "changed")
        self.assertNotIn("reasons", edge)
        self.assertEqual(self.save(**payload).status_code, 409)
