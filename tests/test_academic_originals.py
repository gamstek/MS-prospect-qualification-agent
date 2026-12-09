import json
from dataclasses import replace
from types import SimpleNamespace

from mca_harness import domain
from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.evidence.academic_originals import (
    PROFILE_SNAPSHOT,
    faculty_research_link,
    faculty_research_links,
    is_university_research_funding_fact,
    is_university_sample_method_fact,
    university_research_funding_fact,
    university_sample_method_fact,
)
from mca_harness.reporting.publish import check_original_evidence
from mca_harness.reporting.report import traceability_check
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import ExecutionResult
from tests.test_acceptance import AcceptanceBase


class UniversityFacultySnapshotTests(AcceptanceBase):
    def setUp(self):
        super().setUp()
        self.entity, self.opportunity = self.add_entity(name="林华", unit="东川大学", identity="pending")
        self.identity = "林华任东川大学材料学院教授，主持该实验组的日常工作。"
        self.transfer = "实验组与合作方采用双签交割单，样品离开实验室前由双方复核。"
        self.funding = "项目合作依托先进陶瓷产业协同计划。"
        self.original = "\n".join(("实验组工作手记", self.identity, self.transfer, self.funding,
                                    "版权所有:东川大学 陕ICP备05001571号"))
        self.doc = self.add_document(text=self.original, title="实验组工作手记", publisher="",
                                     url="https://people.sample.edu.cn/lin/team", publish_date=None,
                                     source_id="S29", doc_type=domain.DocType.NEWS,
                                     access_level=domain.AccessLevel.ARTICLE_TEXT)
        self.documents = {self.doc.document_id: self.doc}
        self.texts = {self.doc.document_id: self.original}

    def test_keeps_model_selected_background_and_followup_from_unstructured_webpage(self):
        observation = domain.ToolObservation("OBS-profile", self.run.run_id, self.opportunity.opportunity_id,
                                             "T-profile", "read_document", document_ids=(self.doc.document_id,))
        execution = ExecutionResult(observation, (self.doc,), self.texts)
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "test"))
        self.addCleanup(planner.close)
        response = {"claims": []}

        def read_original(system, user):
            self.assertIn("保留有价值的意外发现", system)
            self.assertEqual(json.loads(user)["documents"][0]["text"], self.original)
            return response

        planner._chat = read_original
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object(), planner=planner)
        def evaluate():
            return runner._claims_for_executions(self.run, self.opportunity, self.entity, [execution],
                                                 now=self.doc.fetched_at)[0]
        self.assertEqual(evaluate(), [])
        response["claims"] = [
            {"judgment_key": "DIR-IDENTITY", "fact": "林华任东川大学材料学院教授。", "quote": self.identity,
             "document_id": self.doc.document_id, "locator": "正文第一段"},
            {"judgment_key": "COM-GENERIC", "support": "background", "fact": self.transfer, "quote": self.transfer,
             "document_id": self.doc.document_id, "locator": "正文第二段",
             "additional_citations": [{"quote": self.identity, "locator": "正文第一段"}]},
        ]
        response["leads"] = [{"kind": "search_term", "value": "先进陶瓷产业协同计划",
                              "document_id": self.doc.document_id, "quote": self.funding}]
        decisions = evaluate()
        self.assertEqual(len(decisions), 2)
        self.assertTrue(all(decision.accepted for decision in decisions),
                        [(decision.reason_code, decision.reasons) for decision in decisions])
        claims = [decision.claim for decision in decisions]
        self.assertTrue(all(PROFILE_SNAPSHOT in claim.reasons and claim.validated_anchor is None for claim in claims))
        self.assertEqual([lead["value"] for lead in observation.article_reading["leads"]], ["先进陶瓷产业协同计划"])
        issues, ids = check_original_evidence(claims, self.documents, read_text=self.ledger.get_verified_document_text,
                                              min_quote=8, cutoff=self.run.cutoff_date)
        self.assertEqual(issues, [])
        self.assertEqual(len(ids), len(claims))

    def test_undated_university_page_still_requires_subject_publisher_and_valid_snapshot(self):
        proposal = domain.ClaimProposal(
            "PUR-WEAK", domain.Dimension.PURCHASING_POWER, self.funding, self.funding, "正文第三段",
            self.doc.document_id, applicable_unit=self.opportunity.execution_unit, support=domain.Support.BACKGROUND,
            additional_citations=(domain.CitationExcerpt(self.identity, "正文第一段"),))
        profile = replace(self.doc, title="林华 · 实验组工作手记")
        from_profile = replace(proposal, support=domain.Support.SUPPORT, additional_citations=())
        decision, = self.verify(self.entity, self.opportunity, [from_profile],
                                {profile.document_id: profile}, self.texts)
        self.assertTrue(decision.accepted)
        self.assertIs(decision.claim.support, domain.Support.BACKGROUND)
        self.assertIsNone(decision.claim.validated_anchor)
        for doc, edit in (
            (self.doc, replace(proposal, additional_citations=())),
            (replace(self.doc, url="https://people.sample.edu.cn.other.cn/lin/team"), proposal),
            (replace(self.doc, fetched_at="2026-11-26T00:00:00Z"), proposal),
        ):
            with self.subTest(url=doc.url, edit=edit.support, time=doc.fetched_at, citations=len(edit.citations)):
                decision, = self.verify(self.entity, self.opportunity, [edit], {doc.document_id: doc}, self.texts)
                self.assertFalse(decision.accepted)

    def test_static_homepage_does_not_need_a_publication_date_or_fetch_timestamp(self):
        profile = replace(self.doc, title="林华 · 实验组工作手记", fetched_at=None)
        proposal = domain.ClaimProposal(
            "DIR-MENTION", domain.Dimension.DIRECTION, self.transfer, self.transfer, "正文第二段",
            profile.document_id, applicable_unit=self.opportunity.execution_unit)
        decision, = self.verify(self.entity, self.opportunity, [proposal], {profile.document_id: profile}, self.texts)
        self.assertTrue(decision.accepted)
        self.assertIs(decision.claim.support, domain.Support.BACKGROUND)
        issues, ids = check_original_evidence([decision.claim], {profile.document_id: profile},
                                              read_text=self.ledger.get_verified_document_text,
                                              min_quote=8, cutoff=self.run.cutoff_date)
        self.assertEqual(issues, [])
        self.assertEqual(ids, {decision.claim.claim_id})

    def test_verified_profile_direction_scores_and_passes_report_traceability(self):
        direction = "研究方向为氧化物薄膜制备及其光学表征技术。"
        original = f"{self.identity}\n{direction}\n{self.funding}"
        profile = self.add_document(
            text=original, title="林华", publisher="东川大学",
            url=self.doc.url, source_id="S29", publish_date=None, doc_type=domain.DocType.NEWS,
            access_level=domain.AccessLevel.ARTICLE_TEXT)
        indexed = self.add_document(text=direction, access_level=domain.AccessLevel.METADATA)
        documents = {doc.document_id: doc for doc in (profile, indexed)}
        proposal = domain.ClaimProposal(
            "DIR-MENTION", domain.Dimension.DIRECTION, direction, direction, "正文",
            profile.document_id, applicable_unit=self.opportunity.execution_unit, fact_class="direction.mention")
        decisions = self.verify(self.entity, self.opportunity, [
            proposal, replace(proposal, document_id=indexed.document_id),
            replace(proposal, fact=self.funding, quote=self.funding),
        ], documents, {profile.document_id: original, indexed.document_id: direction})
        profile_claim, index_claim, funding_claim = (decision.claim for decision in decisions)
        self.assertEqual([claim.validated_anchor for claim in (profile_claim, index_claim, funding_claim)], [1, None, None])
        stale_index_claim = replace(index_claim, support=domain.Support.SUPPORT, validated_anchor=1)
        claims = [profile_claim, stale_index_claim, funding_claim]
        score = evaluate_opportunity(self.opportunity, claims, documents, self.config,
                                     now=profile.fetched_at, entity=self.entity, cutoff=self.run.cutoff_date)
        self.assertEqual(score.dimensions["direction"].claim_ids, (profile_claim.claim_id,))
        issues = traceability_check(scores=[score], claims=claims, documents=documents,
                                    config=self.config, cutoff=self.run.cutoff_date)
        self.assertEqual(issues, [])
        issues, traceable = check_original_evidence(claims, documents, read_text=self.ledger.get_verified_document_text,
                                                     min_quote=8, cutoff=self.run.cutoff_date)
        self.assertEqual(issues, [])
        self.assertIn(profile_claim.claim_id, traceable)
        self.ledger.save_score(score)
        legacy = replace(score, score_id="SC-old-profile", computed_at="2020-01-01T00:00:00Z")
        self.ledger.save_score(legacy)
        self.assertEqual([row.score_id for row in self.ledger.list_scores(self.run.run_id)],
                         [legacy.score_id, score.score_id])
        self.assertEqual(self.ledger.get_score(self.opportunity.opportunity_id, self.run.run_id).score_id,
                         score.score_id)

    def test_generic_faculty_header_uses_current_appointment_and_follows_bare_group_site(self):
        role = "2022.06-至今，东川大学材料学院教授"
        direction = "研究方向：金属薄膜制备和残余应力表征。"
        site = "课题组网站：team.sample.edu.cn"
        original = "\n".join(("师资队伍 在职教工", "林 华 教授", "林 华", role, direction, site))
        profile = self.add_document(
            text=original, title="林 华 教授", publisher="people.sample.edu.cn", url=self.doc.url,
            source_id="S29", publish_date=None, doc_type=domain.DocType.NEWS,
            access_level=domain.AccessLevel.ARTICLE_TEXT)
        proposal = domain.ClaimProposal("DIR-MENTION", domain.Dimension.DIRECTION, direction, direction,
                                        "研究方向", profile.document_id,
                                        applicable_unit=self.opportunity.execution_unit)
        for text, accepted in ((original, True), (original.replace("至今", "2024.12"), False),
                               (original.replace("东川大学", "其他大学"), False)):
            decision, = self.verify(self.entity, self.opportunity, [proposal], {profile.document_id: profile},
                                    {profile.document_id: text})
            self.assertEqual(decision.accepted, accepted, decision.reasons)
            if accepted:
                self.assertEqual(decision.claim.validated_anchor, 1)
        (value, quote), = faculty_research_links(original)
        self.assertEqual(faculty_research_link(profile, original, self.entity, self.config,
                         cutoff=self.run.cutoff_date, value=value, quote=quote), "https://team.sample.edu.cn")

    def test_undated_group_profile_uses_verified_faculty_link_to_support_direction(self):
        original = f"{self.identity}\n课题组网站：team.sample.edu.cn\n版权所有:东川大学"
        faculty = self.add_document(text=original, title="林华 · 教师主页", publisher="东川大学",
                                    url=self.doc.url, source_id="S29", publish_date=None,
                                    doc_type=domain.DocType.NEWS, access_level=domain.AccessLevel.ARTICLE_TEXT)
        quote = "研究领域；金属薄膜制备及残余应力表征技术。"
        group = self.add_document(text=quote, title="林华 教授", publisher="team.sample.edu.cn",
                                   url="https://team.sample.edu.cn/people/lin", source_id="S29", publish_date=None,
                                   doc_type=domain.DocType.NEWS, access_level=domain.AccessLevel.ARTICLE_TEXT)
        group = replace(group, fetched_at=None)
        proposal = domain.ClaimProposal("DIR-MENTION", domain.Dimension.DIRECTION, quote, quote, "研究领域",
                                        group.document_id, applicable_unit=self.opportunity.execution_unit)
        documents = {doc.document_id: doc for doc in (faculty, group)}
        without_origin, = self.verify(self.entity, self.opportunity, [proposal], documents,
                                      {group.document_id: quote})
        self.assertIs(without_origin.status, domain.ClaimStatus.GAP)
        with_origin, = self.verify(self.entity, self.opportunity, [proposal], documents,
                                   {group.document_id: quote, faculty.document_id: original})
        self.assertTrue(with_origin.accepted, with_origin.reasons)
        self.assertEqual(with_origin.claim.validated_anchor, 1)
        self.assertIn(f"FACULTY_SITE_ORIGIN:{faculty.document_id}", with_origin.claim.reasons)

    def test_indexed_identity_needs_affiliation_on_the_target_authors_row(self):
        for quote, accepted in (("署名：林华 | 作者单位：东川大学", True),
                                ("署名：林华\n署名：陈山 | 作者单位：东川大学", False),
                                ("署名：林华 | 作者单位：其他大学", False)):
            with self.subTest(quote=quote):
                doc = self.add_document(text=quote, source_id="S04", doc_type=domain.DocType.PAPER,
                                        access_level=domain.AccessLevel.METADATA)
                proposal = domain.ClaimProposal("DIR-IDENTITY", domain.Dimension.DIRECTION,
                                                "书目原件标出的作者与论文单位。", quote, "署名",
                                                doc.document_id, applicable_unit=self.opportunity.execution_unit)
                decision, = self.verify(self.entity, self.opportunity, [proposal], {doc.document_id: doc},
                                        {doc.document_id: quote})
                self.assertEqual(decision.accepted, accepted, decision.reason_code)
                if accepted:
                    self.assertIsNone(decision.claim.validated_anchor)

    def test_historical_official_award_keeps_named_record_without_budget_score(self):
        quote = "国家科研基金获资助名单正式批准，东川大学林华教授的金属薄膜项目成功入选。"
        doc = self.add_document(text=quote, title="获资助项目公告", source_id="S29",
                                url="https://news.sample.edu.cn/funding", publish_date="2017-02-03",
                                doc_type=domain.DocType.NEWS, access_level=domain.AccessLevel.ARTICLE_TEXT)
        proposal = domain.ClaimProposal("PUR-PROJECT-FUND", domain.Dimension.PURCHASING_POWER,
                                        "资料记载林华的金属薄膜项目获科研基金资助。", quote, "正文",
                                        doc.document_id, applicable_unit=self.opportunity.execution_unit)
        accepted, = self.verify(self.entity, self.opportunity, [proposal], {doc.document_id: doc},
                                {doc.document_id: quote})
        self.assertTrue(accepted.accepted, accepted.reasons)
        self.assertIs(accepted.claim.support, domain.Support.BACKGROUND)
        self.assertIsNone(accepted.claim.validated_anchor)
        mismatched = quote.replace("林华", "陈山")
        rejected, = self.verify(self.entity, self.opportunity, [replace(proposal, quote=mismatched)],
                                {doc.document_id: doc}, {doc.document_id: mismatched})
        self.assertFalse(rejected.accepted)

    def test_semantic_review_can_confirm_profile_direction_initially_proposed_as_background(self):
        direction = "我把双相钢在高应变速率下的组织演化作为长期工作的主线。"
        original = f"{self.identity}\n{direction}"
        profile = self.add_document(
            text=original, title="林华", publisher="东川大学",
            url=self.doc.url, source_id="S29", publish_date=None, doc_type=domain.DocType.NEWS,
            access_level=domain.AccessLevel.ARTICLE_TEXT)
        observation = domain.ToolObservation("OBS-topic", self.run.run_id, self.opportunity.opportunity_id,
                                              "T-topic", "read_document", document_ids=(profile.document_id,))
        execution = ExecutionResult(observation, (profile,), {profile.document_id: original})
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "test"))
        self.addCleanup(planner.close)
        checked = []

        def chat(system, user):
            payload = json.loads(user)
            if "candidates" in payload:
                candidate, = payload["candidates"]
                checked.append(candidate["judgment_definition"])
                self.assertEqual(candidate["support"], "background")
                return {"reviews": [{"candidate_id": candidate["candidate_id"], "verdict": "supported"}]}
            return {"claims": [{"judgment_key": "DIR-MENTION", "document_id": profile.document_id,
                                 "fact": "林华长期研究双相钢的组织演化。", "quote": direction,
                                 "support": "background"}]}

        planner._chat = chat
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object(), planner=planner)
        decisions, = runner._claims_for_executions(self.run, self.opportunity, self.entity, [execution],
                                                   now=profile.fetched_at)
        decision, = decisions
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.claim.validated_anchor, 1)
        self.assertEqual(len(checked), 1)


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
