from __future__ import annotations

import gzip
import unittest
from dataclasses import replace
from types import SimpleNamespace

from mca_harness.decision import scoring
from mca_harness.domain import ClaimProposal, ClaimStatus, Dimension, DocType, Support, WindowStatus
from mca_harness.evidence.financial_tables import (
    ISSUER_RD_EXPENSE_WEAK_REASON, annual_issuer_rd_expense_proposal, annual_revenue_proposals,
)
from mca_harness.evidence.gap import G_PROJECT_FUNDING_UNCONFIRMED, build_gaps
from mca_harness.evidence.verifier import VerifyContext, verify_claim
from mca_harness.tools.industry_originals import environmental_decision_route, industry_official_hit, issuer_original_routes
from mca_harness.tools.project_scope import disclosed_project_scopes
from mca_harness.tools.reader import _public_document_body
from tests.test_scoring import CFG, make_doc, make_entity, make_opp


ISSUER = "示例新材料股份有限公司"
CUTOFF = "2026-12-01"


class OfficialIndustryOriginalTests(unittest.TestCase):
    def setUp(self):
        self.entity = make_entity(canonical_name=ISSUER, primary_unit=ISSUER)
        self.opp = make_opp(execution_unit=ISSUER, window_status=WindowStatus.IN_RESEARCH)

    def context(self, document, text):
        return VerifyContext(run_id=self.opp.run_id, cutoff=CUTOFF, config=CFG, store=None,
                             opportunity=self.opp, entity=self.entity, documents={document.document_id: document},
                             texts={document.document_id: text})

    def test_statement_row_binds_period_column_scope_and_units(self):
        header = f"{ISSUER}2025年年度报告\n公司代码:600123\n公司网址 www.example.cn\n"
        group = ("合并利润表\n2025年1-12月\n单位:万元 币种:人民币\n项目 附注 2025年度 2024年度\n"
                 "其中:营业收入 七、61 80,000.50 42,000.00")
        entity = ("母公司利润表\n2025年1-12月\n单位:元 币种:人民币\n项目 附注 2025年度 2024年度\n"
                  "一、营业收入 十九、4 608,000,000.00 411,000,000.00\n"
                  "研发费用 51,073,775.02 45,964,275.21")
        text = "\n".join((header, group, entity))
        offsets = [[0, len(header)], [len(header) + 1, len(header) + 1 + len(group)],
                   [len(header) + 2 + len(group), len(text)]]
        document = make_doc(doc_type=DocType.ANNUAL_REPORT, source_id="S11",
                            url="https://static.cninfo.com.cn/finalpage/2026-04-20/1000000001.PDF",
                            publish_date="2026-04-20", identifiers={"pdf_page_ranges": offsets}, locator_kind="page")
        first, second = annual_revenue_proposals(document, text, self.entity, self.opp)
        context = self.context(document, text)
        for proposal in (first, second):
            self.assertEqual(verify_claim(proposal, context).status, ClaimStatus.ACCEPTED)
        for invalid in (
            replace(first, fact=first.fact.replace("800,005,000.00", "420,000,000.00")),
            replace(first, additional_citations=second.additional_citations),
            replace(second, fact=second.fact.replace("母公司单体", "合并")),
        ):
            self.assertEqual(verify_claim(invalid, context).status, ClaimStatus.REJECTED)
        self.assertEqual(scoring._parse_revenue_text(second.fact)["scope"], "entity")
        routes = issuer_original_routes(document, text, ISSUER, CFG.policy)
        self.assertEqual(routes["investment_filing"]["stock_code"], "600123")
        self.assertEqual(routes["environmental_trial"]["domain"], "gov.cn")

        rd = annual_issuer_rd_expense_proposal(document, text, self.entity, self.opp, CFG)
        decision = verify_claim(rd, context)
        self.assertEqual(decision.claim.validated_anchor, 1)
        self.assertIn(ISSUER_RD_EXPENSE_WEAK_REASON, decision.reasons)
        self.assertIn("51,073,775.02 元", rd.fact)
        score = scoring.evaluate_opportunity(self.opp, [decision.claim], context.documents, CFG,
                                             entity=self.entity, cutoff=CUTOFF)
        gaps = build_gaps(self.opp, score, [decision.claim], CFG, run_id=self.opp.run_id)
        funding_gap, = [gap for gap in gaps if gap.reason_code == G_PROJECT_FUNDING_UNCONFIRMED]
        self.assertEqual(funding_gap.judgment_key, "PUR-UNIT-FUND")
        self.assertTrue(funding_gap.suggested_cards)
        for invalid in (
            replace(rd, fact=rd.fact.replace("51,073,775.02", "45,964,275.21")),
            replace(rd, fact=rd.fact.replace("研发费用", "专用设备采购预算")),
            replace(rd, fact=rd.fact.replace("母公司单体", "合并")),
            replace(rd, additional_citations=first.additional_citations),
            replace(rd, judgment_key="PUR-UNIT-FUND", fact_class="purchase.unit_project_fund"),
        ):
            self.assertNotEqual(verify_claim(invalid, context).status, ClaimStatus.ACCEPTED)
        for other_opp in (
            replace(self.opp, execution_unit=f"{ISSUER}某基地"),
            replace(self.opp, project_ref="TEST-PROJECT"),
            replace(self.opp, opportunity_type="project_research", parent_opportunity_id=self.opp.opportunity_id),
        ):
            self.assertIsNone(annual_issuer_rd_expense_proposal(document, text, self.entity, other_opp, CFG))

    def test_environment_approval_does_not_inherit_site_or_purchaser_role(self):
        text = ("环审〔2025〕15号\n关于极薄材料试验线项目环境影响报告表的批复\n"
                f"{ISSUER}：\n报来《极薄材料试验线项目环境影响报告表》收悉。现批复如下。\n"
                "项目位于示例园区的另一公司现有厂房。")
        document = make_doc(doc_type=DocType.PROJECT_RECORD, source_id="S29",
                            url="https://www.example.gov.cn/attachment/863.pdf", publish_date="2025-08-07")
        scope, = disclosed_project_scopes(document, text, ISSUER)
        self.assertEqual(scope["subject"], ISSUER)
        self.assertEqual(scope["subject_role"], "environmental_approval_addressee")
        self.assertNotIn("buyer", scope)
        self.assertEqual(disclosed_project_scopes(document, text, f"另一{ISSUER}"), [])
        self.assertIsNotNone(industry_official_hit("environmental_trial", document.url,
            "关于极薄材料试验线项目环境影响报告表的批复", text, named=True, policy=CFG.policy))
        self.assertIsNone(industry_official_hit("environmental_trial", document.url,
            "关于年产十万吨生产线环境影响报告表的批复", text, named=True, policy=CFG.policy))

    def test_compressed_original_is_decoded_and_truncation_fails(self):
        content = b"%PDF-1.7 original document"
        packed = gzip.compress(content)
        self.assertEqual(_public_document_body(packed), content)
        with self.assertRaises(EOFError):
            _public_document_body(packed[:-4])

    def test_pollution_limits_and_environmental_conditions_do_not_score_as_funding(self):
        condition = "项目环保投资纳入工程投资概算并予以落实。"
        limits = "项目化学需氧量年排放限值为十三吨，按规定控制排放。"
        title = "某材料生产线建设项目环境影响报告表批复"
        text = "\n".join((title, condition, limits))
        document = make_doc(doc_type=DocType.OTHER, title=title, source_id="S19",
                            url="https://www.example.gov.cn/attachment/863.pdf", publish_date="2025-08-07")
        context = self.context(document, text)
        proposal = ClaimProposal("PUR-PROJECT-FUND", Dimension.PURCHASING_POWER,
                                 condition, condition, "批复正文", document.document_id,
                                 applicable_unit=ISSUER)
        decision = verify_claim(proposal, context)
        self.assertEqual(decision.status, ClaimStatus.ACCEPTED)
        self.assertEqual(decision.claim.support, Support.BACKGROUND)
        self.assertIsNone(decision.claim.validated_anchor)
        decision = verify_claim(replace(proposal, fact=limits, quote=limits), context)
        self.assertEqual(decision.status, ClaimStatus.REJECTED)

    def test_an_official_intake_listing_nominates_the_named_approval(self):
        result = SimpleNamespace(
            title=f"{ISSUER}极薄材料试验线项目环境影响报告表受理公告",
            url="https://www.example.gov.cn/public/118.html", publish_date="2025-08-07",
            identifiers={"search_mode": "industry_environmental_trial"})
        route = environmental_decision_route([SimpleNamespace(items=[result])], ISSUER, CFG.policy, CUTOFF)
        self.assertIn('"极薄材料试验线项目" 批复', route["query"])
        result.url = "https://example.com/118.html"
        self.assertIsNone(environmental_decision_route([SimpleNamespace(items=[result])], ISSUER, CFG.policy, CUTOFF))
