import csv
import unittest

from mca_harness.chainlit_conversation_input import (
    ComparisonTurn, EvaluationTurn, FollowupTurn, parse_target, parse_turn, resolve_evaluation_inputs,
)
from mca_harness.errors import InputError


class ConversationInputTests(unittest.TestCase):
    def test_single_target_keeps_existing_headers_and_optional_fields(self):
        target = parse_target("A. Cooper ｜ University of Liverpool | 多孔材料、自动化 | https://example.org/")
        self.assertEqual(target.name, "A. Cooper")
        self.assertEqual(target.track, "academic")
        row, = csv.DictReader(target.text.splitlines(), delimiter="\t")
        self.assertEqual(row["研究领域"], "多孔材料、自动化")
        self.assertEqual(row["官方主页"], "https://example.org/")

        target = parse_target("产业 | 苏州和羿新材料有限公司 | 碳纤维 | 123456")
        self.assertEqual(target.track, "industry")
        row, = csv.DictReader(target.text.splitlines(), delimiter="\t")
        self.assertEqual(row["证券代码"], "123456")
        self.assertEqual(parse_target("上海和辉光电股份有限公司 | 显示面板").track, "industry")

    def test_mixed_evaluations_split_in_order_and_keep_same_names_in_different_units(self):
        turn = parse_turn("学术 | 王华 | 单位甲\n\n企业示例股份有限公司。李明\n学术 | 王华 | 单位乙\n李明。")
        self.assertIsInstance(turn, EvaluationTurn)
        self.assertEqual([(item.name, item.track) for item in turn.targets], [
            ("王华", "academic"), ("企业示例股份有限公司", "industry"), ("李明", "academic"), ("王华", "academic"),
        ])
        self.assertIn("单位甲", turn.targets[0].text)
        self.assertIn("单位乙", turn.targets[-1].text)

    def test_affiliation_shorthand_produces_one_academic_intake_row(self):
        unit = "中国科学院上海硅酸盐研究所"
        for example in (f"苏良碧、{unit}", f"苏良碧，{unit}", f"学术 | 苏良碧、{unit}",
                        f"苏良碧 {unit}", f"苏良碧　{unit}", f"学术 | 苏良碧  {unit}"):
            with self.subTest(example=example):
                target, = parse_turn(example).targets
                self.assertEqual((target.name, target.track), ("苏良碧", "academic"))
                row, = csv.DictReader(target.text.splitlines(), delimiter="\t")
                self.assertEqual(row["姓名"], "苏良碧")
                self.assertEqual(row["单位"], unit)

    def test_sentence_boundary_preserves_initial_decimal_and_homepage_dots(self):
        turn = parse_turn("A. Cooper | University of Liverpool | 2.5 纳米、多孔材料 | "
                          "https://example.org/people/cooper.html。姚裕贵、北京理工大学\n材料公司")
        self.assertEqual([(target.name, target.track) for target in turn.targets], [
            ("A. Cooper", "academic"), ("姚裕贵", "academic"), ("材料公司", "industry"),
        ])
        row, = csv.DictReader(turn.targets[0].text.splitlines(), delimiter="\t")
        self.assertEqual(row["研究领域"], "2.5 纳米、多孔材料")
        self.assertEqual(row["官方主页"], "https://example.org/people/cooper.html")

    def test_model_can_resolve_the_unit_first_and_falls_back_if_it_rewrites_the_input(self):
        def model(rows):
            self.assertEqual(rows, {1: "西安交通大学的单智伟教授", 2: "王华 清华大学"})
            return {"targets": [{"index": 1, "name": "单智伟", "unit": "西安交通大学"},
                                {"index": 2, "name": "王华", "unit": "北京大学"}]}

        turn = parse_turn("西安交通大学的单智伟教授\n王华 清华大学\n张强 | 另一个机构")
        targets = resolve_evaluation_inputs(turn, model).targets
        self.assertEqual([(item.name, item.text.splitlines()[1]) for item in targets],
                         [("单智伟", "单智伟\t西安交通大学"), ("王华", "王华\t清华大学"),
                          ("张强", "张强\t另一个机构")])
        with self.assertRaises(InputError):
            resolve_evaluation_inputs(parse_turn("西安交通大学"))

    def test_followup_preserves_reference_and_original_question(self):
        expected = FollowupTurn("王华（单位甲）", "基金原件在哪里？\n请说明 S 卡 | Q 卡对应关系。")
        self.assertEqual(parse_turn("追问 | 王华（单位甲） | 基金原件在哪里？\n请说明 S 卡 | Q 卡对应关系。"), expected)
        self.assertEqual(parse_turn("追问 王华（单位甲）：基金原件在哪里？"),
                         FollowupTurn("王华（单位甲）", "基金原件在哪里？"))

    def test_natural_and_general_questions_do_not_start_a_research_run(self):
        for text in ("上一位的基金进展呢？", "帮我查一下他的经费", "示例学者为什么和地方共建？",
                     "那地方财政情况呢？", "什么是样品溯源？", "请解释 A | B 在示例中是什么意思"):
            self.assertEqual(parse_turn(text), FollowupTurn(None, text))
        self.assertEqual(parse_turn("问答 | 建立实验数据字典的步骤"),
                         FollowupTurn(None, "建立实验数据字典的步骤", general=True))
        self.assertIsInstance(parse_turn("那英"), EvaluationTurn)

    def test_compare_preserves_requested_order_and_qualifiers(self):
        expected = ComparisonTurn(("王华（单位甲）", "材料乙股份有限公司", "王华（单位乙）"))
        self.assertEqual(parse_turn("对比 | 王华（单位甲） | 材料乙股份有限公司 | 王华（单位乙）"), expected)
        self.assertEqual(parse_turn("对比：王华（单位甲）、材料乙股份有限公司、王华（单位乙）"), expected)

    def test_ambiguous_text_does_not_become_a_new_research_target(self):
        for text in (
            "王华和李明", "王华和材料乙股份有限公司",
            "王华、李明", "王华，李明", "王华、李明、清华大学", "王华；李明", "王华、清华大学；李明",
            "中国科学院、清华大学", "材料甲公司、材料乙公司", "王华、材料乙股份有限公司",
            "王华、李明 | 单位甲", "对比王华、李明", "学术 |", "追问", "追问 | 王华 |",
            "对比 | 王华", "对比 | A | a", "对比 | 王华 | 材料乙的技术优势是什么？",
        ):
            with self.subTest(text=text), self.assertRaises(InputError):
                parse_turn(text)
        with self.assertRaisesRegex(InputError, "第 2 行"):
            parse_turn("王华 | 单位甲\n这个人的情况呢？")
