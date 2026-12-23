from django.test import SimpleTestCase, override_settings
from unittest.mock import patch
from kb.pipeline import _html_table_to_text, _md_for_embedding, _embeddings


class TableQualityTests(SimpleTestCase):
    def test_nested_bom_keeps_original_quantities_and_later_rows(self):
        from types import SimpleNamespace
        from kb.knowledge_rules import read_html_tables
        from kb.original_documents import text_tables
        source = ("表1 BOM\n<table><tr><th>Part</th><th>Qty</th></tr>"
                  "<tr><td>Bolt<table><tr><td>M12</td></tr></table></td><td>8</td></tr>"
                  "<tr><td>Nut</td><td>16</td></tr></table>")
        table, = text_tables(source, "pdf")
        self.assertEqual(table.rows, [["Bolt；M12", "8"], ["Nut", "16"]])
        rendered = _md_for_embedding(source)
        self.assertIn("Nut | 16", rendered)
        result, = read_html_tables({"c": {"text": rendered}}, ["c"], SimpleNamespace(pk=1, md_content=source))
        self.assertFalse(result.issue)
        self.assertEqual(len(result.rows), 2)

    def test_quoted_missing_reordered_attributes_and_headers(self):
        value = '<TABLE class="report"><tr><th>Part</th><th>Interval</th></tr><tr><td class="x" colspan="1" rowspan="1">Valve<br>assembly</td><td>Daily &amp; before use</td></tr></TABLE>'
        result = _md_for_embedding(value)
        self.assertIn('Part | Interval', result)
        self.assertIn('Valve assembly | Daily & before use', result)

    def test_carried_columns_do_not_truncate_last_cell(self):
        value = '<table><tr><td rowspan="2">A</td><td>B</td></tr><tr><td>C</td><td>D</td></tr></table>'
        result = _html_table_to_text(value)
        self.assertIn('A | C | D', result)

    def test_a_span_no_table_can_have_reads_as_one_cell_and_is_reported(self):
        # OCR writes the odd span (bad, 0, -1, 100000). The cell and its text stay; the file is not failed.
        from kb.table_structure import read_table
        for span in ('bad', '0', '-1', '100000'):
            rows, issues = read_table(f'<table><tr><td colspan="{span}">Required fact</td></tr></table>')
            self.assertEqual((rows[0][0]['text'], rows[0][0]['colspan']), ('Required fact', 1))
            self.assertEqual(issues, ['合并单元格跨度异常'])
        self.assertEqual(_html_table_to_text('<table><tr><td colspan="100000">Required fact</td></tr></table>'),
                         'Required fact')
        rows, issues = read_table('<table><tr><td>Sound</td></tr></table>')
        self.assertEqual(issues, [])

    def test_nested_and_truncated_tables_are_read_not_rejected(self):
        from kb.table_structure import damaged_tables, read_table
        rows, issues = read_table('<table><tr><td>Required fact</td>')
        self.assertEqual((rows[0][0]['text'], issues), ('Required fact', ['表格未闭合']))
        # The nested table joins the cell it sits in; the rest of the outer table is still read.
        value = ('<table><tr><td>Outer<table><tr><td>x</td><td>y</td></tr><tr><td>z</td></tr></table>after</td>'
                 '<td>B</td></tr><tr><td>C</td><td>D</td></tr></table>')
        rows, issues = read_table(value)
        self.assertEqual(rows[0][0]['text'], 'Outer；x | y；z；after')
        self.assertEqual([cell['text'] for cell in rows[1]], ['C', 'D'])
        self.assertEqual(issues, ['嵌套表格'])
        self.assertEqual(_html_table_to_text(value), 'Outer；x | y；z；after | B\nC | D')
        self.assertEqual(damaged_tables(f'<p>before</p>{value}<p>after</p>'), 1)
        self.assertEqual(damaged_tables('<table><tr><td>fine</td></tr></table>'), 0)
        self.assertEqual(damaged_tables(''), 0)
        # A nested table where no cell holds it, and a cell outside any row, both keep their text.
        rows, issues = read_table('<table><tr><td>a</td></tr><table><tr><td>i</td></tr></table><td>b</td></table>')
        self.assertEqual([cell['text'] for cell in rows[1]], ['i', 'b'])
        self.assertEqual(issues, ['嵌套表格'])
        rows, issues = read_table('<table><td>loose</td></table>')
        self.assertEqual((rows[0][0]['text'], issues), ('loose', ['单元格不在行内']))

    def test_a_nested_table_is_rendered_whole_and_an_unclosed_one_left_alone(self):
        self.assertEqual(_md_for_embedding('a<table><tr><td>o<table><tr><td>i</td></tr></table></td><td>p</td></tr></table>b'),
                         'ao；i | pb')
        self.assertEqual(_md_for_embedding('a<table><tr><td>o</td><td><table><tr><td>i</td></tr></table></td></tr></table>b'),
                         'ao | ib')
        # No closing tag at all: what follows may not belong to the table, so nothing is read into it.
        self.assertEqual(_md_for_embedding('<table><tr><td>x</td></tr>'), '<table><tr><td>x</td></tr>')
        # A start that nothing closes is not read as a table: it must not hide the tables after it.
        from kb.table_structure import damaged_tables
        phantom = '<table><td>a</td><table><tr><td>i</td></tr></table>tail<table><tr><td>x</td></tr></table>'
        self.assertEqual(_md_for_embedding(phantom), '<table><td>a</td>itailx')
        self.assertEqual(damaged_tables(phantom), 0)

    def test_overflowing_rowspan_degrades_to_flat_cells_not_document_failure(self):
        # MinerU 实测会把 rowspan 写过表尾（2 行表标 rowspan=17）；
        # 嵌入渲染必须降级平铺保内容，不能让整份文档的重建索引失败。
        value = '<table><tr><td rowspan="17">图示：</td><td colspan="4"></td></tr><tr><td>自由度</td><td>X:200-电动</td></tr></table>'
        result = _html_table_to_text(value)
        self.assertIn('图示：', result)
        self.assertIn('自由度 | X:200-电动', result)

    def test_omitted_row_and_cell_end_tags_follow_html_rules(self):
        # MinerU output seen on FL-8B electrical tables: last row lacks </tr>.
        last_row = _html_table_to_text('<table><tr><td>44</td><td>B2</td></tr><tr><td>45</td><td>JB2</td></table>')
        self.assertEqual(last_row, '44 | B2\n45 | JB2')
        cells = _html_table_to_text('<table><tr><td>A<td>B<tr><td>C<td>D</table>')
        self.assertEqual(cells, 'A | B\nC | D')

    @override_settings(EMBEDDING_BATCH_SIZE=16)
    def test_local_endpoint_uses_explicit_safe_batch(self):
        with patch('kb.pipeline.embedding_settings', return_value={'model':'BAAI/bge-m3','base_url':'http://127.0.0.1:8766/v1','api_key':'local','dimensions':1024}):
            self.assertEqual(_embeddings().chunk_size,16)


