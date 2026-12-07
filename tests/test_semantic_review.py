"""Offline tests for conservative review of proposed evidence wording."""

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace

from mca_harness.domain import CitationExcerpt, ClaimProposal, Dimension, DocType, Support
from mca_harness.runtime.async_runtime import ModelBudgetExceeded, RunCancelled
from mca_harness.runtime.semantic_review import needs_semantic_review, review_high_impact


PROJECTS = "主持国家自然科学基金重点项目、联合基金重点项目、企业委托攻关项目等40余项"


def _context(text: str, *, doc_type: DocType = DocType.PAPER) -> SimpleNamespace:
    return SimpleNamespace(
        texts={"D-1": text}, documents={"D-1": SimpleNamespace(doc_type=doc_type)},
        entity=SimpleNamespace(canonical_name="测试对象"),
        opportunity=SimpleNamespace(execution_unit="测试单位"),
        question="核对原文承担方与日期",
    )


def _proposal(fact, quote, *, key="DIR-MENTION", dimension=Dimension.DIRECTION):
    return ClaimProposal(key, dimension, fact, quote, "正文第 2 段", "D-1", source_id="S29",
                         support=Support.SUPPORT, applicable_unit="测试单位", proposed_anchor=2)


class SemanticReviewTests(unittest.TestCase):
    def test_verified_authorship_in_review_can_remain_background_without_scoring_direction(self):
        quote = "该论文作者名单列有测试对象和其他机构合作者。"
        proposal = _proposal("原文能够核实测试对象是共同作者。", quote)
        criteria = {"DIR-MENTION": "研究方向提及但无实验任务"}
        calls = []

        def model(_, encoded):
            calls.append(json.loads(encoded))
            return {"reviews": [{"candidate_id": "C1", "verdict": "background_only",
                                 "reason": "引文支持署名，研究方向仍待核实。"}]}

        result = review_high_impact([proposal], _context(quote), model=model, scoring_criteria=criteria)
        self.assertEqual(calls[0]["candidates"][0]["judgment_definition"], criteria["DIR-MENTION"])
        self.assertEqual(result.proposals[0].fact, proposal.fact)
        self.assertIs(result.proposals[0].support, Support.BACKGROUND)
        self.assertIsNone(result.proposals[0].proposed_anchor)
        offline = review_high_impact([proposal], _context(quote), scoring_criteria=criteria)
        self.assertIs(offline.proposals[0].support, Support.BACKGROUND)

    def test_scoring_candidates_keep_their_support_when_no_review_row_is_available(self):
        quotes = [f"本研究报告了第 {index} 种金属薄膜的光学特性。" for index in range(7)]
        proposals = [_proposal(quote, quote) for quote in quotes]
        context = _context("\n".join(quotes))
        criteria = {"DIR-MENTION": "可定位的研究方向"}

        def model(_, encoded):
            candidates = json.loads(encoded)["candidates"]
            self.assertEqual([item["candidate_id"] for item in candidates], [f"C{i}" for i in range(1, 7)])
            return {"reviews": [{"candidate_id": "C1", "verdict": "supported"}]}

        result = review_high_impact(proposals, context, model=model, scoring_criteria=criteria)
        self.assertEqual(result.model_status, "used")
        self.assertEqual(result.proposals, tuple(proposals))
        invalid = review_high_impact(proposals, context, model=lambda *_: {}, scoring_criteria=criteria)
        self.assertEqual(invalid.model_status, "invalid")
        self.assertEqual(invalid.proposals, tuple(proposals))

    def test_material_transport_bottleneck_does_not_prove_instrument_wait(self):
        quote = "原位观察显示表面势垒引起的分子传输瓶颈。"
        proposal = _proposal("课题组测试资源不足，预约等待时间长", quote,
                             key="PAIN-BOTTLENECK", dimension=Dimension.PAIN)
        result = review_high_impact([proposal], _context(quote))
        self.assertEqual(result.proposals, ())
        self.assertEqual(result.decisions[0]["verdict"], "not_stated")

    def test_unsupported_majority_and_absence_keep_only_the_reported_project_total(self):
        fact = ("其主持项目以企业委托攻关等为主，新闻仅载获奖与人才称号背景，"
                "未见任何材料实验、委外测试或验收投运记录，反向证据不足待核")
        proposal = _proposal(fact, PROJECTS)
        self.assertTrue(needs_semantic_review([proposal]))
        result = review_high_impact([proposal], _context(f"公开履历。{PROJECTS}。其他说明。"))
        self.assertEqual(result.proposals[0].fact, PROJECTS)
        self.assertEqual(result.proposals[0].proposed_anchor, 2)
        self.assertEqual(result.proposals[0].document_id, proposal.document_id)
        self.assertEqual(result.decisions[0]["status"], "narrowed")
        self.assertEqual(result.model_status, "not_requested")

    def test_model_only_reviews_bound_citations_and_cannot_promote_a_fact(self):
        quote = "屏蔽测试在外部机构进行。项目一共支出了35万元。"
        context = _context(quote + "不在引文中的全文句子。")
        bad = _proposal("目标课题组独立完成屏蔽测试", "屏蔽测试在外部机构进行。",
                        key="DIR-PARTIAL", dimension=Dimension.DIRECTION)
        money = _proposal("项目一共支出了35万元", "项目一共支出了35万元。",
                          key="PUR-SPECIAL", dimension=Dimension.PURCHASING_POWER)
        invalid = _proposal("该机构采购新仪器", "编造引文不进入复核", key="WIL-TASK", dimension=Dimension.WILLINGNESS)
        calls = []

        def model(_, encoded):
            calls.append(json.loads(encoded))
            self.assertNotIn("不在引文中的全文句子", encoded)
            self.assertNotIn("编造引文不进入复核", encoded)
            return {"reviews": [
                {"candidate_id": "C1", "verdict": "not_stated", "reason": "实际操作方未披露"},
                {"candidate_id": "C2", "verdict": "supported", "proposed_anchor": 5, "document_id": "invented"},
            ]}

        result = review_high_impact([bad, money, invalid], context, model=model)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.proposals, (money, invalid))
        self.assertEqual(result.decisions[0]["status"], "withheld")
        self.assertEqual(result.proposals[0].proposed_anchor, 2)
        self.assertEqual(result.model_status, "used")

    def test_partly_supported_keeps_an_exact_complete_clause(self):
        text = "项目实际验收日期为2025年4月25日。"
        proposal = _proposal("项目实际验收日期为2025年4月25日；团队拥有仪器接口访问权限", text,
                             key="INT-PARTIAL", dimension=Dimension.INTEGRATION)
        row = {"candidate_id": "C1", "verdict": "partly_supported",
               "retained_fact": "项目实际验收日期为2025年4月25日"}
        result = review_high_impact([proposal], _context(text), model=lambda *_: {"reviews": [row]})
        self.assertEqual(result.proposals[0].fact, row["retained_fact"])
        self.assertEqual(result.decisions[0]["status"], "narrowed")
        row["retained_fact"] = "仪器接口访问权限"
        result = review_high_impact([proposal], _context(text), model=lambda *_: {"reviews": [row]})
        self.assertEqual(result.proposals, ())

    def test_invalid_output_only_falls_back_to_local_checks(self):
        quote = "项目一共支出了35万元。"
        proposal = _proposal("项目一共支出了35万元", quote, key="PUR-SPECIAL", dimension=Dimension.PURCHASING_POWER)
        result = review_high_impact([proposal], _context(quote), model=lambda *_: {
            "reviews": [{"candidate_id": "F-1", "verdict": "not_stated"}]})
        self.assertEqual(result.proposals, (proposal,))
        self.assertEqual(result.model_status, "invalid")

    def test_citation_retry_sends_only_supported_paper_candidates_without_valid_numbers(self):
        fabrication = "The porous ceramic was formed by extrusion."
        measurement = "Electron microscopy was used to characterize the porous ceramic."
        paper = _context(f"{fabrication}\n{measurement}")
        proposal = replace(
            _proposal("论文报告制备和表征多孔陶瓷。", fabrication, key="DIR-MATERIAL-TASK"),
            additional_citations=(CitationExcerpt(measurement, "正文表征段"),),
        )
        proposals = [proposal, replace(proposal, fact="文中报告挤出成型和电镜表征。"),
                     replace(proposal, fact="某位作者独立实施了电镜表征。"),
                     replace(proposal, fact="某实验室独立实施了电镜表征。")]
        calls = []

        def model(_, encoded):
            payload = json.loads(encoded)
            calls.append(payload)
            if len(calls) == 1:
                return {"reviews": [
                    {"candidate_id": "C1", "verdict": "supported", "experiment_citation": 1},
                    {"candidate_id": "C2", "verdict": "supported", "experiment_citation": True},
                    {"candidate_id": "C3", "verdict": "not_stated"},
                    {"candidate_id": "C4", "verdict": "supported"},
                ]}
            self.assertIn("retry_request", payload)
            self.assertEqual(payload["candidates"], [calls[0]["candidates"][1],
                                                     calls[0]["candidates"][3]])
            return {"reviews": [
                {"candidate_id": "C2", "verdict": "supported", "experiment_citation": 2},
                {"candidate_id": "C4", "verdict": "not_stated", "reason": "来源没有明确执行方。"},
            ]}

        result = review_high_impact(proposals, paper, model=model,
                                    experiment_criteria=dict.fromkeys(range(4), "实物任务"))
        self.assertEqual(len(calls), 2)
        self.assertEqual([review.citation for review in result.experiment_reviews], [
            proposal.citations[0], proposal.citations[1], None, None,
        ])
        self.assertEqual([row.get("experiment_citation_retry") for row in result.decisions],
                         [None, "bound", None, "verdict_revised"])
        self.assertEqual(result.decisions[-1]["status"], "withheld")

    def test_citation_retry_falls_back_when_quote_stays_missing_or_model_budget_ends(self):
        quote = "The authors cast and then examined prototype ceramic tiles."
        paper = _context(quote)
        proposal = _proposal("论文记录了陶瓷样品的实际制备。", quote, key="DIR-MATERIAL-TASK")

        for expected_status in ("missing", "invalid", "budget_exhausted", "unavailable"):
            with self.subTest(status=expected_status):
                calls = []

                def model(_, encoded):
                    calls.append(encoded)
                    if len(calls) == 1:
                        return {"reviews": [
                            {"candidate_id": "C1", "verdict": "supported", "experiment_citation": 7},
                        ]}
                    if expected_status == "budget_exhausted":
                        raise ModelBudgetExceeded(1, 1)
                    if expected_status == "unavailable":
                        raise TimeoutError("simulated service timeout")
                    if expected_status == "invalid":
                        return {"reviews": [{"candidate_id": "invented", "verdict": "supported"}]}
                    return {"reviews": [{"candidate_id": "C1", "verdict": "supported"}]}

                result = review_high_impact([proposal], paper, model=model,
                                            experiment_criteria={0: "实物任务"})
                self.assertEqual(len(calls), 2)
                self.assertNotEqual(calls[0], calls[1])
                self.assertEqual(result.proposals, (proposal,))
                self.assertEqual(result.experiment_reviews, ())
                self.assertEqual(result.decisions[0]["experiment_citation_retry"], expected_status)
                self.assertIn("规则核验", result.decisions[0]["reason"])

    def test_affiliation_and_planned_acceptance_cannot_become_actual_offline(self):
        affiliation = "共同第一作者为张某，作者单位为测试大学。"
        specification = "采购文件要求设备中标后完成交付、验收并提交运行记录。"
        proposals = [
            _proposal("张某课题组独立完成材料表征测试。", affiliation,
                      key="DIR-PARTIAL", dimension=Dimension.DIRECTION),
            _proposal("设备已验收并已投入运行。", specification,
                      key="AUT-MENTION", dimension=Dimension.AUTOMATION),
        ]
        result = review_high_impact(proposals, _context(f"{affiliation}{specification}"))
        self.assertEqual(result.proposals, ())
        self.assertEqual([row["status"] for row in result.decisions], ["withheld", "withheld"])
        self.assertIn("实际执行方待核", result.decisions[0]["reason"])
        self.assertIn("实际状态待核", result.decisions[1]["reason"])

    def test_cancellation_is_not_swallowed(self):
        quote = "平台改造项目专项拨款35万元。"
        proposal = _proposal("平台改造项目专项拨款35万元", quote, key="PUR-SPECIAL",
                             dimension=Dimension.PURCHASING_POWER)

        def cancelled(*_):
            raise RunCancelled("cancelled by test")

        with self.assertRaises(RunCancelled):
            review_high_impact([proposal], _context(quote), model=cancelled)
