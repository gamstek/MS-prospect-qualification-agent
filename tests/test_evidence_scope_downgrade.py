"""Synthetic regressions for exact annual statements and usable review leads."""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date

from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.domain import (
    AccessLevel,
    ClaimDecision,
    ClaimProposal,
    ClaimStatus,
    Dimension,
    DocType,
    DocumentVersion,
    OpportunityScore,
    Run,
    Support,
    ToolObservation,
    Track,
)
from mca_harness.evidence.financial_tables import (
    ISSUER_RD_EXPENSE_WEAK_REASON,
    annual_issuer_rd_expense_proposal,
)
from mca_harness.evidence.issuer_facts import issuer_report_proposals
from mca_harness.evidence.verifier import VerifyContext, verify_claim
from mca_harness.reporting.information import build_information_profiles
from mca_harness.reporting.information_types import InformationProfile
from tests.test_scoring import CFG, make_doc, make_entity, make_opp

ISSUER = "青岑示例材料股份有限公司"
CUTOFF = "2026-12-01"
ROW = "研发费用 1,234.50 300.01"
STATEMENT = "母公司利润表\n2025年1-12月\n单位：万元\n项目 2025年度 2024年度\n" + ROW
PLATFORM = "公司聚焦实验室自动化，实现两套高通量自动化平台上线。"