class QueryPlanTests(SimpleTestCase):
    def test_identifiers_are_not_rewritten(self):
        from kb.query_plan import parse_plan
        self.assertIsNone(parse_plan('{"standalone":"AB-124 interval","action":"new","output":"text","subquestions":[]}', 'AB-123 interval'))

    def test_followup_and_table_request_are_explicit(self):
        from kb.query_plan import parse_plan
        p = parse_plan('{"standalone":"Valve inspection intervals","action":"format","output":"table","subquestions":[]}', '以上整理成表格')
        self.assertEqual(p.action,'format')
        self.assertEqual(p.output,'table')

class GlobalEvaluationTests(SimpleTestCase):
    def test_hit_rank_is_global_not_per_library(self):
        from types import SimpleNamespace
        from kb.eval import run_eval
        q = SimpleNamespace(question='check', expected_source='B.pdf', expected_keyword='daily')
        results = [{'kb_slug':'a','source':'A.pdf','text':'other','score':1},
                   {'kb_slug':'b','source':'B.pdf','text':'daily','score':.9}]
        with patch('kb.eval._doc_libs', return_value=[SimpleNamespace(slug='a',name='A'),SimpleNamespace(slug='b',name='B')]), patch('kb.eval.EvalQuestion.objects.all', return_value=[q]), patch('kb.eval.search_folder', return_value=results):
            report=run_eval()
        self.assertEqual(report['questions'][0]['rank_hit'],2)
        self.assertEqual(report['summary']['hit1'],0)
        self.assertEqual(report['summary']['hit3'],1)
