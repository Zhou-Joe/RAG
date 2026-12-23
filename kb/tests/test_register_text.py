from django.test import SimpleTestCase

from kb.register_text import clean_fields, tidy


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
