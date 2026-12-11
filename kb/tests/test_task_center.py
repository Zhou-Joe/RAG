"""The task center lists only accessible tasks, with details fetched on demand."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.models import FeedReportDelivery, FeedReportPlan, FeedRun, KbTracker, KnowledgeBase, KnowledgeFeed


class TaskCenterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user('owner', is_staff=True)
        cls.other = get_user_model().objects.create_user('other', is_staff=True)
        cls.kb = KnowledgeBase.objects.create(name='Reports', slug='reports', created_by=cls.owner, is_folder=True)
        cls.feed = KnowledgeFeed.objects.create(kb=cls.kb, name=cls.kb.name, created_by=cls.owner,
                                                url='https://example.test/private-path')
        cls.tracker = KbTracker.objects.create(kb=cls.kb, enabled=False)
        cls.result = KnowledgeBase.objects.create(name='Forecast', slug='forecast', created_by=cls.owner,
                                                  visibility='individual')
        output = KbTracker.objects.create(kb=cls.result, enabled=True)
        spec = {'kind': 'report', 'columns': [{'field': 'private column', 'label': 'Value'}], 'schedule': {'mode': 'manual'}}
        cls.documents = FeedReportPlan.objects.create(tracker=cls.tracker, created_by=cls.owner,
                                                       document_based=True, spec=spec)
        cls.tracked = FeedReportPlan.objects.create(tracker=cls.tracker, created_by=cls.owner, spec=spec)
        cls.report = FeedReportPlan.objects.create(feed=cls.feed, created_by=cls.owner, spec=spec)
        cls.analysis = FeedReportPlan.objects.create(tracker=output, created_by=cls.owner, writes_tracker=True,
                                                     spec={'instructions': 'private prompt'})
        FeedRun.objects.create(feed=cls.feed, status='completed')
        for plan in (cls.documents, cls.report, cls.analysis):
            FeedReportDelivery.objects.create(plan=plan, status='failed', error='private failure', request_key='run')
            FeedReportDelivery.objects.create(plan=plan, status='preview', request_key='preview')

    def setUp(self):
        self.client.force_login(self.owner)
        self.endpoint = reverse('kb:feed_state')

    def center(self, **kwargs):
        return self.client.get(self.endpoint, {'center': 1, **kwargs})

    def test_all_categories_and_live_history_links(self):
        page = self.client.get(reverse('kb:feeds'))
        self.assertContains(page, 'id="newTaskMenu"')
        self.assertContains(page, 'data-automation-open')
        response = self.center()
        for private in ('private column', 'private-path', 'private prompt', 'private failure'):
            self.assertNotContains(response, private)
        tasks = {row['id']: row for row in response.json()['tasks']}
        self.assertEqual(len(tasks), 5)
        self.assertEqual(tasks[str(self.feed.pk)]['last_status'], 'completed')
        self.assertEqual(tasks[str(self.documents.pk)]['source'], 'documents')
        self.assertIn('edit', tasks[str(self.documents.pk)])
        self.assertNotIn('edit', tasks[str(self.tracked.pk)])
        self.assertEqual(tasks[str(self.analysis.pk)]['kind'], 'analysis')
        for plan in (self.documents, self.report, self.analysis):
            self.assertEqual(tasks[str(plan.pk)]['last_status'], 'failed')
        delivery = self.center(plan=self.report.pk).json()
        self.assertEqual(delivery['runs']['items'][0]['error'], 'private failure')
        self.assertEqual(len(delivery['runs']['items']), 1)
        self.assertEqual(self.center(plan=self.documents.pk).status_code, 404)
        self.assertEqual(self.center(collection=self.feed.pk).json()['feed']['url'], self.feed.url)
        self.assertEqual(self.center(collection='invalid').status_code, 404)

    def test_distinct_delivery_labels_recheck_field_visibility(self):
        self.tracker.fields = [{'label': 'Temperature'}, {'label': 'Pressure'}]
        self.tracker.save()
        self.kb.category = 'business'
        self.kb.save()
        def make_plan(title, field):
            return FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.owner, spec={
                'kind': 'report', 'title': title, 'columns': [{'field': field, 'label': field}]})
        morning = make_plan('Morning', 'Temperature')
        audit = make_plan('Pressure audit', 'Pressure')
        self.report.spec = {**self.report.spec, 'title': 'Pressure feed', 'columns': [{'field': 'Pressure', 'label': 'Pressure'}]}
        self.report.save()
        activity = reverse('kb:tracker_delivery_activity', args=[self.kb.slug, audit.pk])
        self.assertContains(self.center(), 'Pressure audit')
        self.assertEqual(self.client.get(activity).json()['report']['title'], 'Pressure audit')
        self.kb.active_fields = ['Temperature']
        self.kb.save()
        response = self.center()
        self.assertNotContains(response, 'Pressure audit')
        self.assertNotContains(response, 'Pressure feed')
        self.assertNotContains(self.center(plan=self.report.pk), 'Pressure feed')
        self.assertNotContains(self.center(collection=self.feed.pk), 'Pressure feed')
        self.assertEqual(self.client.get(self.endpoint).json()['feeds'][0]['report']['title'], self.kb.name)
        hidden = self.client.get(activity)
        self.assertNotContains(hidden, 'Pressure audit')
        self.assertEqual(hidden.json()['report']['title'], self.kb.name)
        rows = {row['id']: row for row in response.json()['tasks']}
        self.assertEqual(rows[str(morning.pk)]['name'], 'Morning · Reports')
        self.assertEqual(rows[str(audit.pk)]['name'], f'Reports · #{audit.pk.hex[:8]}')
        duplicate = make_plan('Morning', 'Temperature')
        labels = {row['id']: row['name'] for row in self.center().json()['tasks']}
        for plan in (morning, duplicate):
            self.assertEqual(labels[str(plan.pk)], f'Morning · Reports · #{plan.pk.hex[:8]}')

    def test_filter_and_read_only_access(self):
        self.assertEqual(len(self.center(kb='reports').json()['tasks']), 4)
        self.assertEqual(len(self.center(kb='forecast').json()['tasks']), 1)
        self.assertEqual(self.client.get(reverse('kb:feeds'), {'kb':'forecast'}).status_code, 200)
        self.client.force_login(self.other)
        rows = self.center().json()['tasks']
        self.assertEqual([row['id'] for row in rows], [str(self.feed.pk)])
        self.assertFalse(rows[0]['can_edit'])
        self.assertNotIn('edit', rows[0])
        detail = self.center(collection=self.feed.pk).json()['feed']
        self.assertNotIn('url', detail)
        self.assertNotIn('report', detail)
        for plan in (self.report, self.analysis, self.documents):
            self.assertEqual(self.center(plan=plan.pk).status_code, 404)
        self.assertEqual(self.client.get(reverse('kb:feeds'), {'kb':'forecast'}).status_code, 403)

    def test_polling_does_not_load_history_per_task(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as baseline:
            self.center()
        for _ in range(15):
            FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.owner, document_based=True)
        with CaptureQueriesContext(connection) as expanded:
            rows = self.center().json()['tasks']
        self.assertEqual(len(rows), 20)
        self.assertEqual(len(expanded), len(baseline))