class EvidenceScopeDowngradeTests(unittest.TestCase):
    def context(self, doc: DocumentVersion, text: str, *, academic: bool = False) -> VerifyContext:
        """Build a synthetic opportunity and original without side effects."""
        track = Track.ACADEMIC if academic else Track.INDUSTRY
        name = "示例甲" if academic else ISSUER
        unit = "青岑示例大学" if academic else ISSUER
        entity = make_entity(track=track, canonical_name=name, primary_unit=unit, group_name="")
        opp = make_opp(track=track, execution_unit=unit)
        return VerifyContext(
            run_id=opp.run_id,
            cutoff=date.fromisoformat(CUTOFF),
            config=CFG,
            store=None,
            opportunity=opp,
            entity=entity,
            documents={doc.document_id: doc},
            texts={doc.document_id: text},
        )

    def annual(self, cover: str, statement: str = STATEMENT) -> tuple[DocumentVersion, str]:
        """Build a two-page excerpt with exact PDF page boundaries."""
        text = f"{cover}\n{statement}"
        doc = make_doc(
            source_id="S11",
            doc_type=DocType.ANNUAL_REPORT,
            publisher=ISSUER,
            url="https://static.cninfo.com.cn/finalpage/2026-04-21/fixture.pdf",
            title=f"{ISSUER} 2025年年度报告全文",
            publish_date="2026-04-21",
            locator_kind="page",
            identifiers={"pdf_page_ranges": [[0, len(cover)], [len(cover) + 1, len(text)]]},
        )
        return doc, text

    def score(self, ctx: VerifyContext, result: ClaimDecision) -> OpportunityScore:
        """Run the same scorer used for annual reports and reviewable gaps."""
        return evaluate_opportunity(
            ctx.opportunity,
            [result.claim],
            ctx.documents,
            ctx.config,
            entity=ctx.entity,
            cutoff=CUTOFF,
        )

    def profile(
        self,
        ctx: VerifyContext,
        doc: DocumentVersion,
        result: ClaimDecision | None = None,
    ) -> InformationProfile:
        """Exercise frozen information extraction through the public reporting entry."""
        root = ctx.opportunity
        observation = ToolObservation(
            "OBS",
            root.run_id,
            root.opportunity_id,
            "TASK",
            "read_document",
            document_ids=(doc.document_id,),
        )
        result_claims = [result.claim] if result else []
        return build_information_profiles(
            Run(root.run_id, CUTOFF),
            CFG,
            {
                "entities": [ctx.entity],
                "opportunities": [root],
                "documents": ctx.documents,
                "claims": result_claims,
                "observations": [observation],
                "scores": {root.opportunity_id: self.score(ctx, result)} if result else {},
            },
            traceable={result.claim.claim_id} if result and result.accepted else set(),
            read_text=ctx.texts.__getitem__,
        )[root.opportunity_id]

    def test_current_parent_statement_supports_only_anchor_one(self) -> None:
        for cover in (
            f"{ISSUER}2025年年度报告",
            f"{ISSUER} 2025年年度报告全文",
            f"{ISSUER}\n2025年年度报告",
            f"{ISSUER}\r\n\r\n  2025年年度报告全文",
        ):
            with self.subTest(cover=cover):
                doc, text = self.annual(cover)
                ctx = self.context(doc, text)
                proposals = [
                    p
                    for p in issuer_report_proposals(
                        doc,
                        text,
                        ctx.entity,
                        ctx.opportunity,
                        CFG,
                    )
                    if p.judgment_key == "PUR-WEAK"
                ]
                self.assertEqual(len(proposals), 1)
                (proposal,) = proposals
                result = verify_claim(proposal, ctx)
                self.assertEqual(result.status, ClaimStatus.ACCEPTED)
                self.assertIn(ISSUER_RD_EXPENSE_WEAK_REASON, result.reasons)
                self.assertEqual(result.claim.quote, ROW)
                self.assertIn("12,345,000.00 元人民币", result.claim.fact)
                self.assertIn("单位:万元", result.claim.additional_citations[0].quote)
                self.assertEqual(self.score(ctx, result).dimensions["purchasing_power"].anchor, 1)
                self.assertNotIn(
                    Dimension.PURCHASING_POWER,
                    self.profile(ctx, doc, result).estimates,
                )
                self.assertTrue(any(p.excerpt == ROW for p in self.profile(ctx, doc).leads))

    def test_annual_wrong_issuer_period_currency_and_statement_stay_unscored(self) -> None:
        cover = f"{ISSUER} 2025年年度报告全文"
        for title, statement in (
            (f"{ISSUER} 2025年年度报告摘要", STATEMENT),
            (f"另一个{ISSUER} 2025年年度报告全文", STATEMENT),
            (f"另一公司 2025年年度报告全文\n{cover}", STATEMENT),
            (cover.replace("2025", "2024"), STATEMENT),
            (cover, STATEMENT.replace("1-12月", "1-6月")),
            (cover, STATEMENT.replace("2025年度 2024年度", "2024年度 2025年度")),
            (cover, STATEMENT.replace("万元", "万元 币种：港元")),
            (cover, STATEMENT.replace("万元", "万元\n单位：元")),
            (cover, STATEMENT.replace("母公司利润表", "合并利润表")),
        ):
            with self.subTest(title=title, statement=statement):
                doc, text = self.annual(title, statement)
                ctx = self.context(doc, text)
                self.assertIsNone(
                    annual_issuer_rd_expense_proposal(
                        doc,
                        text,
                        ctx.entity,
                        ctx.opportunity,
                        CFG,
                    )
                )

    def test_annual_wrong_scope_access_and_cutoff_do_not_pass(self) -> None:
        doc, text = self.annual(f"{ISSUER}2025年年度报告")
        ctx = self.context(doc, text)
        proposal = annual_issuer_rd_expense_proposal(doc, text, ctx.entity, ctx.opportunity, CFG)
        self.assertIsNotNone(proposal)
        for target in (
            replace(ctx.opportunity, site="示例基地"),
            replace(ctx.opportunity, project_ref="FIX-P001"),
            replace(ctx.opportunity, lot_ref="LOT-P001"),
            replace(ctx.opportunity, execution_unit="另一法人"),
        ):
            with self.subTest(target=target):
                self.assertIsNone(
                    annual_issuer_rd_expense_proposal(
                        doc,
                        text,
                        ctx.entity,
                        target,
                        CFG,
                    )
                )
                result = verify_claim(proposal, replace(ctx, opportunity=target))
                self.assertIsNone(result.claim.validated_anchor)
        summary = replace(doc, access_level=AccessLevel.ABSTRACT)
        self.assertIsNone(
            annual_issuer_rd_expense_proposal(
                summary,
                text,
                ctx.entity,
                ctx.opportunity,
                CFG,
            )
        )
        late = verify_claim(proposal, replace(ctx, cutoff=date(2026, 4, 20)))
        self.assertEqual(late.reason_code, "R_DATE_AFTER_CUTOFF")
        wrong_column = replace(
            proposal,
            fact=proposal.fact.replace("12,345,000.00", "3,000,100.00"),
        )
        self.assertIsNone(verify_claim(wrong_column, ctx).claim.validated_anchor)

    def test_annual_issuer_expense_cannot_be_relabelled_as_site_funding(self) -> None:
        site = "青岑示例基地"
        quote = f"{ISSUER}报告期内研发费用为1234.50万元，另披露{site}已启动试样检测。"
        doc = make_doc(
            source_id="S11",
            doc_type=DocType.ANNUAL_REPORT,
            title=f"{ISSUER} 2025年度报告 {site}",
            publish_date="2026-04-21",
        )
        ctx = self.context(doc, quote)
        opp = replace(
            ctx.opportunity,
            project_ref="FIX-P001",
            execution_unit=site,
            opportunity_type="site_research",
            site=site,
        )
        ctx = replace(ctx, opportunity=opp)
        proposal = ClaimProposal(
            "PUR-UNIT-FUND",
            Dimension.PURCHASING_POWER,
            f"{site}经费为1234.50万元。",
            quote,
            "正文第1段",
            doc.document_id,
            applicable_unit=site,
            fact_class="purchase.unit_project_fund",
        )
        result = verify_claim(proposal, ctx)
        self.assertEqual(result.status, ClaimStatus.GAP)
        self.assertIsNone(self.score(ctx, result).dimensions["purchasing_power"].anchor)
        self.assertNotIn(Dimension.PURCHASING_POWER, self.profile(ctx, doc, result).estimates)

    def test_automated_production_without_a_lab_step_cannot_support_partial_tier(self) -> None:
        cover = f"{ISSUER} 2025年年度报告全文"
        for passage, anchor in (
            (
                (
                    "公司采用自主生产、委托加工生产、技术合作生产等多种生产模式，"
                    "通过自动化生产降低生产成本、提高生产效率。"
                ),
                None,
            ),
            ("公司生产自动化程度不断提高，制造流程已实现数字化。", None),
            ("公司建立了实验室支持自动化生产降本。", None),
            ("公司检测中心已采用自动进样仪器检测陶瓷试样。", 2),
        ):
            with self.subTest(passage=passage):
                doc, text = self.annual(cover, passage)
                ctx = self.context(doc, text)
                result = verify_claim(
                    ClaimProposal(
                        "AUT-PARTIAL",
                        Dimension.AUTOMATION,
                        passage,
                        passage,
                        "第2页",
                        doc.document_id,
                        applicable_unit=ISSUER,
                        fact_class="automation.partial",
                    ),
                    ctx,
                )
                self.assertEqual(self.score(ctx, result).dimensions["automation"].anchor, anchor)
                if anchor is None:
                    self.assertEqual(result.status, ClaimStatus.GAP)
                    self.assertIn("生产流程", " ".join(result.reasons))
                    raw = self.profile(ctx, doc)
                    self.assertTrue(any(p.dimension is Dimension.AUTOMATION for p in raw.leads))
                    self.assertNotIn(Dimension.AUTOMATION, raw.estimates)

    def test_explicit_lims_activation_supports_review_only_in_use_estimate(self) -> None:
        doc = make_doc(title=f"{ISSUER} 测试部记录", doc_type=DocType.NEWS)
        for passage, estimated in (
            ("测试部已启用LIMS。", 3),
            ("测试部提及LIMS，已启用MES。", 1),
        ):
            with self.subTest(passage=passage):
                ctx = self.context(doc, passage)
                proposal = ClaimProposal(
                    "AUT-MENTION",
                    Dimension.AUTOMATION,
                    passage,
                    passage,
                    "正文第1段",
                    doc.document_id,
                    applicable_unit=ISSUER,
                    fact_class="automation.mention",
                )
                result = verify_claim(proposal, ctx)
                self.assertEqual(self.score(ctx, result).dimensions["automation"].anchor, 1)
                self.assertEqual(
                    self.profile(ctx, doc).estimates[Dimension.AUTOMATION].anchor, estimated
                )

    def test_production_and_generic_quality_keep_sources_without_estimates(self) -> None:
        doc = make_doc(title=f"{ISSUER} 业务简报", doc_type=DocType.NEWS)
        for passage in (
            "已部署自动化生产线，使用机器视觉在线自动检测产品。",
            "采用生产线机器视觉系统自动检测取样样品。",
            "建立了质量管理体系并设有检测中心。",
            "设有检测中心，生产线采用MES系统归档生产记录。",
        ):
            with self.subTest(passage=passage):
                quote = f"{ISSUER}{passage}"
                ctx = self.context(doc, quote)
                proposal = ClaimProposal(
                    "AUT-MENTION",
                    Dimension.AUTOMATION,
                    "已实现实验室自动化。",
                    quote,
                    "正文第1段",
                    doc.document_id,
                    applicable_unit=ISSUER,
                    fact_class="automation.mention",
                )
                result = verify_claim(proposal, ctx)
                self.assertEqual(result.status, ClaimStatus.GAP)
                self.assertIsNone(self.score(ctx, result).dimensions["automation"].anchor)
                for profile in (self.profile(ctx, doc, result), self.profile(ctx, doc)):
                    self.assertNotIn(Dimension.AUTOMATION, profile.estimates)
                    leads = [p for p in profile.leads if p.dimension is Dimension.AUTOMATION]
                    self.assertTrue(leads)
                    self.assertTrue(all(p.excerpt in quote and p.url == doc.url for p in leads))
                    self.assertTrue(all(p.locator and p.reason and p.next_step for p in leads))

    def test_public_training_and_same_team_use_have_distinct_outcomes(self) -> None:
        doc = make_doc(title="青岑示例大学公共仪器培训通知", doc_type=DocType.NEWS)
        for quote, anchor in (
            ("青岑示例大学共享中心面向师生演示自动进样仪器并接受培训报名。", None),
            ("青岑示例大学示例甲课题组已使用自动进样系统测量陶瓷试样的粒度。", 1),
        ):
            with self.subTest(quote=quote):
                ctx = self.context(doc, quote, academic=True)
                proposal = ClaimProposal(
                    "AUT-MENTION",
                    Dimension.AUTOMATION,
                    quote,
                    quote,
                    "正文第1段",
                    doc.document_id,
                    applicable_unit=ctx.opportunity.execution_unit,
                    fact_class="automation.mention",
                )
                result = verify_claim(proposal, ctx)
                self.assertEqual(self.score(ctx, result).dimensions["automation"].anchor, anchor)
                if anchor is None:
                    profile = self.profile(ctx, doc, result)
                    self.assertEqual(result.status, ClaimStatus.GAP)
                    self.assertNotIn(Dimension.AUTOMATION, profile.estimates)
                    self.assertTrue(any(p.separate and p.excerpt == quote for p in profile.leads))

    def test_unsupported_platform_in_use_claim_reuses_the_cited_activation(self) -> None:
        cover = f"{ISSUER} 2025年年度报告"
        doc, text = self.annual(cover, PLATFORM)
        ctx = self.context(doc, text)
        (automatic,) = issuer_report_proposals(doc, text, ctx.entity, ctx.opportunity, CFG)
        inflated = replace(
            automatic,
            judgment_key="AUT-IN-USE",
            fact_class="automation.in_use",
            fact="实验室自动化平台已持续投入使用。",
            proposed_anchor=3,
        )
        decision = verify_claim(inflated, ctx)
        self.assertEqual(decision.claim.fact, automatic.fact)
        self.assertEqual(decision.claim.quote, automatic.quote)
        self.assertEqual(self.score(ctx, decision).dimensions["automation"].anchor, 1)
        self.assertNotIn(Dimension.AUTOMATION, self.profile(ctx, doc, decision).estimates)

    def test_only_explicit_manual_laboratory_work_supports_anchor_zero(self) -> None:
        doc = make_doc(title=f"{ISSUER} 实验室记录", doc_type=DocType.NEWS)
        for content, anchor in (
            ("建有质量管理体系和检测中心。", None),
            ("实验室的样品制备全程手工完成，电子记录情况待核。", None),
            ("实验室的样品制备全程手工完成，没有电子记录。", 0),
        ):
            with self.subTest(content=content):
                quote = f"{ISSUER}{content}"
                ctx = self.context(doc, quote)
                proposal = ClaimProposal(
                    "AUT-MANUAL",
                    Dimension.AUTOMATION,
                    quote,
                    quote,
                    "正文第1段",
                    doc.document_id,
                    applicable_unit=ISSUER,
                    fact_class="automation.rebuttal_manual",
                    support=Support.REBUTTAL,
                )
                result = verify_claim(proposal, ctx)
                self.assertEqual(self.score(ctx, result).dimensions["automation"].anchor, anchor)


if __name__ == "__main__":
    unittest.main()
