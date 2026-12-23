from django.test import SimpleTestCase

from kb.register_text import append_values, clean_fields, extend_period, joined, same, stored_fields, tidy


class RegisterTextTests(SimpleTestCase):
    """A value of the register is short and in one language; a supplier printed twice keeps its Chinese name."""

    def test_a_name_printed_in_two_languages_keeps_the_chinese_alone(self):
        self.assertEqual(tidy("中国京冶工程技术有限公司 CHINA JINGYE ENGINEERING CORPORATION LIMITED"),
                         "中国京冶工程技术有限公司")
        self.assertEqual(tidy("上海熊猫机械（集团）有限公司 Shanghai Panda Group Co.,LTD."), "上海熊猫机械（集团）有限公司")
        self.assertEqual(tidy("Shanghai Disney Resort 上海迪士尼度假区"), "上海迪士尼度假区")
        self.assertEqual(tidy("610-PROJECT ADMINISTRATE BUILDING 610-项目行政楼"), "610-项目行政楼")

    def test_what_is_printed_in_one_language_stays(self):
        for value in ("BOH", "14JUL2017", "A & FE", "A&FE", "14-三月-2013 至 10-四月-2013", "R01 带肋钢壁板",
                      "2012 年至 2014 年，分三期施工", "第 3 期"):
            self.assertEqual(tidy(value), value)

    def test_a_date_a_code_or_a_unit_in_letters_stays(self):
        # A month is not the name of a company, and neither is a code or a unit: only a name goes.
        for value in ("24 OCT 13 至 19 JAN 14", "13 DEC 12", "14 JUL 2017", "UPS间（房间158）预制七氟丙烷气体灭火系统",
                      "BOH 610 PAB（上海迪士尼乐园项目行政楼）", "GB/T18033-2007 铜管", "图号E-006 安防平面图",
                      "IFP-2030 项目二层装修", "TWT 瓦斯特斯阀门有限公司", "Lenel 上海诺恒实业有限公司"):
            self.assertEqual(tidy(value), value)

    def test_technical_identifiers_are_visible_in_compact_table(self):
        for value in ("螺栓 ASTM A325", "涂层（ASTM A123 热浸镀锌）", "施工阶段 Phase II",
                      "图号 SDLROARMT4311 REV B", "阶段 Package B"):
            self.assertEqual(tidy(value), value)

    def test_a_gloss_in_another_language_goes_and_a_chinese_bracket_stays(self):
        self.assertEqual(tidy("上海迪士尼度假区项目行政楼一层数据中心（PROJECT AREA 项目区域 BACK OF HOUSE 后勤区）"),
                         "上海迪士尼度假区项目行政楼一层数据中心")
        self.assertEqual(tidy("610项目行政楼（BACK OF HOUSE）"), "610项目行政楼")
        self.assertEqual(tidy("610-PROJECT ADMINISTRATE BUILDING 610-项目行政楼"), "610-项目行政楼")
        self.assertEqual(tidy("设计单位 A&FE（建筑/给排水/电气设计师）"), "设计单位（建筑/给排水/电气设计师）")
        self.assertEqual(tidy("浙江金洲管道科技股份有限公司 Zhejiang Kingland Pipeline and Technologies Co., Ltd."
                              "／内蒙古包钢钢联股份有限公司 Inner Mongolia BaoTou Steel Union Co., Ltd."),
                         "浙江金洲管道科技股份有限公司／内蒙古包钢钢联股份有限公司")

    def test_a_description_keeps_its_first_clause_and_stays_short(self):
        self.assertEqual(tidy("上海迪士尼乐园610项目行政楼后勤区安防平面图施工图，2017年7月14日以A1版发布。另含三层呼叫中心装修图"),
                         "上海迪士尼乐园610项目行政楼后勤区安防平面图施工图，2017年7月14日以A1版发布")
        self.assertEqual(tidy("后勤区安防平面图施工图；本次为洗眼器报审"), "后勤区安防平面图施工图")
        run_on = tidy("一期" * 60 + "，二期" + "，三期")
        self.assertLessEqual(len(run_on), 80)
        self.assertTrue(run_on.startswith("一期"))

    def test_fields_drop_what_repeats_the_project_and_split_what_names_several_things(self):
        fields = clean_fields({
            "项目名": "PAB", "code": "SDL-610", "项目编号": "IFP-112", "施工地点": "Site A；BOH",
            "材料供应商": ["Acme", "上海熊猫机械（集团）有限公司 Shanghai Panda Group Co.,LTD.", "acme"],
            "": "nothing", "阶段": None, "总包": True,
        })
        self.assertEqual(fields, {"施工地点": ["Site A", "BOH"], "材料供应商": ["Acme", "上海熊猫机械（集团）有限公司"]})
        self.assertEqual(clean_fields("not a mapping"), {})

    def test_a_part_cut_inside_a_bracket_was_not_naming_several_things(self):
        whole = "后勤区安防平面图，含索引图（ID-000、电气平面；另含呼叫中心装修图）"
        self.assertEqual(clean_fields({"阶段与范围": whole}), {"阶段与范围": "后勤区安防平面图，含索引图（ID-000、电气平面"})
        parted = "后勤区安防平面图，含索引图（ID-000）、电气平面；另含呼叫中心装修图（A-001）"
        self.assertEqual(clean_fields({"阶段与范围": parted}),
                         {"阶段与范围": ["后勤区安防平面图，含索引图（ID-000）、电气平面", "另含呼叫中心装修图（A-001）"]})

    def test_another_spelling_of_a_value_names_the_same_thing(self):
        place = "610 - PROJECT ADMINISTRATION BUILDING 项目行政楼，BACK OF HOUSE 后勤区"
        for spelling in ("PAB（项目行政楼 / 610 - PROJECT ADMINISTRATION BUILDING）", "项目行政楼",
                         "610 - PROJECT ADMINISTRATION BUILDING 项目行政楼"):
            self.assertTrue(same(place, spelling), spelling)
        self.assertTrue(same("China Construction Eighth Engineering Division",
                             "China Construction Eighth Engineering Division Co., Limited"))
        self.assertFalse(same("项目行政楼", "PAB"), "an abbreviation and what it stands for")
        self.assertFalse(same("项目行政楼", "后勤区"))
        self.assertFalse(same("PAB 2F 新加办公室", "PAB 3F 新加办公室"), "different digits")
        self.assertFalse(same("浙江金洲管道科技股份有限公司", "浙江金洲管道科技股份有限公司上海分公司"), "a parent and its branch")

    def test_a_list_keeps_different_things_and_the_shortest_spelling_of_each(self):
        values = ["610 - PROJECT ADMINISTRATION BUILDING 项目行政楼，BACK OF HOUSE 后勤区"]
        for spelling in ("PAB（项目行政楼 / 610 - PROJECT ADMINISTRATION BUILDING）", "项目行政楼",
                         "上海迪士尼度假区后勤区（BACK OF HOUSE）", "BACK OF HOUSE 后勤区", "PAB 2F 新加办公室"):
            values = joined(values, [spelling])
        self.assertEqual(values, ["项目行政楼", "BACK OF HOUSE 后勤区", "PAB 2F 新加办公室"])

    def test_explicit_entries_are_never_discarded_by_language_alone(self):
        bilingual = ["中国建筑第八工程局有限公司", "China Construction Eighth Engineering Division Co., Limited"]
        self.assertEqual(stored_fields({"总包": bilingual}), {"总包": bilingual})
        separate = ["上海电气", "Bosch"]
        self.assertEqual(stored_fields({"供应商": separate}), {"供应商": separate})
        listed = ["Siemens Building Technologies", "浙江金洲管道科技股份有限公司", "3M 中国有限公司"]
        self.assertEqual(stored_fields({"供应商": listed}), {"供应商": listed})

    def test_append_keeps_long_history_and_distinct_engineering_values(self):
        history = ["甲" * 301 + " ASTM A325", *[f"设备编号 {i}" for i in range(40)]]
        for label, before, after in [
            ("设备清单", history, ["设备编号 40"]),
            ("图号", ["SDLROARMT4311_B.pdf", "SDLROARMT4312_B.pdf"], ["SDLROARMT4311_C.pdf"]),
            ("材料", ["不锈钢"], ["钢", "不锈钢板"]),
            ("施工地点", ["A栋办公室"], ["B栋办公室"]),
        ]:
            self.assertEqual(append_values(label, before, after), before + after)

    def test_extend_only_comparable_dates_for_project_periods(self):
        self.assertEqual(extend_period("项目工期", "2015-03", "2013-08"), "2013-08 至 2015-03")
        self.assertEqual(extend_period("工期", "2013-08 至 2015-03", "2016-12"), "2013-08 至 2016-12")
        for label, value in [("工期", "2015-13"), ("工期", "2015-12-03"), ("签发日期", "2016-12")]:
            self.assertEqual(extend_period(label, "2015-03", value), "2015-03")
