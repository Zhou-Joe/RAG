"""Live tracker reference relationships before and after persistence."""
from contextlib import contextmanager
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import Document, KbTracker, KnowledgeBase


class TrackerReferenceGraphTests(StaticLiveServerTestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user('reference-graph')
        self.client.force_login(owner)

        def library(name):
            return KnowledgeBase.objects.create(name=name, slug=name.lower(), is_folder=True,
                                                visibility='individual', created_by=owner)

        self.target, self.manuals, self.inventory = map(library, ('Inspections', 'Manuals', 'Inventory'))
        self.tracker = KbTracker.objects.create(kb=self.target, enabled=True, fields=[{'label': 'Result'}])
        KbTracker.objects.create(kb=self.manuals, enabled=True, fields=[{'label': 'Asset'}])
        for part in ('motor', 'pump'):
            child = KnowledgeBase.objects.create(name=part, slug=part, parent=self.manuals)
            Document.objects.create(kb=child, original_name=part + '.pdf', file_type='pdf',
                                    md_content='Replacement schedule', status='completed')

    @contextmanager
    def browser_page(self, path):
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={'width': 1440, 'height': 900}, reduced_motion='reduce')
                page.set_default_timeout(6000)
                page.context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'url': self.live_server_url,
                                           'value': cookie}])
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.goto(self.live_server_url + path)
                yield page
                self.assertEqual(errors, [])
            finally:
                browser.close()

    def open_references(self, page):
        page.locator('.tracker-manage summary').click()
        page.locator('[data-open-references]').click()
        panel = page.locator('[data-tracker-references]')
        expect(panel.locator('[data-ref-pdf]')).to_be_enabled()
        return panel

    def choose(self, panel, name):
        panel.locator('[data-ref-options]').get_by_role('button', name=name, exact=True).click()

    def test_preview_groups_folder_files_and_tracker_before_saving_then_restores_links(self):
        with self.browser_page(reverse('kb:tracker', args=[self.target.slug])) as page:
            saves = []
            path = reverse('kb:tracker_reference_options')
            page.on('request', lambda r: saves.append(r.url)
                    if r.method == 'POST' and urlsplit(r.url).path == path else None)
            panel = self.open_references(page)
            graph = panel.locator('[data-ref-graph]')
            expect(graph).to_be_visible()
            self.assertGreater(graph.bounding_box()['x'], panel.locator('.tr-body').bounding_box()['x'])
            expect(graph.locator('[data-ref-graph-target]')).to_contain_text(self.target.name)
            sources = graph.locator('[data-ref-graph-sources] [data-source-id]')
            count = graph.locator('[data-ref-graph-count]')
            manuals = graph.locator(f'[data-source-id="{self.manuals.pk}"]')
            inventory = graph.locator(f'[data-source-id="{self.inventory.pk}"]')
            panel.locator('[data-ref-pdf]').check()
            expect(sources).to_have_count(0)
            expect(count).to_have_text('0')
            self.choose(panel, self.manuals.name)
            self.choose(panel, 'motor.pdf')
            expect(manuals).to_have_attribute('data-state', 'added')
            self.choose(panel, 'pump.pdf')
            panel.locator('[data-ref-add-table]').click()
            expect(sources).to_have_count(1)
            expect(count).to_have_text('1')
            expect(manuals).to_have_attribute('data-document-count', '2')
            expect(manuals).to_contain_text('追踪表')
            panel.locator('[data-ref-back]').click()
            self.choose(panel, self.inventory.name)
            panel.locator('[data-ref-add-library]').click()
            expect(inventory).to_have_attribute('data-state', 'added')
            expect(sources).to_have_count(2)
            panel.locator('.tr-source').filter(has_text='motor.pdf').get_by_role('button').click()
            expect(manuals).to_have_attribute('data-document-count', '1')
            self.assertEqual(saves, [])
            panel.locator('[data-ref-save]').click()
            expect(inventory).to_have_attribute('data-state', 'saved')
            self.assertEqual(len(saves), 1)

            page.reload()
            self.open_references(page)
            expect(sources).to_have_count(2)
            expect(manuals).to_have_attribute('data-state', 'saved')
            expect(manuals).to_have_attribute('data-document-count', '1')
            panel.locator('.tr-source').filter(has_text='pump.pdf').get_by_role('button').click()
            expect(manuals).to_have_attribute('data-state', 'changed')
            expect(manuals).to_contain_text('追踪表')
            panel.locator('.tr-source').filter(has_text=self.inventory.name).get_by_role('button').click()
            expect(inventory).to_have_attribute('data-state', 'removed')
            expect(count).to_have_text('1')
            self.assertEqual(len(saves), 1)
            panel.locator('[data-ref-save]').click()
            expect(inventory).to_have_count(0)
            self.assertEqual(len(saves), 2)
        self.assertEqual(list(self.tracker.reference_links.values_list('library_id', flat=True)), [self.manuals.pk])

    def test_creation_graph_follows_draft_name_and_removing_the_last_reference(self):
        with self.browser_page(reverse('kb:manage_list')) as page:
            page.locator('#openKbCreate').click()
            page.locator('[name=purpose][value=records]').check()
            page.locator('#kbCreateNext').click()
            panel = page.locator('[data-tracker-references][data-create]')
            panel.locator('summary').click()
            page.locator('#kbCreateName').fill('New audit')
            graph = panel.locator('[data-ref-graph]')
            expect(graph.locator('[data-ref-graph-target]')).to_contain_text('New audit')
            self.choose(panel, self.manuals.name)
            self.choose(panel, 'pump.pdf')
            node = graph.locator(f'[data-source-id="{self.manuals.pk}"]')
            expect(node).to_have_attribute('data-state', 'added')
            panel.locator('.tr-source').get_by_role('button').click()
            expect(node).to_have_count(0)
            page.locator('#kbCreateCancel').click()
        self.assertFalse(KnowledgeBase.objects.filter(name='New audit').exists())
