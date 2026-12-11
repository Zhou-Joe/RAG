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
from kb.models import Conversation, KnowledgeBase, KnowledgeBasePin, KnowledgeFeed, SharePointSource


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

    def test_navigation_and_direct_access_share_the_same_permissions(self):
        self.client.force_login(self.user)
        catalogue = reverse('kb:manage_list')
        self.assertNotContains(self.client.get(catalogue), 'data-nav-dashboard')
        self.assertEqual(self.client.get(reverse('dashboard:index')).status_code, 403)
        blocked = self.client.get(reverse('kb:feeds'), {'kb':self.visible.slug})
        self.assertEqual(blocked.status_code, 403)
        self.assertNotContains(blocked, 'id="feedPage"', status_code=403)
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.assertContains(self.client.get(catalogue), 'data-nav-dashboard')
        self.assertEqual(self.client.get(reverse('dashboard:index')).status_code, 200)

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
    def workspace(self, width, *, threads=(), user=None):
        if user is None:
            user = get_user_model().objects.create_user("workspace-browser")
        for thread in threads:
            Conversation.objects.create(user=user, thread_id=thread, title=thread.upper())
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

    def test_filtered_latest_batch_drives_projection_analysis_and_export(self):
        from openpyxl import load_workbook
        from django.utils import timezone
        from kb.models import FeedRun, KbTracker
        user = get_user_model().objects.create_user("scope-owner")
        kb = KnowledgeBase.objects.create(name="园区客流" * 20, slug="scope-visits", created_by=user,
                                          visibility="individual", category="business", is_folder=True)
        feed = KnowledgeFeed.objects.create(kb=kb, created_by=user, mode="push", name="园区客流")
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "区域"}, {"label":"客流"}])
        for day in range(2):
            run = FeedRun.objects.create(feed=feed, status="completed", finished_at=timezone.now())
            for name in ["剧场", "花园"]:
                tracker.rows.create(feed=feed, feed_run=run, external_id=f"{name}-{day}", status="done",
                                    values={"区域": name, "客流":day+1})
        with self.workspace(320, user=user) as (page, _):
            page.goto(self.live_server_url + reverse("kb:feeds") + "?kb=" + kb.slug)
            expect(page.locator("#feedFilter")).to_have_value(kb.slug)
            self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
            page.goto(self.live_server_url + reverse("kb:manage_detail", args=[kb.slug]))
            expect(page.locator("#feedKbMatchCount")).to_contain_text("2 ")
            page.locator("#feedKbSearch").fill("剧场")
            page.locator("#feedKbFilters button[type=submit]").click()
            expect(page.locator("#feedKbMatchCount")).to_contain_text("1 ")
            advanced = page.locator("#feedAdvancedFilters")
            expect(advanced).to_be_hidden()
            page.locator("#feedKbFilters [data-tracker-filter-toggle]").click()
            expect(advanced).to_be_visible()
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 321)
            page.locator("#feedKbFilters [data-tracker-filter-toggle]").click()
            expect(page.locator("#feedKbDeleteSelected")).to_be_hidden()
            page.locator(".fkd-row-select").first.check()
            expect(page.locator("#feedKbDeleteSelected")).to_be_visible()
            page.locator(".fkd-row-select").first.uncheck()
            expect(page.locator("#feedKbDeleteSelected")).to_be_hidden()
            page.locator("#trackerLayout [data-mode-picker]").select_option("group")
            expect(page.locator("[data-view-table] tbody tr")).to_have_count(1)
            page.locator("[data-analysis-link]").click()
            expect(page.locator("#feedKbSummaryBody td").last).to_have_text("1")
            expect(page.locator("#analysisContextResults")).to_contain_text("剧场")
            self.assertIn(str(run.pk), page.url)
            with page.expect_download() as pending:
                page.locator("#feedKbExport").click()
            with pending.value.path().open("rb") as file:
                book=load_workbook(file, read_only=True)
                try:
                    self.assertEqual(list(book.active.values)[1][1], 1)
                finally:
                    book.close()
            page.locator("#analysisContext a").click()
            expect(page.locator("#feedKbSummaryBody td").last).to_have_text("4")

    def test_scope_switch_preserves_both_drafts_and_local_files(self):
        user = get_user_model().objects.create_user("scope-chat")
        kb = KnowledgeBase.objects.create(name="Drafts", slug="drafts", visibility="individual", created_by=user)
        with self.workspace(390, user=user) as (page, _):
            page.goto(self.live_server_url + reverse("kb:manage_detail", args=[kb.slug]))
            page.locator("#ragChatLauncher").click()
            chat = page.frame_locator("#ragChatFrame")
            expect(chat.locator("#chatGlobal")).to_be_visible()
            chat.locator("#input").fill("Global draft")
            chat.locator("#chatAttachmentPicker").set_input_files({
                "name":"global.txt", "mimeType":"text/plain", "buffer":b"local attachment"})
            page.locator("#ragChatClose").click()
            page.locator('.page-actions a[href*="scope_kb="]').click()
            expect(chat.locator("#chatSourceName")).to_have_text(kb.name)
            expect(chat.locator("#input")).to_have_value("")
            chat.locator("#input").fill("Scoped draft")
            chat.locator("#clearChatSource").click()
            expect(chat.locator("#input")).to_have_value("Global draft")
            expect(chat.locator("#chatAttachmentPending")).to_contain_text("global.txt")
            page.locator("#ragChatClose").click()
            page.locator('.page-actions a[href*="scope_kb="]').click()
            expect(chat.locator("#input")).to_have_value("Scoped draft")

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

    def test_library_rows_wrap_names_and_keep_page_actions_across_screen_sizes(self):
        owner = get_user_model().objects.create_user("catalog-reader")
        prefix = "上海度假区主题乐园运营管理部景点设施年度维护与安全巡检记录及各区域设备整改复核工作汇总与历史归档资料"
        first, second = [
            KnowledgeBase.objects.create(name=prefix + suffix, slug=slug, created_by=owner,
                                         visibility="individual", is_folder=True)
            for suffix, slug in [("（第一版）", "catalog-first"), ("（第二版）", "catalog-second")]
        ]
        shared = KnowledgeBase.objects.create(name="OperationsReference" * 4 + "FY2026",
                                              slug="catalog-shared", is_folder=True)

        def assert_name_fits(title, name, width):
            expect(title).to_have_text(name)
            lines, fits = title.evaluate("""element => {
                const box = element.getBoundingClientRect();
                const range = document.createRange();
                range.selectNodeContents(element.querySelector("a") || element);
                const lines = [...range.getClientRects()];
                return [lines.length, lines.every(line => line.left >= box.left - 1 &&
                    line.right <= box.right + 1 && line.top >= box.top - 1 && line.bottom <= box.bottom + 1)];
            }""")
            self.assertTrue(fits, f"Clipped library name at {width}px: {name}")
            if width <= 390:
                self.assertGreater(lines, 1)

        with self.workspace(1280, user=owner) as (page, _):
            page.goto(self.live_server_url + reverse("kb:manage_list"))
            actions = page.locator(".page-head .page-actions")
            expect(actions.locator("a, button")).to_have_text(["个人 AI 服务", "自动任务", "＋ 新建知识库"])
            for width in (1280, 768, 390, 320):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": 850})
                    for kb in (first, second):
                        card = page.locator(f'#kbManualGrid [data-slug="{kb.slug}"]')
                        assert_name_fits(card.locator(".kb-list-identity strong"), kb.name, width)
                    public_name = page.locator(".public-list").get_by_role("link", name=shared.name, exact=True)
                    assert_name_fits(public_name, shared.name, width)
                    rows = page.locator("#kbManualGrid .kb-list-card")
                    upper, lower = [row.bounding_box() for row in rows.all()]
                    self.assertAlmostEqual(upper["x"], lower["x"], delta=1)
                    self.assertAlmostEqual(upper["width"], lower["width"], delta=1)
                    self.assertGreaterEqual(lower["y"], upper["y"] + upper["height"] - 1)
                    self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)

            row = page.locator(f'[data-slug="{first.slug}"]')
            row.get_by_role("button").press("Enter")
            pinned = page.locator("#kbFavoriteGrid").get_by_role("button")
            expect(pinned).to_have_attribute("aria-pressed", "true")
            expect(pinned).to_be_focused()
            expect(page.locator("#kbManualGrid").get_by_role("link", name=first.name)).to_have_count(0)

            page.locator("#openKbCreate").click()
            page.locator('#kbPurposeStep input[value="documents"]').check()
            page.locator("#kbCreateNext").click()
            page.locator("#kbCreateName").fill("设备维护手册")
            page.locator("#kbCreateSubmit").click()
            expect(page.get_by_role("link", name="设备维护手册", exact=True)).to_be_focused()

            page.goto(self.live_server_url)
            for width in (320, 1280):
                page.set_viewport_size({"width": width, "height": 850})
                assert_name_fits(page.locator(".home-pinned-list b"), first.name, width)
            page.locator(".home-pinned-list a").press("Enter")
            expect(page).to_have_url(self.live_server_url + reverse("kb:manage_detail", args=[first.slug]))

    def test_catalog_grid_remembers_view_and_source_icons_across_sections(self):
        owner = get_user_model().objects.create_user("catalog-views")
        personal = {"visibility": "individual", "is_folder": True, "created_by": owner}
        manual = KnowledgeBase.objects.create(name="设备操作与维护手册" * 9, slug="manual", **personal)
        drive = KnowledgeBase.objects.create(name="OperationsReference" * 5, slug="drive", purpose="sharepoint", **personal)
        site = KnowledgeBase.objects.create(name="公共项目文档", slug="site", is_folder=True)
        for kb, provider in [(site, "sharepoint"), (drive, "onedrive")]:
            SharePointSource.objects.create(kb=kb, provider=provider, enabled=True)
        engine = KnowledgeBase.objects.create(name="每日采集", slug="engine", category="business", **personal)
        KnowledgeFeed.objects.create(kb=engine, name=engine.name, created_by=owner)

        with self.workspace(1280, user=owner) as (page, _):
            page.goto(self.live_server_url + reverse("kb:manage_list"))
            picker = page.get_by_role("radiogroup", name="知识库视图")
            row_option = picker.get_by_role("radio", name="列表", exact=True)
            grid_option = picker.get_by_role("radio", name="网格", exact=True)
            expect(row_option).to_be_checked()
            rows = page.locator("#kbManualGrid article")
            shared = page.locator(".public-list li").filter(has_text=site.name)
            header_actions = page.locator(".page-head .page-actions").bounding_box()
            for mode in ("list", "grid"):
                with self.subTest(mode=mode):
                    if mode == "grid":
                        row_option.focus()
                        row_option.press("ArrowRight")
                        expect(grid_option).to_be_checked()
                    expect(rows.filter(has_text=manual.name).locator(".kb-list-glyph use")).to_have_attribute("href", "#i-book-open-text")
                    expect(rows.filter(has_text=drive.name).locator(".kb-list-glyph use")).to_have_attribute("href", "#i-onedrive")
                    expect(rows.filter(has_text=drive.name)).to_contain_text("OneDrive 文件夹")
                    expect(shared.locator(".kb-list-glyph use")).to_have_attribute("href", "#i-sharepoint")
                    expect(shared).to_contain_text("SharePoint 文件夹")
                    expect(page.locator("#kbBusinessGrid .kb-auto-glyph")).to_be_visible()
                    expect(shared.get_by_role("img", name="已启用自动更新")).to_be_visible()
                    expect(page.locator("#kbBusinessGrid").get_by_role("img", name="已启用自动更新")).to_be_visible()
                    expect(rows.filter(has_text=drive.name).get_by_role("img", name="已启用自动更新")).to_be_visible()
                    expect(rows.filter(has_text=manual.name).locator(".kb-update-icon")).to_have_count(0)
                    first, second = [row.bounding_box() for row in rows.all()]
                    if mode == "grid":
                        self.assertEqual(first["y"], second["y"])
                        self.assertGreater(second["x"], first["x"])
                    else:
                        self.assertGreater(second["y"], first["y"])
                    self.assertEqual(page.locator(".page-head .page-actions").bounding_box(), header_actions)

            page.reload()
            expect(grid_option).to_be_checked()
            for width in (768, 390, 320):
                page.set_viewport_size({"width": width, "height": 848})
                self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
                titles_fit = rows.locator("strong").evaluate_all("""titles => titles.every(title => {
                    const range = document.createRange(), box = title.getBoundingClientRect();
                    range.selectNodeContents(title.querySelector("a"));
                    const lines = [...range.getClientRects()];
                    return lines.length > 1 && lines.every(line => line.left >= box.left - 1 &&
                        line.right <= box.right + 1 && line.bottom <= box.bottom + 1);
                })""")
                self.assertTrue(titles_fit, f"Grid clipped a library name at {width}px")

            rows.filter(has_text=drive.name).get_by_role("button").click()
            pinned = page.locator("#kbFavoriteGrid article").filter(has_text=drive.name)
            expect(pinned.locator(".kb-list-glyph use")).to_have_attribute("href", "#i-onedrive")
            expect(pinned.get_by_role("img", name="已启用自动更新")).to_be_visible()
            expect(pinned.get_by_role("button")).to_have_attribute("aria-pressed", "true")
            expect(grid_option).to_be_checked()
            picker.get_by_text("列表", exact=True).click()
            page.reload()
            expect(row_option).to_be_checked()
            page.goto(self.live_server_url)
            expect(page.locator(".home-pinned-list").get_by_role("img", name="已启用自动更新")).to_be_visible()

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

    def test_mobile_chat_separates_drafts_and_recovers_a_rejected_first_turn(self):
        with self.workspace(390, threads=("a", "b")) as (page, _):
            page.set_viewport_size({"width":390, "height":844})
            page.goto(self.live_server_url + reverse("kb:ask") + "?embed=1&conv=a")
            composer = page.locator("#input")
            expect(page.locator("#convTitle")).to_have_text("A")
            composer.fill("Draft for A")
            page.locator("#chatAttachmentPicker").set_input_files(
                {"name":"a.txt","mimeType":"text/plain","buffer":b"Private draft A"})
            def switch(key):
                page.locator("#histBtn").click()
                page.locator(f'.conv-item[data-thread="{key}"] .conv-title').click()
                expect(page.locator("#convTitle")).to_have_text(key.upper())
            switch("b")
            expect(composer).to_have_value("")
            expect(page.locator("#chatAttachmentPending")).to_be_hidden()
            composer.fill("Draft for B")
            switch("a")
            expect(composer).to_have_value("Draft for A")
            expect(page.locator("#chatAttachmentPending")).to_contain_text("a.txt")
            switch("b")
            expect(composer).to_have_value("Draft for B")
            expect(page.locator("#chatAttachmentPending")).to_be_hidden()

            page.locator("#histBtn").click()
            page.locator("#newChatBtn").click()
            composer.fill("First question")
            page.route("**/kb/stream/", lambda route: route.fulfill(status=503, body="busy"))
            page.locator("#sendBtn").click()
            expect(page.locator("#chatAttachmentError")).to_contain_text("503")
            expect(composer).to_have_value("First question")
            expect(page.locator(".rag-chat-welcome")).to_be_visible()
            expect(page.locator(".conv-item")).to_have_count(2)
            expect(page.locator("#sendBtn")).to_be_enabled()
            page.unroute("**/kb/stream/")
            requests = []
            def accept(route):
                requests.append(parse_qs(route.request.post_data))
                route.fulfill(content_type="text/event-stream",
                              body='event: attachments\ndata: {"message_id":5,"attachments":[]}\n\nevent: done\ndata: {}\n\n')
            page.route("**/kb/stream/", accept)
            page.locator("#chatAttachmentError button").click()
            expect(page.locator(".conv-item")).to_have_count(3)
            expect(page.locator(".msg.user")).to_have_attribute("data-message-id", "5")
            expect(composer).to_have_value("")
            self.assertEqual([req["message"] for req in requests], [["First question"]])

    def test_mobile_reader_can_leave_and_resume_following_a_streamed_answer(self):
        with self.workspace(390) as (page, _):
            page.set_viewport_size({"width":390, "height":844})
            page.add_init_script("""const originalFetch=window.fetch;
                window.fetch=(url,...args) => {
                  if (!String(url).endsWith('/kb/stream/')) return originalFetch(url,...args);
                  return Promise.resolve(new Response(new ReadableStream({start(controller) {
                    const encoder = new TextEncoder();
                    window.emitToken = text => controller.enqueue(encoder.encode(
                      'event: token\\ndata: ' + JSON.stringify({text}) + '\\n\\n'));
                  }}), {headers:{'Content-Type':'text/event-stream'}}));
                };""")
            page.goto(self.live_server_url + reverse("kb:ask") + "?embed=1&new=1")
            page.locator("#input").fill("Read a long answer")
            page.locator("#sendBtn").click()
            page.wait_for_function("typeof emitToken === 'function'")
            page.evaluate("""() => {
              window.renderCount = 0;
              const parse = marked.parse;
              marked.parse = (...args) => { renderCount++; return parse(...args); };
              for (let i = 0; i < 160; i++) emitToken('Paragraph.\\n\\n');
            }""")
            messages = page.locator("#messages")
            expect(messages.locator(".answer p")).to_have_count(160)
            self.assertLess(page.evaluate("renderCount"), 160)
            messages.evaluate("el => { el.scrollTop = 0; }")
            jump = page.locator("#chatJumpLatest")
            expect(jump).to_be_visible()
            page.evaluate("emitToken('Final paragraph.')")
            expect(messages.locator(".answer")).to_contain_text("Final paragraph.")
            self.assertLess(messages.evaluate("el => el.scrollTop"), 2)
            jump.click()
            expect(jump).to_be_hidden()
            self.assertLess(messages.evaluate("el => el.scrollHeight-el.clientHeight-el.scrollTop"), 2)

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
