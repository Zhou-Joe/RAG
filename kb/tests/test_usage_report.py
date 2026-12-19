from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.models import Document, KnowledgeBase


class UsageReportTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user("site-admin", is_staff=True)
        alice = get_user_model().objects.create_user("alice")
        alice.first_name, alice.last_name = "A", "One"
        alice.save()
        bob = get_user_model().objects.create_user("bob")
        get_user_model().objects.create_user("carol")
        mine = KnowledgeBase.objects.create(name="Mine", slug="mine", created_by=alice, visibility="individual")
        # A folder's internal child library is not a library the user created.
        KnowledgeBase.objects.create(name="Child", slug="child", parent=mine, created_by=alice)
        other = KnowledgeBase.objects.create(name="Other", slug="other", created_by=bob)
        KnowledgeBase.objects.create(name="Shared", slug="shared", created_by=bob)
        for kb, uploader, name in ((mine, alice, "a.pdf"), (mine, bob, "b.pdf"), (other, bob, "c.pdf")):
            Document.objects.create(kb=kb, uploaded_by=uploader, original_name=name, file_type="pdf",
                                    status="completed", md_content="private text")

    def test_the_admin_sees_per_user_counts_and_nothing_else(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("kb:settings_usage"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "users": [{"name": "bob", "username": "bob", "libraries": 2, "documents": 2},
                      {"name": "A One", "username": "alice", "libraries": 1, "documents": 1}],
            "libraries": 3, "documents": 3})
        # Neither a library name nor document text leaves with the counts.
        self.assertNotContains(response, "Mine")
        self.assertNotContains(response, "private text")

    def test_only_the_site_admin_can_read_it(self):
        for username in ("carol", "alice"):
            self.client.force_login(get_user_model().objects.get(username=username))
            response = self.client.get(reverse("kb:settings_usage"))
            self.assertEqual(response.status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("kb:settings_usage")).status_code, 302)
