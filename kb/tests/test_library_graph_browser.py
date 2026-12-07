from __future__ import annotations

"""在真实画布上核对建议审核、路径方向与手机只读访问。"""

from contextlib import contextmanager

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import KnowledgeBase, KnowledgeBaseLink


class LibraryGraphBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.editor = get_user_model().objects.create_user("network-editor", is_staff=True)
        self.reader = get_user_model().objects.create_user("network-reader")
        self.manual = KnowledgeBase.objects.create(name="检修手册", slug="manual")
        self.log = KnowledgeBase.objects.create(name="运行台账", slug="operations", category="business",
                                                description="检修周期参阅检修手册。")
        self.report = KnowledgeBase.objects.create(name="故障报告", slug="reports")
        a, b = sorted((self.report, self.log), key=lambda item: item.pk)
        KnowledgeBaseLink.objects.create(left=a, right=b, kind="depends_on", source_is_left=a == self.report)

    @contextmanager
    def page(self, user, width):
        self.client.force_login(user)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={"width": width, "height": 840}, has_touch=width < 600,
                                              reduced_motion="reduce")
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
                page = context.new_page()
                page.set_default_timeout(6000)
                page.goto(self.live_server_url + reverse("kb:graph") + "?focus=operations")
                yield page
            finally:
                browser.close()

    def test_confirm_suggestion_follow_and_reverse_a_typed_path(self):
        with self.page(self.editor, 1280) as page:
            expect(page.locator("#klFocus")).to_have_value("operations")
            expect(page.locator("#klSuggestions")).to_contain_text("的库说明提到了")
            page.get_by_role("button", name="审核建议").click()
            expect(page.locator("#klLeft")).to_have_value("operations")
            expect(page.locator("#klKind")).to_have_value("references")
            expect(page.locator("#klEvidence")).to_be_visible()
            page.locator("#klSwap").click()
            expect(page.locator("#klEvidence")).to_be_hidden()
            page.locator("#klSwap").click()
            page.locator("#klKind").select_option("depends_on")
            expect(page.locator("#klEvidence")).to_be_hidden()
            page.locator("#klKind").select_option("references")
            expect(page.locator("#klEvidence")).to_be_visible()
            page.locator("#klSummary").fill("查阅维护周期")
            page.locator("#klSave").click()
            expect(page.locator("#klDialog")).not_to_be_visible()
            expect(page.locator("#klNeighbors")).to_contain_text("查阅维护周期")
            expect(page.locator("#klEdges [marker-end]")).to_have_count(2)
            page.locator('.kl-edge[data-kind="references"]').press("Enter")
            detail = page.locator("#klEdgePanel")
            expect(detail).to_contain_text("依据已复核")
            expect(detail).to_contain_text("的库说明提到了")
            detail.locator(".kl-endpoint").first.click()
            page.locator("#klStart").select_option("reports")
            page.locator("#klEnd").select_option("manual")
            page.locator("#klDirected").check()
            page.get_by_role("button", name="查找路径", exact=True).click()
            expect(page.locator("#klPath li")).to_have_count(2)
            expect(page.locator(".kl-edge.is-path")).to_have_count(2)
            page.locator("#klStart").select_option("manual")
            page.locator("#klEnd").select_option("reports")
            expect(page.locator("#klPath")).to_contain_text("没有连接")
            page.locator("#klDirected").uncheck()
            expect(page.locator("#klPath li").first).to_contain_text("被引用")
            page.locator('#klNeighbors .kl-connection-row').filter(has_text="查阅维护周期").get_by_text("编辑").click()
            page.locator("#klSwap").click()
            page.locator("#klSave").click()
            expect(page.locator("#klNeighbors")).to_contain_text("被引用")
            page.reload()
            expect(page.locator("#klNeighbors")).to_contain_text("查阅维护周期")

    def test_mobile_reader_browses_backlinks_without_edit_controls(self):
        with self.page(self.reader, 390) as page:
            expect(page.locator("#klFocus")).to_have_value("operations")
            expect(page.locator("#klNeighbors")).to_contain_text("被依赖")
            expect(page.locator("[data-kb-port]")).to_have_count(0)
            expect(page.locator("#klCreate")).not_to_be_visible()
            expect(page.locator("#klSuggestPanel")).not_to_be_visible()
            page.locator("#klNeighbors").get_by_role("button", name="定位").click()
            expect(page.locator("#klFocus")).to_have_value("reports")
            expect(page.locator("#klNeighbors")).to_contain_text("依赖")
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
            page.locator("#klSelection").get_by_role("link", name="知识库主页").click()
            expect(page.locator("h1")).to_contain_text("故障报告")

    def test_inspect_a_wire_highlight_neighbors_and_switch_from_path_to_kind(self):
        asset = KnowledgeBase.objects.create(name="资产索引", slug="assets")
        first, second = sorted((self.manual, self.log), key=lambda kb: kb.pk)
        KnowledgeBaseLink.objects.create(left=first, right=second, kind="references",
                                         source_is_left=first == self.log, summary="参照检修周期")
        first, second = sorted((self.report, asset), key=lambda kb: kb.pk)
        KnowledgeBaseLink.objects.create(left=first, right=second, kind="shared_key")
        with self.page(self.editor, 1460) as page:
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.locator("#klFit").click()
            expect(page.locator(".kl-edge")).to_have_count(3)
            ref = page.locator('.kl-edge[data-kind="references"]')
            shared = page.locator('.kl-edge[data-kind="shared_key"]')
            expect(ref.locator(".kl-edge-line")).to_have_attribute("marker-end", "url(#klArrow-references)")
            self.assertIsNone(shared.locator(".kl-edge-line").get_attribute("marker-end"))
            self.assertNotEqual(ref.locator(".kl-edge-line").evaluate("el => getComputedStyle(el).stroke"),
                                shared.locator(".kl-edge-line").evaluate("el => getComputedStyle(el).stroke"))
            ref.locator(".kl-edge-label rect").click()
            panel = page.locator("#klEdgePanel")
            expect(panel).to_be_visible()
            expect(panel).to_contain_text("参照检修周期")
            expect(panel).to_contain_text("手动建立")
            expect(panel.locator(".kl-endpoint").first).to_contain_text("运行台账")
            expect(panel.locator(".kl-endpoint").last).to_contain_text("检修手册")
            expect(panel.get_by_role("button", name="编辑")).to_be_visible()
            expect(page.locator("#klFocus")).not_to_be_visible()
            panel.get_by_role("button", name="返回知识库详情").click()
            expect(page.locator("#klFocus")).to_have_value("operations")
            ref.press("Enter")
            panel.locator(".kl-endpoint").last.click()
            expect(page.locator("#klFocus")).to_have_value("manual")
            expect(page.locator(".kl-edge.is-bright")).to_have_count(1)
            expect(page.locator('[data-kb-node="operations"].is-neighbor')).to_have_count(1)
            expect(page.locator('[data-kb-node="assets"].is-dimmed')).to_have_count(1)
            page.locator("#klStart").select_option("manual")
            page.locator("#klEnd").select_option("assets")
            page.locator("#klPathForm").get_by_role("button").click()
            expect(page.locator(".kl-edge.is-path")).to_have_count(3)
            legend = page.locator('#klLegend [data-kind="shared_key"]')
            legend.click()
            expect(legend).to_have_attribute("aria-pressed", "true")
            expect(page.locator(".kl-edge.is-path")).to_have_count(0)
            expect(page.locator("#klPath li")).to_have_count(0)
            expect(shared).to_have_class("kl-edge is-bright")
            page.locator("#klSearch").fill("参照检修周期")
            expect(page.locator(".kl-edge:not(.is-dimmed)")).to_have_count(1)
            expect(ref.locator(".kl-edge-label")).to_be_visible()
            page.locator("#klSearch").fill("")
            page.evaluate("FOSI18n.setLanguage('en', false)")
            expect(page.locator(".kl-map-heading h2")).to_have_text("Connection map")
            expect(ref.locator(".kl-edge-label text")).to_have_text("References")
            self.assertEqual(errors, [])

    def test_minimap_navigation_zoom_and_expanded_workspace(self):
        with self.page(self.editor, 1360) as page:
            mini = page.locator("#klMinimap")
            expect(mini).to_be_visible()
            expect(mini.locator("circle")).to_have_count(3)
            world = page.locator("#klWorld")
            page.locator("#klZoomIn").click()
            page.locator("#klZoomIn").click()
            before = world.evaluate("el => el.style.transform")
            mini.click(position={"x": 16, "y": 32})
            self.assertNotEqual(before, world.evaluate("el => el.style.transform"))
            page.locator("#klFit").click()
            page.locator("#klExpand").click()
            expect(page.locator("#klExpand")).to_have_attribute("aria-pressed", "true")
            rect = page.locator("#klWorkspace").bounding_box()
            self.assertAlmostEqual(rect["width"], page.viewport_size["width"], delta=2)
            self.assertAlmostEqual(rect["height"], page.viewport_size["height"], delta=2)
            page.keyboard.press("Escape")
            expect(page.locator("#klExpand")).to_have_attribute("aria-pressed", "false")
            page.set_viewport_size({"width": 390, "height": 840})
            expect(mini).not_to_be_visible()
            page.locator("#klMapToggle").click()
            expect(mini).to_be_visible()

    def test_canvas_tools_are_not_covered_by_chat(self):
        with self.page(self.reader, 390) as page:
            expect(page.locator("#klFocus")).to_have_value("operations")
            for width in (390, 320, 768, 1440):
                page.set_viewport_size({"width":width, "height":844})
                for item in ("klZoomIn", "klFit", "klArrange", "klMapToggle"):
                    hit = page.locator("#" + item).evaluate('''e => {
                        e.scrollIntoView({block:'center', behavior:'instant'});
                        const r = e.getBoundingClientRect();
                        return e.contains(document.elementFromPoint(r.x + r.width/2, r.y + r.height/2));
                    }''')
                    self.assertTrue(hit, (width, item))
                page.locator("#klFit").click()
                expect(page.locator("#ragChatPanel")).to_be_hidden()

    def test_phone_pinch_and_read_only_relationship_details(self):
        with self.page(self.reader, 390) as page:
            expect(page.locator("#klFocus")).to_have_value("operations")
            canvas = page.locator("#klCanvas")
            canvas.scroll_into_view_if_needed()
            viewport = canvas.bounding_box()
            x, y = viewport["x"] + viewport["width"] / 2, viewport["y"] + 110
            cdp = page.context.new_cdp_session(page)
            zoom = page.locator("#klZoomLevel")
            old = int(zoom.inner_text().rstrip("%"))

            def touches(event, delta):
                points = [{"x": x - delta, "y": y, "id": 1}, {"x": x + delta, "y": y, "id": 2}] if delta else []
                cdp.send("Input.dispatchTouchEvent", {"type": event, "touchPoints": points})

            touches("touchStart", 28)
            touches("touchMove", 62)
            touches("touchEnd", 0)
            self.assertGreater(int(zoom.inner_text().rstrip("%")), old)
            expect(page.locator("#klDialog")).not_to_be_visible()
            page.locator("#klFit").click()
            edge = page.locator(".kl-edge")
            edge.focus()
            edge.press("Enter")
            panel = page.locator("#klEdgePanel")
            expect(panel).to_be_visible()
            expect(panel).to_contain_text("依赖")
            expect(panel.get_by_role("button", name="编辑")).to_have_count(0)
            expect(panel.get_by_role("button", name="删除")).to_have_count(0)
            expect(page.locator(".kl-wire-toolbar")).to_have_count(0)
            panel.locator(".kl-endpoint").first.click()
            expect(page.locator("#klFocus")).to_have_value("reports")

    def test_empty_and_single_library_views(self):
        self.manual.delete()
        self.log.delete()
        self.report.delete()
        with self.page(self.reader, 1280) as page:
            expect(page.locator("#klMapEmpty")).to_be_visible()
            expect(page.locator("#klSearch")).to_be_disabled()
            expect(page.locator("#klFit")).to_be_disabled()
            expect(page.locator("#klFocus")).not_to_be_visible()
            expect(page.locator("#klPathForm")).not_to_be_visible()
        KnowledgeBase.objects.create(name="独立库", slug="single")
        with self.page(self.reader, 1280) as page:
            expect(page.locator("#klMapEmpty")).not_to_be_visible()
            expect(page.locator("#klFocus")).to_have_value("single")
            expect(page.locator(".kl-edge")).to_have_count(0)
            expect(page.locator(".kl-bubble")).to_have_count(1)
            expect(page.locator("#klZoomIn")).to_be_enabled()
            expect(page.locator("#klLegend button")).to_have_count(0)
            expect(page.locator("#klPathForm")).not_to_be_visible()
