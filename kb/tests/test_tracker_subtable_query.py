"""Detail rows retain the authority, business time and visibility of their parent."""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from langchain_core.messages import AIMessage, ToolMessage

from kb.agent import _build_agent
from kb.chat_scope import resolve
from kb.models import Document, KbTracker, KnowledgeBase, KnowledgeFeed, TrackerDetail, TrackerRow
from kb.tests.test_tracker_query import PlannedTrackerModel
from kb.tracker_prompt import tracker_headers
from kb.tracker_query import TrackerQuery, validate_snapshot
from kb.tracker_reference_queries import TableSource
from kb.tracker_subtables import configure, infer_fields, save_configuration


class Fixtures:
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user('report-owner')
        self.client.force_login(self.user)
        self.kb = KnowledgeBase.objects.create(name='报告', slug='reports', visibility='individual', created_by=self.user)
        self.spec = {'label': '指标', 'type': 'subtable', 'date_field': '体检日期',
                     'fields': [{'label': k, 'type': 'number' if k == '数值' else 'text'}
                                for k in ['指标名称', '数值', '单位']]}
        self.fields = [{'label': '体检日期'}, {'label': '姓名'}, self.spec]
        self.tracker = KbTracker.objects.create(kb=self.kb, fields=self.fields, enabled=True)
        self.doc = Document.objects.create(kb=self.kb, original_name='demo.pdf', status='completed')
        self.entries = [{'指标名称':'TG','数值':1.2,'单位':'mmol/L'}, {'指标名称':'TC','数值':3,'单位':'mmol/L'}]
        self.row = self.tracker.rows.create(document=self.doc, status='done', values={
            '体检日期':'2024-12-25','姓名':'样例甲','指标':json.dumps(self.entries)})
        self.scope = KnowledgeBase.objects.filter(pk=self.kb.pk)
        self.query = TrackerQuery(lambda kb: kb.pk == self.kb.pk, source_libraries=self.scope)
        self.params = {'kb_slug': self.kb.slug, 'subtable':'指标'}


