import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from kb import digest_documents, digest_libraries as engine, feed_reports
from kb.models import Document, FeedReportPlan, KbTracker, KnowledgeBase


class DigestDocumentEngineTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('digest-reader')
        self.source = KnowledgeBase.objects.create(name='Costs', slug='source-cost', created_by=self.user,
                                                   visibility='individual', is_folder=True)
        self.child = KnowledgeBase.objects.create(name='Files', slug='source-files', parent=self.source)
        self.other = KnowledgeBase.objects.create(name='Hours', slug='source-hours', created_by=self.user,
                                                  visibility='individual')
        self.libraries = [self.source, self.other]
        self.key = str(self.source.pk)
        self.doc = Document.objects.create(kb=self.child, original_name='costs.pdf', status='completed',
                                           md_content='A costs 9')
        self.selected = {self.key: [str(self.doc.pk)]}

    def plan(self, selected):
        return engine.create_plan(self.user, self.libraries, 'Monthly', 'Compare', ['Result'], 1,
                                  '0 8 * * *', 'Asia/Shanghai', document_ids=selected)

    def test_pinned_old_files_only_even_with_tracker_and_unselected_changes(self):
        table = KbTracker.objects.create(kb=self.source, enabled=True, fields=[{'label': 'Hidden'}])
        table.rows.create(status='done', values={'Hidden': 'unrelated'})
        other = KbTracker.objects.create(kb=self.other, enabled=True, fields=[{'label': 'Hours'}])
        other.rows.create(status='done', values={'Hours': 4})
        extra = Document.objects.create(kb=self.child, original_name='more.txt', status='completed',
                                        md_content='A costs 3')
        ignored = Document.objects.create(kb=self.child, original_name='skip.txt', status='completed',
                                          md_content='unrelated')
        Document.objects.filter(pk=self.doc.pk).update(created_at=timezone.now() - timedelta(days=500))
        plan = self.plan({self.key: [str(self.doc.pk), str(extra.pk), str(self.doc.pk)]})
        self.assertCountEqual(plan.spec['document_ids'][self.key], [str(self.doc.pk), str(extra.pk)])
        observed = []

        def extract(prompt, data, **kwargs):
            observed.append(data['name'])
            return {'rows': [{'values': dict(zip(engine.DOC_FIELDS, ['A', 'cost', data['document'], 'USD'])),
                              'source_line': 1}]}

        def analyze(messages, **kwargs):
            self.assertNotIn('unrelated', messages[-1]['content'])
            costs, hours = json.loads(messages[-1]['content'])['sources']
            self.assertEqual(costs['document_count'], 2)
            self.assertEqual(hours['rows'][0][1], 4)
            Document.objects.filter(pk=ignored.pk).update(md_content='unrelated update')
            return '{"rows":[{"Result":12}]}', 'test'

        with patch('kb.report_documents.invoke', side_effect=extract), \
                patch('kb.digest_libraries.infer_digest', side_effect=analyze):
            run = feed_reports.send(plan)
        self.assertEqual(run.status, 'accepted', run.error)
        self.assertCountEqual(observed, [self.doc.original_name, extra.original_name])
        self.assertEqual(plan.tracker.rows.get().values['Result'], 12)

    def test_wrong_library_or_invalid_selection_fails_closed(self):
        other = Document.objects.create(kb=self.other, status='completed', md_content='unrelated')
        for mapping in ({self.key: []}, {self.key: ['bad']}, {self.key: str(self.doc.pk)},
                        {self.key: [str(other.pk)]}, {str(uuid.uuid4()): [str(self.doc.pk)]}, []):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                self.plan(mapping)
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_many_documents_are_batched_and_never_truncated(self):
        docs = Document.objects.bulk_create([Document(kb=self.child, status='completed', md_content='text',
                                                    original_name=f'{i}.pdf') for i in range(1010)])
        ids = [str(doc.pk) for doc in docs]
        plan = self.plan({self.key: ids})
        self.assertEqual(len(digest_documents.labels(self.user, self.source, ids)), len(ids))
        blocks, _, selected = engine._snapshot(plan, timezone.now())
        self.assertEqual(blocks[0]['document_count'], len(ids))
        self.assertCountEqual(selected[0][0].text_ids, ids)

    def test_disabled_or_field_restricted_files_are_not_read_or_named(self):
        plan = self.plan(self.selected)
        for obj, updates in [(self.source, {'active_fields': ['Selected']}),
                             (self.child, {'active_fields': ['Selected']}),
                             (self.doc, {'status': 'disabled'})]:
            with self.subTest(obj=obj):
                cls = type(obj)
                cls.objects.filter(pk=obj.pk).update(**updates)
                self.assertEqual(digest_documents.labels(self.user, self.source, [str(self.doc.pk)]), {})
                with self.assertRaises(ValueError):
                    engine._snapshot(plan, timezone.now())
                cls.objects.filter(pk=obj.pk).update(**{key: getattr(obj, key) for key in updates})

    def test_only_pinned_worksheet_cells_used_and_rechecked_before_write(self):
        table = KbTracker.objects.create(kb=self.source, enabled=True, fields=[{'label': 'Value'}])
        for label, value in [('selected', 8), ('skip', 999)]:
            sheet = Document.objects.create(kb=self.child, original_name=label + '.xlsx', file_type='xlsx',
                                            status='completed', spreadsheet_mode='rows', md_content='manifest')
            row = table.rows.create(document=sheet, source_sheet='Amounts', source_row=2, status='done',
                                    values={'Value': value})
            if label == 'selected':
                pinned = row
        plan = self.plan({self.key: [str(pinned.document_id)]})

        def edit(messages, **kwargs):
            block = json.loads(messages[-1]['content'])['sources'][0]
            self.assertEqual(block['worksheet_rows'], [['selected.xlsx', 'Amounts', 2, {'Value': 8}]])
            table.rows.filter(pk=pinned.pk).update(values={'Value': 10})
            return '{"rows":[{"Result":8}]}', 'test'

        with patch('kb.report_documents.invoke') as extractor, \
                patch('kb.digest_libraries.infer_digest', side_effect=edit) as model:
            run = feed_reports.send(plan)
        extractor.assert_not_called()
        model.assert_called_once()
        self.assertEqual(run.status, 'failed')
        self.assertIn('来源', run.error)
        self.assertFalse(plan.tracker.rows.exists())
