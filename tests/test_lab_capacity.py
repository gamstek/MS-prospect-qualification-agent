"""Synthetic production tables through the real verifier and opportunity scorer."""

from __future__ import annotations

import unittest

from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.domain import (
    RC,
    CitationExcerpt,
    ClaimDecision,
    ClaimStatus,
    Dimension,
    DocType,
    OpportunityScore,
    Support,
)
from mca_harness.evidence.verifier import verify_claim
from tests.test_verifier import (
    NOW,
    make_ctx,
    make_doc,
    make_entity,
    make_opp,
    make_proposal,
)

HEADER = "主要产品 | 设计产能（吨／年） | 产能利用率"
ROW = "改性塑料 | 12,000 | 86.5%"
TABLE = f"{HEADER}\n{ROW}"
QUEUE = "实验室送检记录显示样品实际排队等待4天。"
SPARE = "实验室仪器运行记录显示余量充足，样品无排队、无积压。"


def verify_and_score(
    quote: str,
    *extra: str,
    text: str = "",
    fact: str = "",
    key: str = "PAIN-PARTIAL-METRIC",
    support: Support = Support.SUPPORT,
    dimension: Dimension = Dimension.PAIN,
    date: str = "2026-03-01",
) -> tuple[ClaimDecision, OpportunityScore]:
    """Run one proposal against an in-memory annual report and score its sole opportunity."""
    entity = make_entity()
    doc = make_doc(
        doc_type=DocType.ANNUAL_REPORT, title="测试材料集团研发中心年报", publish_date=date
    )
    ctx = make_ctx(
        entity=entity,
        opportunity=make_opp(entity, project_ref=None, opportunity_type="site_research"),
        documents={doc.document_id: doc},
        texts={doc.document_id: text or "\n".join((quote, *extra))},
    )
    proposal = make_proposal(
        judgment_key=key,
        fact_class=ctx.config.judgment_key(key).fact_class,
        dimension=dimension,
        proposed_anchor=None,
        support=support,
        quote=quote,
        fact=fact or quote,
        additional_citations=tuple(
            CitationExcerpt(value, f"段落{i}") for i, value in enumerate(extra, 2)
        ),
    )
    result = verify_claim(proposal, ctx, now=NOW)
    score = evaluate_opportunity(
        ctx.opportunity, [result.claim] if result.claim else [], ctx.documents, ctx.config, now=NOW
    )
    return result, score