class DetailQueries(Fixtures, TestCase):
    def test_headers_preview_and_filtered_lookup(self):
        header = tracker_headers(self.kb, self.scope)
        spec = header['tables'][0]['subtables'][0]
        self.assertEqual(spec['date_field'], '体检日期')
        self.assertEqual(spec['inherits'], ['体检日期','姓名'])
        self.assertEqual(spec['fields']['数值'], 'number')
        self.assertNotIn('样例甲', str(header))
        self.assertNotIn('指标', self.query.lookup(kb_slug='reports')['columns'])
        self.assertNotIn('TG', str(self.query.preview(kb_slug='reports')))
        self.assertEqual(self.query.lookup(kb_slug='reports',query='TG')['total_matched'],0)
        self.assertEqual(self.query.preview(kb_slug='reports')['tables'][0]['subtables'], ['指标'])
        preview = self.query.preview(**self.params)['tables'][0]
        self.assertEqual(preview['row_count'], 2)
        self.assertEqual(preview['data_from'], preview['data_to'])
        data = self.query.lookup(**self.params, query="tg", filters=[{'field':'姓名','value':'样例甲'},
            {'field':'$parent_id','value':self.row.pk}, {'field':'体检日期','op':'gte','value':'2024-01-01'}])
        self.assertEqual(data['total_matched'], 1)
        self.assertEqual(data['rows'][0]['parent_id'], self.row.pk)
        self.assertEqual(data['rows'][0]['values']['数值'], 1.2)
        self.assertEqual(data['rows'][0]['document_name'], 'demo.pdf')
        data = self.query.lookup(**self.params, metrics=[{'op':'distinct_count','field':'$parent_id'}])
        self.assertEqual(data['groups'][0]['metrics']['distinct_count'],1)

    def test_chat_recovers_only_unambiguous_detail_columns_and_can_replay(self):
        for args in ({"columns": ["姓名", "数值"]}, {"subtable": "指标", "columns": ["指标", "数值"]}):
            data = json.loads(self.query.call("lookup", kb_slug=self.kb.slug, **args))
            self.assertEqual(data["applied_query"]["subtable"], "指标")
            self.assertTrue(validate_snapshot(self.query.evidence[-1], self.user))
        ambiguous = {**self.spec, "label": "其他指标"}
        self.tracker.fields = [*self.fields, ambiguous]
        self.tracker.save(update_fields=["fields"])
        for columns in (["数值"], ["指标", "其他指标"]):
            result = json.loads(self.query.call("lookup", kb_slug=self.kb.slug, columns=columns))
            self.assertIn("subtable", result["error"])
        result = json.loads(self.query.call("lookup", kb_slug=self.kb.slug, columns=["指标"],
                                            filters=[{"field": "$row_id", "value": self.row.pk}]))
        self.assertIn("$parent_id", result["error"])

    def test_scope_replay_approval_and_editing(self):
        self.query.call('lookup', **self.params)
        snapshot = self.query.evidence[-1]
        self.assertTrue(validate_snapshot(snapshot, self.user))
        restricted = TrackerQuery(lambda kb: True, row_scope=Q(pk=-1))
        self.assertEqual(restricted.lookup(**self.params)['total_matched'],0)
        self.tracker.rows.update(status='proposed', proposed_values={'指标':'[{"指标名称":"new"}]'})
        self.assertEqual(self.query.lookup(**self.params)['total_matched'],0)
        self.tracker.rows.update(status='done', values={'姓名':'样例乙','指标':[{'指标名称':'new','数值':5}]})
        data = self.query.lookup(**self.params)
        self.assertEqual(data['total_matched'],1)
        self.assertEqual(data['rows'][0]['values']['姓名'],'样例乙')
        self.assertFalse(validate_snapshot(snapshot,self.user))
        self.doc.status = Document.Status.DISABLED
        self.doc.save(update_fields=['status'])
        self.assertEqual(self.query.lookup(**self.params)['total_matched'],0)
        self.row.delete()
        self.assertFalse(TrackerDetail.objects.exists())

    def test_mixed_units_and_parent_scope(self):
        row = self.tracker.rows.create(status='done',values={'指标':[
            {'指标名称':'TG','数值':25,'单位':'mg/dL','姓名':'not a parent','未配置':'not visible'}]})
        self.assertNotIn('姓名',row.details.get().values)
        self.assertNotIn('未配置',row.details.get().values)
        metric = [{'op':'avg','field':'数值'}]
        with self.assertRaisesRegex(ValueError, '单位'):
            self.query.lookup(**self.params, metrics=metric)
        totals = self.query.lookup(**self.params, metrics=metric,group_by=[{'field':'单位'}])
        self.assertEqual(totals['total_groups'],2)
        self.kb.category='business'
        self.kb.active_fields=['姓名']
        self.kb.save(update_fields=['category','active_fields'])
        with self.assertRaises(ValueError):
            self.query.lookup(**self.params)
        self.assertNotIn('subtables', tracker_headers(self.kb,self.scope)['tables'][0])

    def test_legacy_dictionary_backfill_and_reference_lookup(self):
        raw = [{'label':f['label']} for f in self.fields]
        save_configuration(self.tracker,raw,'')
        self.assertFalse(self.row.details.exists())
        values = {'指标':json.dumps({'TG':1,'TC':4}), '体检日期':'2026-10-20'}
        self.tracker.rows.update(values=values)
        self.assertEqual(infer_fields(self.tracker.rows,'指标')[-1],{'label':'数值','type':'number'})
        fields = configure(raw,json.dumps([self.spec]))
        save_configuration(self.tracker,fields,'')
        self.assertEqual(self.row.details.count(),2)
        source = TableSource(self.query,self.tracker)
        self.assertIn('指标',source.describe()['subtables'])
        self.assertIn('体检日期',source.describe({'subtable':'指标'})['fields'])
        summary, applied = source.lookup({'subtable':'指标','filters':[{'field':'指标名称','op':'eq','value':'TG'}],
                                           'metrics':[{'op':'avg','field':'数值'}]})
        self.assertEqual(summary['groups'][0]['metrics']['avg'],1)
        self.assertEqual(applied['subtable'],'指标')

    def test_legacy_mismatch_does_not_rewrite_or_index_partial_results(self):
        from kb.tracker_subtables import normalize_detail
        invalid = '[{"指标名称":"A","数值":1},{"oldName":"B"}]'
        self.tracker.rows.update(values={'指标': invalid})
        self.assertFalse(self.row.details.exists())
        self.tracker.rows.update(values={'指标':'[{"指标名称":"valid"},"legacy text"]'})
        self.assertFalse(self.row.details.exists())
        with self.assertRaises(ValueError):
            normalize_detail('{"TG":2.3}', {'label':'指标','fields':[{'label':'数值'}]})

    def test_detail_suggestion_is_explicit_and_manager_scoped(self):
        url = reverse('kb:subtable_suggest')
        body = {'kb_slug':'reports','parents':['体检日期','姓名'],'label':'指标','instruction':'提取所有指标'}
        with patch('kb.tracker_sheets.invoke', return_value={'fields':self.spec['fields']}) as invoke:
            response = self.client.post(url, body, content_type='application/json')
            self.assertEqual(response.json()['fields'],self.spec['fields'])
            self.client.force_login(get_user_model().objects.create_user('outsider'))
            self.assertEqual(self.client.post(url, body, content_type='application/json').status_code,404)
            invoke.assert_called_once()


