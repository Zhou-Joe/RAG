from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import KnowledgeBase, StructuredDataset


class SearchFragmentTests(TestCase):
    def test_fragment_uses_same_user_scope_and_markup_as_direct_navigation(self):
        url = reverse("kb:search")
        params = {"q": "K-123", "_fragment": "results"}
        self.assertEqual(self.client.get(url, params).status_code, 302)
        reader = get_user_model().objects.create_user("search-reader")
        other = get_user_model().objects.create_user("search-other")
        self.client.force_login(reader)
        for user in (reader, other):
            kb = KnowledgeBase.objects.create(name=user.username, slug=user.username,
                                              visibility="individual", created_by=user)
            dataset = StructuredDataset.objects.create(kb=kb, name=kb.name, source_name=f"{kb.slug}.csv",
                                                       kind=StructuredDataset.Kind.DRAWING)
            dataset.records.create(drawing_no="K-123", drawing_no_norm="K123")
        with patch("kb.views._semantic_matches", return_value=[]):
            fragment = self.client.get(url, params)
            page = self.client.get(url, {"q": params["q"]})
        self.assertContains(fragment, "search-reader.csv")
        self.assertNotContains(fragment, "search-other.csv")
        self.assertNotContains(fragment, 'id="drawingQuery"')
        self.assertNotContains(fragment, 'id="ragAssistant"')
        self.assertContains(page, fragment.content.decode())


class SearchNavigationTests(StaticLiveServerTestCase):
    def test_search_clear_history_and_late_results_keep_mobile_shell_mounted(self):
        user = get_user_model().objects.create_user("search-browser")
        self.client.force_login(user)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        url = self.live_server_url + reverse("kb:search")
        with sync_playwright() as pw, patch("kb.views._semantic_matches", return_value=[]):
            browser = pw.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie,
                                           "url": self.live_server_url}])
                page.goto(url)
                field = page.locator("#drawingQuery")
                hits = page.locator("#searchResults")
                # Hold an older response until the newer query has finished rendering.
                page.evaluate("""() => {
                    window.originalChat = document.querySelector('#ragAssistant');
                    const request = window.fetch;
                    window.fetch = async (url, options) => {
                        const response = await request(url, options);
                        if (new URL(url, location.href).searchParams.get('q') === 'slow') {
                            const body = await response.text();
                            await new Promise(resolve => window.releaseOld = resolve);
                            return new Response(body);
                        }
                        return response;
                    };
                }""")
                field.fill("slow")
                field.press("Enter")
                page.wait_for_function("typeof window.releaseOld === 'function'")
                query = "泵 + A&B"
                field.fill(query)
                field.press("Enter")
                expect(hits).to_contain_text(query)
                expect(field).to_be_focused()
                page.evaluate("window.releaseOld()")
                self.assertEqual(parse_qs(urlsplit(page.url).query), {"q": [query]})
                expect(hits).to_contain_text(query)
                page.locator("#clearSearch").click()
                expect(hits).to_be_empty()
                expect(field).to_be_focused()
                self.assertEqual(page.url, url)
                page.go_back()
                expect(hits).to_contain_text(query)
                expect(field).to_have_value(query)
                page.go_forward()
                expect(field).to_have_value("")
                expect(hits).to_be_empty()
                page.keyboard.press("Control+k")
                page.get_by_role("combobox").fill("Palette")
                page.get_by_role("option").filter(has_text="综合搜索：Palette").click()
                expect(hits).to_contain_text("Palette")
                expect(field).to_have_value("Palette")
                page.evaluate("window.FOSI18n.setLanguage('en', false)")
                field.fill("Pump <Outlet>")
                field.press("Enter")
                expect(hits).to_contain_text("No results for “Pump <Outlet>”")
                self.assertTrue(page.evaluate("window.originalChat?.isConnected"))
            finally:
                browser.close()
