from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.models import KnowledgeBase, KnowledgeBaseGroup


class PersonalCatalogGroupsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("group-user")
        self.peer = get_user_model().objects.create_user("group-peer")
        self.public = KnowledgeBase.objects.create(name="Shared library", slug="group-public")
        self.mine = KnowledgeBase.objects.create(name="My library", slug="group-own", visibility="individual", created_by=self.user)
        self.secret = KnowledgeBase.objects.create(name="Private library", slug="group-other", visibility="individual", created_by=self.peer)
        self.client.force_login(self.user)
        self.create = reverse("kb:group_create")
        self.home = reverse("kb:manage_list")

    def test_private_multi_membership_and_non_destructive_removal(self):
        for name in ["Equipment", "Projects"]:
            self.assertEqual(self.client.post(self.create, {"name":name, "libraries":[self.public.pk,self.mine.pk]}).status_code,302)
        group = KnowledgeBaseGroup.objects.get(user=self.user,name="Projects")
        url = reverse("kb:group_edit", args=[group.pk])
        page = self.client.get(self.home, {"group":group.pk})
        self.assertEqual({k.pk for k in page.context["group_libraries"]}, {self.mine.pk,self.public.pk})
        self.assertNotContains(page, self.secret.name)
        self.client.force_login(self.peer)
        self.assertEqual(self.client.get(self.home, {"group":group.pk}).status_code,404)
        self.assertEqual(self.client.post(url, {"action":"delete","revision":1}).status_code,404)
        self.client.force_login(self.user)
        self.client.post(url, {"name":"Reports", "libraries":[self.public.pk],"revision":1})
        group.refresh_from_db()
        self.assertEqual(group.name,"Reports")
        self.assertEqual(list(group.libraries.values_list("pk",flat=True)), [self.public.pk])
        self.client.post(url, {"action":"delete","revision":group.revision})
        self.assertFalse(KnowledgeBaseGroup.objects.filter(pk=group.pk).exists())
        self.assertTrue(KnowledgeBase.objects.filter(pk=self.public.pk).exists())
        self.assertEqual(KnowledgeBaseGroup.objects.get().libraries.count(),2)

    def test_group_cannot_grant_access_and_respects_later_revocation(self):
        self.client.post(self.create, {"name":"Cannot create", "libraries":[self.secret.pk]})
        self.assertFalse(KnowledgeBaseGroup.objects.exists())
        self.client.post(self.create, {"name":"Personal", "libraries":[self.public.pk]})
        group = KnowledgeBaseGroup.objects.get()
        self.public.visibility="individual"; self.public.created_by=self.peer
        self.public.save()
        self.assertEqual(self.client.get(self.home, {"group":group.pk}).context["group_libraries"], [])
