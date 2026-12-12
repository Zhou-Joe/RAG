from django.test import SimpleTestCase

from kb.tracker_detail_dates import default_date_field


class DetailDateTests(SimpleTestCase):
    def test_prefer_the_event_over_report_and_upload_dates(self):
        for labels, expected in [
            (["出生日期", "报告日期", "上传日期", "体检日期", "明细"], "体检日期"),
            (["Report Date", "Date of Birth", "exam_date"], "exam_date"),
            (["出具日", "检查日期（YYYY-MM-DD）"], "检查日期（YYYY-MM-DD）"),
            (["上传时间", "日期"], "日期"),
            (["发票号码", "Invoice Date"], "Invoice Date"),
            (["报告日期", "患者"], "报告日期"),
        ]:
            with self.subTest(labels=labels):
                self.assertEqual(default_date_field([{"label": name} for name in labels], {"明细"}), expected)

    def test_do_not_use_unrelated_or_ineligible_dates(self):
        names = ["到期日", "有效日期", "Expiry Date", "出生日期", "下次体检日期", "DateOfBirth",
                 "due_date", "Updated At", "日期", "Report Date"]
        fields = [{"label": name} for name in names] + [
            {"label": "体检日期", "spreadsheet": True},
            {"label": "检查日期", "type": "subtable"},
        ]
        self.assertEqual(default_date_field(fields, {"日期", "Report Date"}), "")
        self.assertEqual(default_date_field([], ()), "")

    def test_keep_previous_choice_unless_removed_or_converted(self):
        fields = [{"label": "检查日期"}, {"label": "自定义时间"}]
        self.assertEqual(default_date_field(fields, (), "自定义时间"), "自定义时间")
        self.assertEqual(default_date_field(fields, (), "已删除"), "检查日期")
        self.assertEqual(default_date_field(fields, {"自定义时间"}, "自定义时间"), "检查日期")
