from datetime import datetime, timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse

from kb.models import KbTracker, KnowledgeBase, TrackerRow


class TrackerLayoutTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("layout-reader", is_staff=True)
        self.client.force_login(self.user)
        self.kb = KnowledgeBase.objects.create(name="运营日报", slug="layout-park", category="business")
        self.fields = ["景点", "日期", "开门", "关门"]
        self.tr = KbTracker.objects.create(kb=self.kb, fields=[{"label": f} for f in self.fields], enabled=True)
        self.layout = {"mode": "matrix", "object": "景点", "date": "日期", "metrics": ["开门", "关门"]}
        self.url = reverse("kb:tracker_layout", args=[self.kb.slug])

    def record(self, name, day, opening="", closing="", status="done"):
        return TrackerRow.objects.create(tracker=self.tr, status=status,
            values=dict(zip(self.fields, [name, day, opening, closing])))

    def query(self, **kwargs):
        return self.client.get(self.url, {"kind":"matrix", "object":"景点", "date":"日期", "metric":["开门","关门"],
                                          "days":"3", **kwargs})

    def test_date_metric_header_sorts_all_objects_before_paging(self):
        for i in range(55):
            self.record(f"A{i:02}", "2026-12-02", str(i))
        self.record("z", "2026-12-01", "99")
        response = self.query(start="2026-12-01", matrix_sort="2026-12-02|0", desc="1").json()
        self.assertEqual((response["total"], response["rows"][0]["name"]), (56, "A54"))
        self.assertEqual(response["rows"][-1]["name"], "A05")
        invalid = self.query(start="2026-12-01", matrix_sort="2026-12-02|8")
        self.assertEqual(invalid.status_code,400)

    def test_separate_entries_missing_days_and_object_pagination(self):
        self.record("A", "2026年12月2日", "08:00")
        self.record("A", "2026-12-02", closing="21:00")
        self.record("A", "2026-12-02", closing="22:00", status="proposed")
        for i in range(105):
            self.record(f"B{i:03}", "2026-11-29", "09:00")
        data = self.query().json()
        self.assertEqual(data["total"], 106)
        self.assertEqual(len(data["rows"]), 50)
        self.assertEqual(data["days"], ["2026-11-30", "2026-12-01", "2026-12-02"])
        self.assertEqual(data["rows"][0]["days"], [None, None, {"count":2, "values":["08:00","21:00"]}])
        self.assertEqual(len(self.query(page=3).json()["rows"]), 6)
        self.assertEqual(self.query(q="B103").json()["rows"][0]["name"], "B103")

    def test_preferences_are_personal_and_revoked_fields_clear_stale_layouts(self):
        self.assertEqual(self.client.post(self.url, {"action":"save","layout":self.layout}, content_type="application/json").status_code, 200)
        self.assertEqual(self.client.get(self.url).json()["layout"], self.layout)
        other = get_user_model().objects.create_user("other-layout-reader", is_staff=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(self.url).json()["layout"]["mode"], "records")
        self.client.force_login(self.user)
        self.kb.active_fields = ["景点", "日期", "开门"]
        self.kb.save(update_fields=["active_fields"])
        self.assertEqual(self.query().status_code, 400)
        data = self.client.get(self.url).json()
        self.assertNotIn("关门", str(data))

    def test_saved_source_time_resolves_an_ambiguous_date(self):
        row = self.record("A", "05/06/2026", "10:00")
        row.event_at = datetime(2026, 6, 5, 1, tzinfo=timezone.utc)
        row.event_time_rule = {"field": "日期"}
        row.save(update_fields=["event_at", "event_time_rule"])
        data = self.query(days=1).json()
        self.assertEqual(data["days"], ["2026-06-05"])
        self.assertEqual(data["rows"][0]["days"][0]["values"], ["10:00", None])

    def test_ai_proposes_then_user_applies_and_can_switch_back(self):
        with patch("kb.tracker_layout.recommend", return_value=self.layout) as suggest:
            recommended = self.client.post(self.url, {"action":"suggest", "instruction":"按景点排"}, content_type="application/json").json()
            self.assertEqual(recommended["layout"], self.layout)
            self.assertEqual(suggest.call_args.args[1], self.fields)
        self.assertEqual(self.client.get(self.url).json()["layout"]["mode"], "records")
        for mode in ("matrix", "records"):
            self.client.post(self.url, {"action":"save","layout":{**self.layout,"mode":mode}}, content_type="application/json")
            self.assertEqual(self.client.get(self.url).json()["layout"]["mode"], mode)

    def test_new_records_library_can_choose_ai_or_manual_layout(self):
        form = {"purpose": "records", "record_fields": ", ".join(self.fields), "access_level": "individual"}
        for setting, mode in (("1", "matrix"), ("", "records")):
            with self.subTest(setting=setting), patch("kb.tracker_layout.recommend", return_value=self.layout) as ai:
                created = self.client.post(reverse("kb:manage_list"), {**form, "name": "Park " + mode,
                                           "suggest_layout": setting}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(created.status_code, 200)
                url = reverse("kb:tracker_layout", args=[created.json()["slug"]])
                self.assertEqual(self.client.get(url).json()["layout"]["mode"], mode)
                self.assertEqual(ai.call_count, int(bool(setting)))


class TrackerLayoutBrowserTests(StaticLiveServerTestCase):
    def test_hundred_objects_sticky_column_mobile_and_format_switch(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options
        user = get_user_model().objects.create_user("layout-browser", is_staff=True)
        self.client.force_login(user)
        kb = KnowledgeBase.objects.create(name="运营日报", slug="schedules")
        fields = ["景点", "日期", "开门", "关门"]
        tr = KbTracker.objects.create(kb=kb, fields=[{"label": f} for f in fields], enabled=True)
        TrackerRow.objects.bulk_create([TrackerRow(tracker=tr, status="done", values=dict(zip(
            fields, [f"景点{i:03}", "2026-12-02", "08:00", "21:00"]))) for i in range(121)])
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width":1200, "height":800})
                page.context.add_cookies([{"name":settings.SESSION_COOKIE_NAME, "url":self.live_server_url,
                                           "value":self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.goto(self.live_server_url + reverse("kb:tracker", args=[kb.slug]))
                root = page.locator("#trackerLayout")
                root.locator('[data-mode-picker]').select_option('matrix')
                expect(root.locator("tbody tr")).to_have_count(50)
                expect(root.locator("thead tr")).to_have_count(2)
                expect(root.locator("th[rowspan]")).to_have_text("景点")
                root.locator("[data-more]").click()
                expect(root.locator("tbody th").first).to_have_text("景点050")
                root.locator("[data-find]").fill("景点120")
                expect(root.locator("tbody tr")).to_have_count(1)
                page.set_viewport_size({"width":390, "height":800})
                page.reload()
                expect(root.locator("[data-span]")).to_have_value("1")
                expect(page.locator(".tracker-manage summary")).to_be_visible()
                expect(page.locator(".tracker-view-picker:visible")).to_have_count(1)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 391)
                expect(root.locator("tbody th").first).to_have_text("景点000")
                root.locator("[data-span]").select_option("7")
                expect(root.locator("thead tr").first.locator("th")).to_have_count(8)
                scroll = root.locator("[data-matrix] .tl-scroll")
                x = root.locator("tbody th").first.bounding_box()["x"]
                self.assertGreater(scroll.evaluate("(n) => (n.scrollLeft=240) && n.scrollLeft"), 0)
                self.assertAlmostEqual(root.locator("tbody th").first.bounding_box()["x"], x, delta=2)
                root.locator('[data-mode-picker]').select_option('records')
                expect(page.locator("#trkRecords")).to_be_visible()
                expect(root.locator("[data-matrix]")).to_be_hidden()
            finally:
                browser.close()
