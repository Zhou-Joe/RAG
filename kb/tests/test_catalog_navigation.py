"""Group navigation keeps the catalog controls, history and chat alive."""
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import KnowledgeBase, KnowledgeBaseGroup


class CatalogFragmentTests(TestCase):
    def test_group_fragment_checks_visibility_and_omits_the_page_shell(self):
        owner = get_user_model().objects.create_user("catalog-owner")
        other = get_user_model().objects.create_user("catalog-peer")
        group = KnowledgeBaseGroup.objects.create(user=owner, name="Favourites")
        mine = KnowledgeBase.objects.create(name="Owner manual", slug="owner", visibility="individual", created_by=owner)
        hidden = KnowledgeBase.objects.create(name="Other manual", slug="other", visibility="individual", created_by=other)
        group.libraries.add(mine, hidden)
        self.client.force_login(owner)
        home = reverse("kb:manage_list")
        params = {"_fragment": "catalog", "group": group.pk}
        response = self.client.get(home, params)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertContains(response, 'id="kbCatalogPanel"', count=1)
        self.assertContains(response, 'data-slug="owner"')
        self.assertNotContains(response, hidden.name)
        self.assertNotContains(response, "<script")
        self.assertNotContains(response, "kbCreateDialog")
        self.client.force_login(other)
        self.assertEqual(self.client.get(home, params).status_code, 404)
        edit = reverse("kb:group_edit", args=[group.pk])
        self.assertEqual(self.client.post(edit, {"action": "delete", "revision": 1},
                                          HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 404)
        self.assertTrue(KnowledgeBaseGroup.objects.filter(pk=group.pk).exists())


class CatalogNavigationTests(StaticLiveServerTestCase):
    def setUp(self):
        user = get_user_model().objects.create_user("catalog-user")
        self.client.force_login(user)
        self.groups = []
        for name in ("Alpha", "Beta"):
            kb = KnowledgeBase.objects.create(name=name + " manual", slug=name.lower(), is_folder=True,
                                               visibility="individual", created_by=user)
            group = KnowledgeBaseGroup.objects.create(user=user, name=name)
            group.libraries.add(kb)
            self.groups.append(group)
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = pw.chromium.launch(**launch_options())
        self.addCleanup(browser.close)
        page = self.page = browser.new_page(viewport={"width": 1280, "height": 840}, reduced_motion="reduce")
        page.set_default_timeout(6000)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
        self.home = self.live_server_url + reverse("kb:manage_list")
        page.goto(self.home)
        page.evaluate("window.initialFilter = document.querySelector('#catalogFilter')")
        self.tabs = page.locator(".kb-group-tab")
        self.panel = page.locator("#kbCatalogPanel")

    def expect_group(self, key=""):
        expect(self.panel).to_have_attribute("data-group", key)
        params = parse_qs(urlsplit(self.page.url).query)
        self.assertEqual(params.get("group", [""])[0], key)
        self.assertNotIn("_fragment", params)
        self.assertTrue(self.page.evaluate("window.initialFilter === document.querySelector('#catalogFilter')"))
        expect(self.page.locator('#kbCreateForm [name=catalog_group]')).to_have_value(key)

    def test_switch_and_history_preserve_filters_view_and_chat(self):
        page = self.page
        page.locator("#ragChatLauncher").click()
        chat = page.frame_locator("#ragChatFrame").locator("#input")
        chat.fill("Unsent draft")
        page.locator("#ragChatClose").click()
        search = page.locator("#catalogFilter input")
        search.fill("Alpha")
        page.locator('#catalogFilter [data-by=origin]').select_option("upload")
        page.locator("#kbCatalogViews label").last.click()
        page.locator(".kb-groups").get_by_text("Alpha", exact=True).press("Enter")
        self.expect_group(str(self.groups[0].pk))
        expect(page.locator(".kb-group-tab[aria-current]")).to_be_focused()
        expect(page.locator("#kbGroupSection .kb-name-link")).to_have_text("Alpha manual")
        page.locator(".kb-groups").get_by_text("Beta", exact=True).click()
        self.expect_group(str(self.groups[1].pk))
        expect(page.locator("#catalogNoMatch")).to_be_visible()
        page.locator("#catalogFilter button").click()
        expect(page.locator("#kbGroupSection .kb-name-link")).to_be_visible()
        page.go_back()
        self.expect_group(str(self.groups[0].pk))
        expect(search).to_have_value("Alpha")
        expect(page.locator('#catalogFilter [data-by=origin]')).to_have_value("upload")
        page.go_forward()
        self.expect_group(str(self.groups[1].pk))
        expect(search).to_have_value("")
        expect(page.locator("#kbCatalogGrid")).to_be_checked()
        page.locator("#ragChatLauncher").click()
        expect(chat).to_have_value("Unsent draft")

    def test_mobile_group_save_create_pin_rename_and_delete(self):
        page = self.page
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator('[data-group-open="new"]').click()
        name = page.locator("#groupName")
        save = page.locator("#kbGroupDialog button[type=submit]")
        name.fill("Alpha")
        save.click()
        expect(page.locator("#kbGroupDialog [role=alert]")).to_be_visible()
        name.fill("Team")
        page.locator("#kbGroupDialog [name=libraries]").first.check()
        save.click()
        expect(page.locator(".kb-group-tab[aria-current]")).to_have_text("Team")
        group = self.panel.get_attribute("data-group")
        self.assertTrue(group.isdigit())
        self.expect_group(group)
        page.locator("#openKbCreate").click()
        page.locator('#kbPurposeStep input[value="documents"]').check()
        page.locator("#kbCreateNext").click()
        page.locator("#kbCreateName").fill("Team handbook")
        page.locator("#kbCreateSubmit").click()
        expect(page.locator("#kbGroupSection .kb-name-link")).to_have_count(2)
        expect(page.locator("#kbGroupSection")).to_contain_text("Team handbook")
        pin = page.locator("#kbGroupSection .kb-pin-toggle").first
        pin.click()
        expect(pin).to_have_attribute("aria-pressed", "true")
        edit = page.locator('[data-group-open="edit"]')
        edit.click()
        name.fill("Updated team")
        save.click()
        expect(page.locator(".kb-group-tab[aria-current]")).to_have_text("Updated team")
        self.expect_group(group)
        edit.click()
        page.locator("[data-delete-group]").click()
        page.locator('dialog[open] form[method=dialog] button[type=submit]').click()
        self.expect_group()
        expect(page.locator("#kbFavoriteSection .kb-pin-toggle")).to_have_count(1)
        expect(page.locator("#kbCatalogPanel")).to_contain_text("Team handbook")
        expect(self.tabs).to_have_count(3)

    def test_latest_click_wins_and_failed_load_can_retry_in_place(self):
        page = self.page
        delayed = []
        page.route("**/*_fragment=catalog*", lambda route: delayed.append(route), times=1)
        with page.expect_request(lambda req: "_fragment=catalog" in req.url):
            page.locator(".kb-groups").get_by_text("Alpha", exact=True).click()
        page.locator(".kb-groups").get_by_text("Beta", exact=True).click()
        self.expect_group(str(self.groups[1].pk))
        delayed[0].abort()
        page.route("**/*_fragment=catalog*", lambda route: route.fulfill(status=503), times=1)
        self.tabs.first.click()
        expect(page.locator("#catalogError")).to_be_visible()
        self.expect_group(str(self.groups[1].pk))
        page.locator("#catalogError button").click()
        self.expect_group()
        expect(page.locator("#catalogError")).to_be_hidden()

    def test_unavailable_group_and_expired_session(self):
        page = self.page
        page.route("**/*_fragment=catalog*", lambda route: route.fulfill(status=404), times=1)
        with page.expect_response(lambda response: response.url.endswith("_fragment=catalog")):
            self.tabs.nth(1).click()
        expect(self.panel).not_to_have_attribute("aria-busy", "true")
        self.expect_group()
        page.context.clear_cookies()
        self.tabs.nth(2).click()
        expect(page.locator("#catalogError a")).to_be_visible()
        expect(self.panel).to_be_hidden()
        expect(page.locator("#openKbCreate")).to_be_disabled()
