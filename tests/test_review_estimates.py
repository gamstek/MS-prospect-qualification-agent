"""Business estimates use reviewed passages, independently of formal scores."""

from __future__ import annotations

import unittest
from copy import deepcopy
from dataclasses import replace

from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.domain import (
    DIMENSIONS,
    AccessLevel,
    ClaimStatus,
    Dimension,
    RequiredModule,
    Support,
    WindowStatus,
)
from mca_harness.reporting.estimates import estimate_leads
from mca_harness.reporting.information_types import ReviewLead
from tests.test_score_radar import _claim
from tests.test_scoring import CFG, CUTOFF, make_opp


def _item(dim: Dimension, text: str) -> ReviewLead:
    return ReviewLead(
        dim,
        1,
        text,
        "第 5 页",
        "待核",
        "查原件",
        "全文",
        document_id="D-1",
        date="2026-02-04",
    )


def _estimate(*leads: ReviewLead) -> int | None:
    result = estimate_leads(CFG, make_opp(), leads, {}, None, set(), CUTOFF)
    return result[leads[0].dimension].anchor if result else None


class ReviewEstimateTests(unittest.TestCase):
    def test_same_information_grade_diverges_on_seven_business_anchors(self) -> None:
        cases = [
            ("实验室负责粉体试样制备和电镜表征", 3),
            ("测试部样品平均排队3天", 4),
            ("研发中心获批实验设备预算40万元", 4),
            ("测试部已上线LIMS管理样品编号、仪器状态、数据回传和维护责任", 5),
            ("本单位拟建检测中心", 2),
            ("实验室对客户试样反复测试、验证和优化", 2),
            ("实验室实施质量管理体系", 1),
        ]
        for dim, (text, score) in zip(DIMENSIONS, cases, strict=True):
            with self.subTest(dim=dim):
                item = _item(dim, text)
                self.assertEqual(_estimate(item), score)
                self.assertEqual(_estimate(replace(item, level=5)), score)

    def test_rule_change_removes_unsupported_high_anchor(self) -> None:
        dim = Dimension.PAIN
        lead = _item(dim, "测试部样品平均排队3天")
        config = deepcopy(CFG)
        spec = config.rubric.anchor(dim.value, 4)
        config.rubric.anchors[dim.value][4] = replace(spec, min_claims=2)
        proposals = estimate_leads(config, make_opp(), [lead, lead], {}, None, set(), CUTOFF)
        self.assertEqual(proposals[dim].anchor, 3)
        self.assertEqual(proposals[dim].basis, config.rubric.anchor(dim.value, 3).notes)

    def test_cross_passage_quantity_and_duplicates_cannot_lift_a_bottleneck(self) -> None:
        dim = Dimension.PAIN
        weak = _item(dim, "样品测试须提前预约")
        queue = _item(dim, "测试部样品排队")
        self.assertEqual(_estimate(weak), 1)
        self.assertEqual(_estimate(weak, queue, queue, _item(dim, "另一批耗时3天")), 3)
        for sep in (" … ", "。", "\n", "；"):
            self.assertEqual(_estimate(_item(dim, queue.excerpt + sep + "另一批耗时3天")), 3)

    def test_unusable_and_unscoped_material_does_not_generate_a_number(self) -> None:
        good = _item(Dimension.DIRECTION, "实验室负责薄膜样品制备和电镜表征")
        for lead in (
            replace(good, separate=True),
            replace(good, level=0),
            replace(good, locator=""),
            replace(good, date="2001-01-02"),
            replace(good, date="2099-01-02"),
            replace(good, source_kind=AccessLevel.METADATA.value_cn),
            replace(good, document_id=""),
            _item(Dimension.PAIN, "产能利用率较低，产线仍有余量"),
            _item(Dimension.PAIN, "针对客户样品反复测试、验证、优化"),
            _item(Dimension.PAIN, "实验室样品无需排队"),
            _item(Dimension.PURCHASING_POWER, "集团研发费用500万元"),
            _item(Dimension.AUTOMATION, "实验室尚未部署LIMS"),
            _item(Dimension.WILLINGNESS, "产业政策推动行业试点城市扩建检测中心"),
            _item(Dimension.INTEGRATION, "可再生能源接入\n等行业标准"),
            _item(Dimension.COMPLIANCE, "合作方实验室实施内网部署"),
        ):
            with self.subTest(lead=lead):
                self.assertIsNone(_estimate(lead))

    def test_funding_identifier_is_only_a_weak_signal(self) -> None:
        item = replace(
            _item(Dimension.PURCHASING_POWER, "基金编号 123456"), source_kind="论文资助索引"
        )
        self.assertEqual(_estimate(item, item), 1)
        self.assertIsNone(_estimate(replace(item, separate=True)))

    def test_unknown_date_snippet_and_abstract_cannot_reach_direct_estimate(self) -> None:
        item = _item(Dimension.DIRECTION, "实验室负责薄膜样品制备和电镜表征")
        self.assertEqual(_estimate(replace(item, date="")), 1)
        self.assertEqual(_estimate(replace(item, source_kind="摘要")), 2)
        self.assertEqual(_estimate(replace(item, document_id="", observation_id="O")), 1)

    def test_conflict_rebuttal_and_rejected_model_claim_do_not_create_positive_estimate(
        self,
    ) -> None:
        item = _item(Dimension.DIRECTION, "实验室负责薄膜样品制备和电镜表征")
        opp = make_opp()
        score = evaluate_opportunity(opp, [], {}, CFG, cutoff=CUTOFF)
        self.assertFalse(estimate_leads(CFG, opp, [item], {}, score, {item.dimension}, CUTOFF))
        row = score.dimensions[item.dimension.value]
        row.anchor = 0
        self.assertFalse(estimate_leads(CFG, opp, [item], {}, score, set(), CUTOFF))
        row.anchor = 1
        before = deepcopy(score)
        self.assertEqual(
            estimate_leads(CFG, opp, [item], {}, score, set(), CUTOFF)[item.dimension].anchor, 3
        )
        self.assertEqual(score, before)
        claim = _claim("DIR-PARTIAL", item.excerpt)
        linked = replace(item, claim_id=claim.claim_id)
        for disallowed in (
            replace(claim, support=Support.REBUTTAL),
            replace(claim, status=ClaimStatus.REJECTED, proposed_anchor=5),
            replace(claim, opportunity_id="other"),
        ):
            self.assertFalse(
                estimate_leads(
                    CFG, opp, [linked], {claim.claim_id: disallowed}, None, set(), CUTOFF
                )
            )

    def test_closed_window_and_required_modules_cannot_be_bypassed(self) -> None:
        leads = [
            _item(Dimension.WILLINGNESS, "本单位拟建检测中心"),
            _item(Dimension.INTEGRATION, "实验室样品制备后导出检测数据"),
        ]
        self.assertTrue(all(_estimate(item) for item in leads))
        opp = make_opp(
            window_status=WindowStatus.AWARDED, required_modules=(RequiredModule("试样", "v1", 1),)
        )
        self.assertFalse(estimate_leads(CFG, opp, leads, {}, None, set(), CUTOFF))

    def test_single_step_interface_can_reach_three_but_not_a_device_table_anchor(self) -> None:
        lead = _item(Dimension.INTEGRATION, "实验室完成样品制备和送样，测试后通过接口协议数据回传")
        self.assertEqual(_estimate(lead), 3)

    def test_tentative_claim_uses_its_extracted_text_instead_of_model_proposal(self) -> None:
        claim = _claim("DIR-PARTIAL", "实验室开展陶瓷表征")
        claim.proposed_anchor = 5
        claim.status = ClaimStatus.GAP
        lead = replace(_item(Dimension.DIRECTION, claim.quote), claim_id=claim.claim_id)
        proposal = estimate_leads(
            CFG, make_opp(), [lead], {claim.claim_id: claim}, None, set(), CUTOFF
        )
        self.assertEqual(proposal[lead.dimension].anchor, 2)
