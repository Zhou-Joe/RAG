from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import get_script_prefix, reverse, set_script_prefix


class TeamsInformationPagesTests(TestCase):
    pages = (
        ("teams_overview", "/teams/", "在 Teams 使用 EnGenie", "EnGenie for Teams"),
        ("teams_privacy", "/teams/privacy/", "隐私说明", "Privacy notice"),
        ("teams_terms", "/teams/terms/", "使用条款", "Terms of use"),
    )

    def test_public_read_only_pages(self):
        for name, path, title, _ in self.pages:
            with self.subTest(path=path):
                self.assertEqual(reverse(name), path)
                response = self.client.get(path)
                self.assertContains(response, f"<h1>{title}</h1>")
                self.assertContains(response, f'href="{path}" aria-current="page"', count=1)
                self.assertContains(response, '<meta name="robots" content="noindex,nofollow">')
                if name == "teams_overview":
                    self.assertContains(response, reverse("accounts:profile") + "#teams-chat")
                    self.assertNotContains(response, "内部评审草案")
                else:
                    self.assertContains(response, "内部评审草案")
                self.assertEqual(self.client.post(path).status_code, 405)

    def test_language_switch_and_no_user_or_query_details(self):
        user = get_user_model().objects.create_user(username="private-user-xyz", email="private@example.org")
        self.client.force_login(user)
        self.client.cookies["fos_language"] = "en"
        for _, path, zh, en in self.pages:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertContains(response, f"<h1>{en}</h1>")
                self.assertNotContains(response, user.username)
                self.assertNotContains(response, user.email)
                response = self.client.get(path, {"lang": "zh", "other": "private-query-xyz"})
                self.assertContains(response, f"<h1>{zh}</h1>")
                self.assertNotContains(response, "private-query-xyz")
                self.assertContains(response, 'href="/teams/privacy/?lang=zh"')
                self.assertContains(self.client.get(path, {"lang": "en"}), 'href="/teams/terms/?lang=en"')

    @override_settings(FORCE_SCRIPT_NAME="/uc12", MYID_DOOR=True)
    def test_prefixed_deployment_navigation(self):
        self.addCleanup(set_script_prefix, get_script_prefix())
        set_script_prefix("/uc12/")
        response = self.client.get("/teams/")
        for _, path, _, _ in self.pages:
            self.assertContains(response, f'href="/uc12{path}"')
        self.assertContains(response, f'href="{reverse("accounts:profile")}#teams-chat"')
