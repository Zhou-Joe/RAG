from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from kb.kb_links import graph_state
from kb.models import Document, KbTracker, KnowledgeBase, KnowledgeBaseLink, TrackerRow
from kb.tracker_reference_config import save
from kb.tracker_reference_tools import ReferenceSession, TOOLS, VISION
from kb.tracker_record_research import extract_record, returned


class TrackerReferenceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("source-owner")
        def lib(slug):
            return KnowledgeBase.objects.create(slug=slug, name=slug, created_by=self.user, visibility="individual")
        self.library, self.source = lib("reports"), lib("repairs")
        self.tracker = KbTracker.objects.create(kb=self.library, enabled=True, fields=[{"label":"Total"}])
        self.table = KbTracker.objects.create(kb=self.source, enabled=True, fields=[{"label":"Asset"},{"label":"Amount"}])
        self.doc = Document.objects.create(kb=self.source, status="completed", original_name="A.txt",
                                           md_content="Asset code P27 belongs to pump A.")

    def test_read_then_filter_and_aggregate_only_selected_source(self):
        for code, value in (("P27",3),("P27",4),("P28",100)):
            TrackerRow.objects.create(tracker=self.table,status="done",values={"Asset":code,"Amount":value})
        self.tracker = save(self.tracker,self.user,{"documents":[str(self.doc.pk)],"trackers":[str(self.source.pk)]})
        local = Document.objects.create(kb=self.library,status="completed",original_name="inspection.txt",md_content="pump A")
        flow = []
        def model(system,data,**kwargs):
            flow.append(1)
            back = returned(data)
            if len(flow)==1:
                self.assertIn(self.doc.md_content,str(data))   # a selected document is given up front
                return {"calls":[{"tool":"search","source":"D1","query":"pump A"}]}
            if len(flow)==2:
                hit = back[-1]["result"]["candidates"][0]["id"]
                return {"calls":[{"tool":"read","source":"D1","ids":[hit]}]}
            if len(flow)==3:
                self.assertIn("P27",str(back[-1]["result"]))
                return {"calls":[{"tool":"query_tracker","source":"T1","filters":[{"field":"Asset","value":"P27"}],
                                  "metrics":[{"op":"sum","field":"Amount","as":"total"}]}]}
            total = back[-1]["result"]
            self.assertEqual(float(total["result"]["groups"][0]["metrics"]["total"]),7)
            read = next(n for n in back if n.get("tool")=="read")["result"][0]["id"]   # the D1 passage it read
            return {"done":True,"updates":[{"field":"Total","value":7,"evidence":[read,total["id"]],
                                            "quotes":{read:"P27"}}]}
        with patch("kb.tracker_record_research.invoke",side_effect=model):
            values,refs = extract_record(self.tracker,None,local,self.tracker.fields,seed="pump A")
        self.assertEqual(values,{"Total":7})
        self.assertEqual([r["kind"] for r in refs["Total"]],["passage","tracker"])
        self.assertEqual(self.tracker.rows.count(),0)

    def test_graph_relation_is_independent_of_manual_link(self):
        a,b = sorted((self.library,self.source), key=lambda kb:kb.pk)
        manual = KnowledgeBaseLink.objects.create(left=a,right=b,summary="Existing link")
        tr = save(self.tracker,self.user,{"documents":[str(self.doc.pk)]})
        self.assertTrue(any(edge["basis"] == "tracker_reference" and not edge["can_edit"]
                            for edge in graph_state(self.user)["links"]))
        save(tr,self.user,{},version=tr.reference_version)
        self.assertFalse(tr.reference_links.exists())
        self.assertTrue(KnowledgeBaseLink.objects.filter(pk=manual.pk,summary="Existing link").exists())

    def test_shared_target_cannot_publish_from_private_source(self):
        self.user.is_superuser = True
        self.user.save()
        self.library.visibility = "shared"
        self.library.save()
        with self.assertRaises(ValueError):
            save(self.tracker,self.user,{"documents":[str(self.doc.pk)]})

    def test_pdf_tool_sees_only_pages_of_this_report(self):
        doc = Document.objects.create(kb=self.library,status="completed",original_name="Bound.pdf",file="bound.pdf")
        tracker = save(self.tracker,self.user,{"pdf_images":True})
        def model(system, data, **kwargs):
            if system == VISION:
                self.assertEqual([p for p,_ in kwargs["images"]],[3])
                return {"pages":[{"page":3,"observation":"蓝色印章"}]}
            if data["results"]:
                return {"done":True}
            return {"calls":[{"tool":"inspect_pdf","source":"P1","pages":[1 if not data["errors"] else 3]}]}
        with patch("kb.tracker_reference_tools.PdfPages") as pdf, patch("kb.config.llm_settings",return_value={"vision":True}), patch("kb.tracker_reference_tools.invoke",side_effect=model):
            pages = pdf.return_value.__enter__.return_value
            pages.__len__.return_value=5
            pages.render.return_value=b"page"
            found = ReferenceSession(tracker).collect({}, [doc], report={"page":3,"end_page":4})
            pages.render.assert_called_once_with(2,image_format="JPEG",max_side=1440)
        self.assertEqual(found[0]["ref"],{"kind":"pdf_page","doc_id":str(doc.pk),"page":3})

