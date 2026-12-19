from dataclasses import replace

from mca_harness import domain
from mca_harness.evidence.issuer_facts import (
    is_site_automation_trial_fact,
    site_automation_trial_fact,
)
from tests.test_acceptance import AcceptanceBase


class SiteAutomationTrialTests(AcceptanceBase):
    def setUp(self):
        super().setUp()
        self.entity, self.opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name="示例有色材料股份有限公司",
            unit="材料检验车间", opp_type="site_research")
        s36 = self.config.sources["S36"]
        patched_s36 = replace(s36, supports={
            **s36.supports,
            "companies": [{
                "name": "示例有色材料股份有限公司",
                "search_url": "https://www.example-materials.cn/info/search",
                "article_path": "/info/[0-9]+",
            }],
        })
        patched_policy = replace(
            self.config.policy,
            raw={
                **self.config.policy.raw,
                "allowed_domains": [*self.config.policy.raw.get("allowed_domains", []), "example-materials.cn"],
                "first_party_publishers": [*self.config.policy.raw.get("first_party_publishers", []), "example-materials.cn"],
            },
        )
        self.config = replace(
            self.config,
            policy=patched_policy,
            sources={**self.config.sources, "S36": patched_s36},
            thresholds=replace(self.config.thresholds, raw={
                **self.config.thresholds.raw,
                "qualification": {**self.config.thresholds.raw["qualification"], "bounded_partial_evidence": True},
            }),
        )
        self.bound = "在材料检验车间部署《智能样品分拣自动化系统》，完成联调。"
        self.observed = "试运行期间，该系统累计处理35批样品，完成了作业记录。"
        self.text = f"{self.bound}\n{self.observed}"
        self.doc = self.add_document(text=self.text, title="材料检验车间项目报道",
                                     url="https://www.example-materials.cn/info/9750", source_id="S36",
                                     doc_type=domain.DocType.NEWS, access_level=domain.AccessLevel.ARTICLE_TEXT)

    def test_first_party_site_trial_is_a_two_point_fact(self):
        proposal = site_automation_trial_fact(self.doc, self.text, self.entity, self.opportunity, self.config)
        self.assertIsNotNone(proposal)
        self.assertEqual((proposal.judgment_key, proposal.proposed_anchor), ("AUT-PARTIAL", 2))
        self.assertEqual([part.quote for part in proposal.citations], [self.bound, self.observed])

        def matches(candidate):
            return is_site_automation_trial_fact(candidate, self.doc, self.text, self.entity,
                                                 self.opportunity, self.config)

        self.assertTrue(matches(proposal))
        self.assertFalse(matches(replace(proposal, fact="该系统正式投入运行，持续在用。")))
        self.assertFalse(matches(replace(proposal, judgment_key="AUT-IN-USE")))
        accepted, = self.verify(self.entity, self.opportunity, [proposal],
                                {self.doc.document_id: self.doc}, {self.doc.document_id: self.text})
        self.assertTrue(accepted.accepted, accepted)
        self.assertEqual(accepted.claim.validated_anchor, 2)

    def test_scope_and_stage_remain_explicit(self):
        for text in (
            self.bound,
            self.bound + "\n验收结果为合格。",
            self.bound + "\n试运行期间，该系统计划处理35批样品。",
            self.bound + "\n试运行期间，《智能样品分拣自动化系统》预计累计处理35批样品。",
            self.bound.replace("完成联调", "拟于近期完成联调") + "\n" + self.observed,
            self.bound.replace("材料检验车间", "另一车间") + "\n" + self.observed,
            self.bound + "\n另一个车间的新系统于近日发布。" + self.observed,
            self.bound + "\n试运行期间，另一套分装系统累计处理35批样品。",
            self.bound + "\n该系统主要用于自动分装样品，现阶段只有验收。\n" + self.observed,
        ):
            with self.subTest(text=text):
                self.assertIsNone(site_automation_trial_fact(self.doc, text, self.entity, self.opportunity, self.config))
        for document in (
            replace(self.doc, url="https://example.org/info/9750"),
            replace(self.doc, url="https://www.example-materials.cn/job/9750"),
            replace(self.doc, publish_date=None),
            replace(self.doc, access_level=domain.AccessLevel.INDEX),
        ):
            self.assertIsNone(site_automation_trial_fact(document, self.text, self.entity, self.opportunity, self.config))
        parent = replace(self.opportunity, opportunity_type="research_task")
        self.assertIsNone(site_automation_trial_fact(self.doc, self.text, self.entity, parent, self.config))
