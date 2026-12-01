"""Permissions, keyboard navigation and cross-frame actions of the shared workspace."""
import re
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import Conversation, KnowledgeBase, KnowledgeBasePin


class PaletteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("workspace-reader")
        other = get_user_model().objects.create_user("other-reader")
        cls.pinned = KnowledgeBase.objects.create(name="Z pinned", slug="pinned", created_by=cls.user)
        KnowledgeBasePin.objects.create(kb=cls.pinned, user=cls.user)
        cls.visible = KnowledgeBase.objects.create(name="A library", slug="visible", description="x" * 90 + " needle")
        KnowledgeBase.objects.create(name="Child", slug="child", parent=cls.visible)
        private = KnowledgeBase.objects.create(name="Private needle", slug="private", visibility="individual", created_by=other)
        Conversation.objects.create(user=cls.user, thread_id="old", title="Earlier needle")
        Conversation.objects.create(user=cls.user, thread_id="recent")
        Conversation.objects.create(user=cls.user, thread_id="inaccessible", title="Secret needle", kb=private)
        Conversation.objects.create(user=other, thread_id="other", title="Other needle")

    def test_suggestions_and_home_respect_current_user(self):
        url = reverse("kb:palette")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual([r["name"] for r in response.json()["libraries"]], ["Z pinned", "A library"])
        self.assertEqual([r["thread"] for r in response.json()["conversations"]], ["recent", "old"])
        home = self.client.get("/")
        self.assertContains(home, "Earlier needle")
        self.assertContains(home, "Z pinned")
        self.assertNotContains(home, "Secret needle")
        self.assertNotContains(home, "Other needle")

    def test_search_before_limits_includes_match_in_long_description(self):
        self.client.force_login(self.user)
        with patch("kb.palette_views.LIBRARY_LIMIT", 1), patch("kb.palette_views.CONVERSATION_LIMIT", 1):
            result = self.client.get(reverse("kb:palette"), {"q": "needle"}).json()
        self.assertEqual([r["name"] for r in result["libraries"]], ["A library"])
        self.assertIn("needle", result["libraries"][0]["hint"])
        self.assertEqual([r["thread"] for r in result["conversations"]], ["old"])


class ShellBrowserTests(StaticLiveServerTestCase):
    @contextmanager
    def workspace(self, width):
        user = get_user_model().objects.create_user("workspace-browser")
        self.client.force_login(user)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={"width": width, "height": 848}, reduced_motion="reduce")
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
                page = context.new_page()
                page.set_default_timeout(6000)
                page.goto(self.live_server_url)
                yield page, user
            finally:
                browser.close()

    def test_mobile_drawer_palette_and_focus_return(self):
        with self.workspace(390) as (page, _):
            menu = page.locator("#navToggle")
            menu.click()
            expect(page.locator("#drawerClose")).to_be_focused()
            self.assertTrue(page.locator("main").evaluate("(el) => el.inert"))
            page.locator(".side-search").click()
            query = page.get_by_role("combobox")
            expect(query).to_be_focused()
            expect(menu).to_have_attribute("aria-expanded", "false")
            query.fill("graph")
            query.press("ArrowDown")
            self.assertTrue(query.get_attribute("aria-activedescendant"))
            query.press("Escape")
            expect(menu).to_be_focused()
            self.assertFalse(page.locator("main").evaluate("(el) => el.inert"))
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)

    def test_desktop_preferences_and_docked_navigation(self):
        with self.workspace(1440) as (page, _):
            page.locator("#sideCollapse").click()
            page.locator("#userMenuBtn").click()
            page.locator("#userMenu [data-language-toggle]").click()
            expect(page.locator("html")).to_have_attribute("lang", "en")
            page.locator("#userMenuBtn").click()
            page.locator("#userMenu [data-theme-toggle]").click()
            theme = page.locator("html").get_attribute("data-theme")
            page.locator("#nav a[data-rag-chat-page]").click()
            expect(page.locator("#ragAssistant")).to_have_class(re.compile(r"\bis-docked\b"))
            expect(page.locator("html")).to_have_class(re.compile(r"\bside-rail\b"))
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            expect(page.frame_locator("#ragChatFrame").locator("#input")).to_be_visible()
            page.frame_locator("#ragChatFrame").locator("#input").press("Control+k")
            expect(page.get_by_role("combobox")).to_be_focused()

    def test_create_library_action_opens_the_dialog_after_navigation(self):
        with self.workspace(1280) as (page, _):
            page.keyboard.press("Control+k")
            page.get_by_role("combobox").fill("新建知识库")
            page.get_by_role("option", name="新建知识库", exact=True).click()
            expect(page.locator("#kbCreateDialog")).to_be_visible()
            self.assertEqual(page.url, self.live_server_url + reverse("kb:manage_list"))

    def test_home_question_starts_once_without_overwriting_a_draft(self):
        with self.workspace(1280) as (page, user):
            page.evaluate("(uid) => sessionStorage.setItem('rag-ask-'+uid, 'previous-thread')", user.pk)
            sent = []

            def reply(route):
                sent.append(parse_qs(route.request.post_data))
                route.fulfill(content_type="text/event-stream", body="event: done\ndata: {}\n\n")

            page.route("**/kb/stream/", reply)
            question = page.locator("#homeQ")
            question.fill("泵站多久巡检一次？")
            with page.expect_request("**/kb/stream/"):
                question.press("Enter")
            expect(question).to_have_value("")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["message"], ["泵站多久巡检一次？"])
            self.assertNotEqual(sent[0]["thread_id"], ["previous-thread"])
            composer = page.frame_locator("#ragChatFrame").locator("#input")
            composer.fill("未发送的草稿")
            page.locator("#ragChatClose").click()
            question.fill("第二个问题")
            question.press("Enter")
            expect(composer).to_have_value("未发送的草稿")
            expect(page.frame_locator("#ragChatFrame").get_by_text("问题已保留。", exact=False)).to_be_visible()
            expect(question).to_have_value("第二个问题")
            self.assertEqual(len(sent), 1)
