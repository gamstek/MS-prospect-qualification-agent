from dataclasses import replace
from types import SimpleNamespace

from mca_harness import domain
from mca_harness.evidence.academic_originals import (
    is_university_research_funding_fact,
    is_university_sample_method_fact,
    university_research_funding_fact,
    university_sample_method_fact,
)
from tests.test_acceptance import AcceptanceBase


class UniversityResearchFundingTests(AcceptanceBase):
    def setUp(self):
        super().setUp()
        self.entity, self.opportunity = self.add_entity(name="林华", unit="东川大学")
        self.team = "东川大学材料学院林华、白洋团队完成了复合材料的热分析。"
        self.funding = "研究获得省自然科学基金项目(SF-2025-117)的支持。"
        self.original = f"{self.team}\n{self.funding}"
        self.doc = self.add_document(text=self.original, url="https://material.sample.edu.cn/news/57",
                                     title="东川大学材料研究成果", source_id="S33", doc_type=domain.DocType.NEWS,
                                     access_level=domain.AccessLevel.ARTICLE_TEXT)
        self.flags = SimpleNamespace(thresholds={"qualification.bounded_weak_evidence": True})

    def _propose(self, text, *, doc=None, config=None):
        return university_research_funding_fact(doc or self.doc, text, self.entity, self.opportunity,
                                                config or self.flags)

    def test_scopes_lowest_funding_signal_to_named_team_and_two_original_quotes(self):
        proposal = self._propose(self.original)
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.judgment_key, "PUR-WEAK")
        self.assertEqual([part.quote for part in proposal.citations], [self.funding, self.team])
        self.assertTrue(is_university_research_funding_fact(
            proposal, self.doc, self.original, self.entity, self.opportunity, self.flags))
        for edited in (replace(proposal, fact="林华团队拥有 200 万元专项设备预算。"),
                       replace(proposal, additional_citations=()), replace(proposal, judgment_key="PUR-SPECIAL")):
            self.assertFalse(is_university_research_funding_fact(
                edited, self.doc, self.original, self.entity, self.opportunity, self.flags))

    def test_excludes_other_team_acknowledgments_and_funding_rates(self):
        for text in (f"署名：林华，东川大学材料学院。\n{self.funding}",
                     f"{self.team}\n西海大学材料学院徐亮课题组完成了新型聚合物的研究。\n{self.funding}",
                     f"{self.team}\n研究拟获得省自然科学基金项目(SF-2025-117)的支持。",
                     f"{self.team}\n研究获得省自然科学基金项目(SF-2025-117)最高可支持30万元资助。",
                     f"{self.team}\n研究获得测试技术合作项目(SF-2025-117)的支持。",
                     f"{self.team}\n研究获得项目组成员的支持。",
                     f"东川大学林华课题组计划开展复合材料研究。\n{self.funding}"):
            with self.subTest(text=text):
                self.assertIsNone(self._propose(text))
        self.assertIsNone(self._propose(self.original, doc=replace(self.doc, doc_type=domain.DocType.PAPER)))
        self.assertIsNone(self._propose(self.original, config=SimpleNamespace(thresholds={})))
        self.assertIsNone(self._propose(self.original, doc=replace(self.doc, publish_date=None)))
        self.assertIsNone(self._propose(self.original, doc=replace(self.doc, run_id="OTHER-RUN")))

    def test_general_search_original_must_match_the_registered_campus(self):
        registry = SimpleNamespace(supports={"directories": [
            {"units": ["东川大学"], "faculty": "https://campus.sample.edu.cn/staff"},
        ]})
        config = SimpleNamespace(thresholds=self.flags.thresholds, sources={"S33": registry})
        discovered = replace(self.doc, source_id="S29")
        self.assertIsNotNone(self._propose(self.original, doc=discovered, config=config))
        other = replace(discovered, url="https://sample.edu.cn.reposted.edu.cn/news/57")
        self.assertIsNone(self._propose(self.original, doc=other, config=config))


class UniversitySampleMethodTests(AcceptanceBase):
    def setUp(self):
        super().setUp()
        self.entity, self.opportunity = self.add_entity(name="林华", unit="东川大学")
        self.original = "东川大学材料学院林华、白洋团队以掺杂陶瓷薄膜为研究对象，采用X射线衍射完成了相结构分析。"
        self.doc = self.add_document(text=self.original, url="https://material.sample.edu.cn/news/58",
                                     title="东川大学材料研究成果", source_id="S33", doc_type=domain.DocType.NEWS,
                                     access_level=domain.AccessLevel.ARTICLE_TEXT)
        self.flags = SimpleNamespace(thresholds={"qualification.bounded_partial_evidence": True})

    def _propose(self, text, config=None):
        return university_sample_method_fact(self.doc, text, self.entity, self.opportunity, config or self.flags)

    def test_same_team_named_sample_and_actual_method_support_partial_integration(self):
        proposal = self._propose(self.original)
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.judgment_key, "INT-PARTIAL")
        self.assertIn("掺杂陶瓷薄膜", proposal.fact)
        self.assertIn("X射线衍射", proposal.fact)
        self.assertEqual(proposal.quote, self.original)
        self.assertTrue(is_university_sample_method_fact(
            proposal, self.doc, self.original, self.entity, self.opportunity, self.flags))
        self.assertFalse(is_university_sample_method_fact(
            replace(proposal, fact=proposal.fact + "设备具备原生接口，可直接接入。"),
            self.doc, self.original, self.entity, self.opportunity, self.flags))

    def test_no_credit_for_generic_procedure_attribution_or_planned_use(self):
        for original in (
            "东川大学林华团队完成围岩应力调控和结构充填工业性试验。",
            "东川大学林华团队以上述样品为研究对象，采用X射线衍射完成了相结构分析。",
            "东川大学林华团队以掺杂陶瓷薄膜为研究对象，拟采用X射线衍射，已完成前期准备工作。",
            "东川大学林华团队制备掺杂陶瓷薄膜。另一团队采用X射线衍射完成了相结构分析。",
            "东川大学林华团队以掺杂陶瓷薄膜为研究对象，引用文献中另一团队采用X射线衍射的结果，完成了对比。",
            "东川大学林华团队以材料处理系统为研究对象，采用X射线衍射完成了效果评估。",
        ):
            with self.subTest(original=original):
                self.assertIsNone(self._propose(original))
        self.assertIsNone(self._propose(self.original, config=SimpleNamespace(thresholds={})))

    def test_production_verifier_scores_sample_details_but_rejects_claimed_connection(self):
        proposal = self._propose(self.original)
        claims = [proposal, replace(proposal, fact=proposal.fact + "已完成仪器对接。")]
        accepted, rejected = self.verify(self.entity, self.opportunity, claims,
                                         {self.doc.document_id: self.doc}, {self.doc.document_id: self.original})
        self.assertTrue(accepted.accepted)
        self.assertEqual(accepted.claim.validated_anchor, 2)
        self.assertIs(rejected.status, domain.ClaimStatus.REJECTED)