class CapacityTests(unittest.TestCase):
    def check_gap(self, pair: tuple[ClaimDecision, OpportunityScore]) -> None:
        result, score = pair
        self.assertIsNone(score.dimensions["pain"].anchor)
        self.assertEqual(score.dimensions["pain"].claim_ids, ())
        self.assertEqual(score.coverage, 0)
        self.assertIs(result.status, ClaimStatus.GAP)
        self.assertTrue(result.needs_review)
        self.assertEqual(result.reason_code, RC.R_REVIEW_REQUIRED)
        self.assertIn("PAIN_PRODUCTION_CAPACITY", result.reasons)
        self.assertIsNone(result.claim.validated_anchor)

    def test_product_table_does_not_support_a_partial_metric(self) -> None:
        self.check_gap(verify_and_score(TABLE, fact="实验室设备利用率86.5%。"))

    def test_production_headroom_is_not_lab_counterevidence(self) -> None:
        self.check_gap(
            verify_and_score(
                "生产线实际利用率仅52%，生产余量充足，无排队。",
                key="PAIN-CAPACITY-REBUTTAL",
                support=Support.REBUTTAL,
            )
        )

    def test_annual_production_sales_and_line_metrics(self) -> None:
        for value in (
            "年度产销情况：销量6500吨，产销率96%。",
            "生产线利用率为百分之八十。",
            "材料年生产能力达到五万吨。",
            "设计产能为16万吨／年。",
            "生产车间全年产量达到6万吨。",
            "新材料产线实际设备利用率达到87%。",
            "主要产品 生产量 销售量 库存量",
            "报告期实际生产改性材料四千吨。",
            "产 能 利 用 率  77.8 %，设计产能 500 吨 / 年。",
        ):
            with self.subTest(value=value):
                self.check_gap(verify_and_score(value))

    def test_row_without_heading_uses_local_source_context_only(self) -> None:
        self.check_gap(verify_and_score(ROW, text=TABLE + "\n" + QUEUE))
        self.check_gap(verify_and_score(ROW.replace(" ", ""), text=TABLE))
        self.check_gap(
            verify_and_score("利用率为86.5%，同比增长", text="生产线利用率为86.5%，同比增长")
        )

    def test_support_levels_cannot_reuse_the_table(self) -> None:
        for key in ("PAIN-RULE-ONLY", "PAIN-BOTTLENECK", "PAIN-QUANT-HINT", "PAIN-BASELINE"):
            with self.subTest(key=key):
                self.check_gap(verify_and_score(TABLE, key=key))

    def test_header_and_row_cannot_be_spliced_with_lab_inventory(self) -> None:
        inventory = "实验室配备了检测仪器。"
        self.check_gap(verify_and_score(inventory, HEADER, ROW))
        self.check_gap(verify_and_score(inventory, ROW, text=inventory + TABLE))
        self.check_gap(verify_and_score("生产线统计\n实验室设备清单\n实际利用率86.5%"))
        self.check_gap(verify_and_score("生产线统计，实验室设备清单，实际利用率86.5%"))

    def test_no_splicing_lab_name_or_rule_and_production_metric(self) -> None:
        for other in (
            "实验室配置检测仪器若干。",
            "公司实验室提供样品检测。",
            "实验室送样须提前三天预约。",
            "实验室未披露样品积压数据。",
            "仓库库存积压等待发货。",
        ):
            with self.subTest(other=other):
                self.check_gap(verify_and_score(other, "生产线实际利用率86.5%。"))
                self.check_gap(verify_and_score(TABLE, other, fact="实验室设备利用率86.5%。"))

    def test_production_value_cannot_be_attributed_to_real_lab_queue(self) -> None:
        self.check_gap(verify_and_score(QUEUE, TABLE, fact="实验室设备利用率86.5%。"))
        self.check_gap(verify_and_score(QUEUE, TABLE, fact="实验室设备利用率很高。"))
        self.check_gap(verify_and_score(TABLE, QUEUE))
        self.check_gap(
            verify_and_score(QUEUE, TABLE, key="PAIN-CAPACITY-REBUTTAL", support=Support.REBUTTAL)
        )

    def test_independent_lab_row_in_mixed_quote(self) -> None:
        for separator in ("\n", "，", "；"):
            with self.subTest(separator=separator):
                quote = TABLE + separator + QUEUE
                result, score = verify_and_score(quote, fact=QUEUE)
                self.assertTrue(result.accepted, result.reasons)
                self.assertEqual(score.dimensions["pain"].anchor, 2)

    def test_same_sentence_reports_line_and_lab_separately(self) -> None:
        quote = "产线利用率为86.5%，实验室设备周转率为75%。"
        result, score = verify_and_score(quote)
        self.assertTrue(result.accepted, result.reasons)
        self.assertEqual(score.dimensions["pain"].anchor, 2)
        self.check_gap(verify_and_score(quote, fact="实验室设备周转率为86.5%。"))

    def test_unrelated_table_does_not_reclassify_lab_observations(self) -> None:
        quote = "本月实际排队时间中位数为4天。"
        text = TABLE + "。实验室送检运行记录\n" + quote
        result, score = verify_and_score(quote, text=text)
        self.assertTrue(result.accepted, result.reasons)
        self.assertEqual(score.dimensions["pain"].anchor, 2)

    def test_lab_observations_remain_scoreable(self) -> None:
        for quote in (QUEUE, "检测中心本月样品积压35批。", "实验设备周转率达到92%。"):
            for citations in ((quote,), (TABLE, quote), (quote, TABLE), (TABLE + "。" + quote,)):
                with self.subTest(citations=citations):
                    result, score = verify_and_score(
                        *citations, text=TABLE + "。" + quote, fact=quote
                    )
                    self.assertTrue(result.accepted, result.reasons)
                    self.assertEqual(score.dimensions["pain"].anchor, 2)
                    self.assertEqual(score.coverage, 0.25)

    def test_lab_counterevidence_survives_unrelated_table(self) -> None:
        result, score = verify_and_score(
            TABLE, SPARE, fact=SPARE, key="PAIN-CAPACITY-REBUTTAL", support=Support.REBUTTAL
        )
        self.assertTrue(result.accepted, result.reasons)
        self.assertEqual(score.dimensions["pain"].anchor, 0)

    def test_production_automation_and_pain_background_stay_unscored(self) -> None:
        result, score = verify_and_score(
            "本生产线由自动控制系统调节，产能利用率86.5%。",
            key="AUT-MENTION",
            dimension=Dimension.AUTOMATION,
        )
        self.assertTrue(result.needs_review, result.reasons)
        self.assertIsNone(score.dimensions["automation"].anchor)
        result, score = verify_and_score(TABLE, support=Support.BACKGROUND)
        self.assertTrue(result.accepted, result.reasons)
        self.assertIsNone(score.dimensions["pain"].anchor)

    def test_citation_and_date_gates_still_apply(self) -> None:
        result, _ = verify_and_score(TABLE, text=QUEUE)
        self.assertEqual(result.reason_code, RC.R_QUOTE_NOT_FOUND)
        result, _ = verify_and_score(TABLE, date="2021-01-01")
        self.assertEqual(result.reason_code, RC.R_DATE_OUT_OF_WINDOW)
