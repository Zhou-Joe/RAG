from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.models import DEPARTMENT_GENERAL, KbTracker, KnowledgeBase, KnowledgeFeed


class LibraryNavigationTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("library-owner", is_staff=True)
        self.reader = get_user_model().objects.create_user("library-reader")
        self.kb = KnowledgeBase.objects.create(name="Reports", slug="nav-reports", is_folder=True,
                                               department=DEPARTMENT_GENERAL, created_by=self.owner)
        self.home = reverse("kb:manage_detail", args=[self.kb.slug])
        self.tracker = reverse("kb:tracker", args=[self.kb.slug])
        self.analysis = reverse("kb:kb_analysis", args=[self.kb.slug])
        self.delivery = reverse("kb:tracker_delivery", args=[self.kb.slug])
        self.client.force_login(self.owner)

    def nav(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "kb/_library_nav.html")
        nav = response.content.decode().split('<nav class="library-nav"', 1)[1].split('</nav>', 1)[0]
        self.assertEqual(nav.count('aria-current="page"'), 1)
        return nav

    def test_manager_sections_and_tracker_analysis_scope(self):
        nav = self.nav(self.home)
        self.assertIn(f'href="{self.home}" aria-current="page"', nav)
        self.assertIn(self.delivery, nav)
        self.assertIn(f'href="{self.delivery}" aria-current="page"', self.nav(self.delivery))
        self.assertNotIn('id="trkEntry"', nav)
        KbTracker.objects.create(kb=self.kb, enabled=True)
        nav = self.nav(self.tracker)
        self.assertIn(f'href="{self.tracker}" aria-current="page"', nav)
        self.assertIn(f'href="{self.analysis}" data-analysis-link data-library="{self.kb.slug}"', nav)
        self.assertIn(f'href="{self.analysis}" aria-current="page"', self.nav(self.analysis))

    def test_readers_get_only_enabled_tracker_and_no_delivery(self):
        self.client.force_login(self.reader)
        for url in (self.home, self.analysis):
            nav = self.nav(url)
            self.assertNotIn(self.delivery, nav)
            self.assertNotIn('id="trkEntry"', nav)
        KbTracker.objects.create(kb=self.kb, enabled=True)
        for url in (self.home, self.tracker, self.analysis):
            nav = self.nav(url)
            self.assertNotIn(self.delivery, nav)
            self.assertIn(f'href="{self.tracker}"', nav)
        self.assertNotContains(self.client.get(self.home), 'id="kbEditDialog"')

    def test_feed_documents_and_canonical_tracker_links(self):
        self.kb.category = "business"
        self.kb.save()
        feed = KnowledgeFeed.objects.create(kb=self.kb, name="Daily", mode="pull", created_by=self.owner)
        self.assertNotIn(">文档</a>", self.nav(self.home))
        feed.adapter_spec = {"ingest_mode":"documents"}
        feed.save()
        docs = self.home + "?view=documents"
        self.assertIn(f'href="{docs}"', self.nav(self.home))
        self.assertIn(f'id="trkEntry" href="{self.home}"', self.nav(docs))
        self.assertIn(f'id="trkEntry" href="{self.home}"', self.nav(self.analysis))

    def test_spreadsheet_manager_can_open_an_empty_tracker(self):
        self.kb.table_query = True
        self.kb.save()
        self.assertIn(f'href="{self.tracker}"', self.nav(self.home))
        self.assertIn('data-analysis-link', self.nav(self.tracker))