class ChatDetails(Fixtures, TransactionTestCase):
    def test_one_request_with_preloaded_schema(self):
        args = {**self.params, 'columns':['姓名','数值'], 'filters':[{'field':'指标名称','op':'eq','value':'TG'}]}
        model = PlannedTrackerModel(responses=[
            AIMessage(content='', tool_calls=[{'id':'lookup','name':'tracker_lookup','args':args}]),
            AIMessage(content='查询完成')])
        evidence = []
        with patch('kb.agent._get_llm',return_value=model):
            agent = _build_agent('reports','detail-query',{},5,None,relationship_user_id=self.user.pk,
                                 search_scope={'kb':'reports'},evidence=evidence)
            result = agent.invoke({'messages':[{'role':'user','content':'查一下 TG'}]})
        calls = [m for m in result['messages'] if isinstance(m,ToolMessage)]
        self.assertEqual(len(calls),1)
        self.assertTrue(calls[0].content.startswith("{"),calls[0].content)
        self.assertEqual(json.loads(calls[0].content)['rows'][0]['values'],{'姓名':'样例甲','数值':1.2})
        self.assertTrue(validate_snapshot(evidence[0],self.user))


class AutomatedDetailChat(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("feed-owner")
        self.kb = KnowledgeBase.objects.create(name="设备台账", slug="parts", category="business",
                                               is_folder=True, visibility="individual", created_by=self.user)
        feed = KnowledgeFeed.objects.create(kb=self.kb, mode="push", name="设备", created_by=self.user)
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {"label": "设备"}, {"label": "配件", "type": "subtable", "fields": [
                {"label": "名称", "type": "text"}, {"label": "数量", "type": "number"}]}])
        self.row = tracker.rows.create(feed=feed, external_id="A1", status="done",
            values={"设备": "A", "配件": json.dumps([{"名称": "螺栓", "数量": n} for n in range(1, 31)])})
        tracker.rows.create(feed=feed, external_id="B1", status="done",
            values={"设备": "B", "配件": json.dumps([{"名称": "螺栓", "数量": 500}])})

    def ask(self, question, tool, args, row=None):
        scope = resolve(self.user, self.kb.slug, row)
        evidence = []
        model = PlannedTrackerModel(responses=[
            AIMessage(content="", tool_calls=[{"id": "lookup", "name": tool, "args": args}]),
            AIMessage(content="查询完成")])
        with patch("kb.agent._get_llm", return_value=model):
            agent = _build_agent(self.kb.slug, "detail-query", {}, 5, None, relationship_user_id=self.user.pk,
                                 allowed_kb_slugs=scope.slugs(self.user), search_scope=scope.public(),
                                 catalog_question=question, evidence=evidence)
            result = agent.invoke({"messages": [{"role": "user", "content": question}]})
        calls = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].content.startswith("{"), calls[0].content)
        data = json.loads(calls[0].content)
        self.assertNotIn("error", data)
        self.assertTrue(validate_snapshot(evidence[0], self.user))
        return data

    def test_lookup_using_parent_and_detail_filters(self):
        data = self.ask("设备 A 的配件子表中数量超过 28 的有哪些？", "tracker_lookup", {
            "kb_slug": self.kb.slug, "subtable": "配件", "columns": ["设备", "名称", "数量"],
            "filters": [{"field": "设备", "op": "eq", "value": "A"},
                        {"field": "数量", "op": "gt", "type": "number", "value": 28}]})
        self.assertEqual(data["total_matched"], 2)
        self.assertEqual({r["parent_id"] for r in data["rows"]}, {self.row.pk})
        self.assertCountEqual([r["values"]["数量"] for r in data["rows"]], [29, 30])

    def test_record_chat_aggregates_all_detail_pages_without_sibling_rows(self):
        data = self.ask("这条记录的配件按名称统计有几项，数量合计多少？", "read_record_fields", {
            "subtable": "配件", "group_by": [{"field": "名称"}],
            "metrics": [{"op": "count"}, {"op": "sum", "field": "数量"}]}, self.row.pk)
        self.assertEqual(data["groups"][0]["metrics"], {"count": 30, "sum": 465})

    def test_record_chat_accepts_the_detail_name_as_a_column_without_losing_scope(self):
        data = self.ask("查看这条记录的配件", "read_record_fields", {"columns": ["设备", "配件"]}, self.row.pk)
        self.assertEqual(data["total_matched"], 30)
        self.assertEqual({r["parent_id"] for r in data["rows"]}, {self.row.pk})
        self.assertEqual(data["rows"][0]["values"]["名称"], "螺栓")

    def test_library_chat_resolves_a_selected_subtable_and_preserves_parent_filters(self):
        data = self.ask("列出设备 B 的配件", "tracker_lookup", {
            "kb_slug": self.kb.slug, "columns": ["设备", "配件"],
            "filters": [{"field": "设备", "op": "eq", "value": "B"}]})
        self.assertEqual(data["total_matched"], 1)
        self.assertEqual(data["rows"][0]["values"], {"设备": "B", "名称": "螺栓", "数量": 500})
