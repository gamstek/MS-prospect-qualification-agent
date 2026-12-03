from mca_harness import domain
from tests.test_acceptance import AcceptanceBase


class AcademicPaperAutomationScopeTests(AcceptanceBase):
    def _verify_paper(self, quote, *, author_quote="", doc_access=domain.AccessLevel.FULL_TEXT,
                 subject_unit="清华大学", integration=False, support=domain.Support.SUPPORT):
        entity, opportunity = self.add_entity(name="魏飞", unit="清华大学")
        opportunity.usage_department = subject_unit
        text = f"{author_quote}\n{quote}" if author_quote else quote
        document = self.add_document(text=text, title="材料研究和测量方法", source_id="S03",
                                     access_level=doc_access, doc_type=domain.DocType.PAPER)
        claim = domain.ClaimProposal(
            judgment_key="INT-PARTIAL" if integration else "AUT-MENTION",
            dimension=domain.Dimension.INTEGRATION if integration else domain.Dimension.AUTOMATION,
            fact="文中描述了材料实验相关系统。", quote=quote, locator="正文",
            document_id=document.document_id, applicable_unit="清华大学", support=support,
            additional_citations=(domain.CitationExcerpt(author_quote, "署名行"),) if author_quote else (),
        )
        return self.verify(entity, opportunity, [claim], {document.document_id: document},
                           {document.document_id: text})[0]

    def test_coauthored_abstract_method_does_not_score_automation(self):
        quote = ("Given researcher-defined tasks, the system selects analysis paths from image features "
                 "without expert labels, while testing and inheriting code updates under fixed budgets.")
        options = {"author_quote": "署名：Fei Wei | 作者单位：Ordos Laboratory、Tsinghua University",
                   "doc_access": domain.AccessLevel.ABSTRACT}
        self.assertIs(self._verify_paper(quote, **options).status, domain.ClaimStatus.GAP)
        background = self._verify_paper(quote, support=domain.Support.BACKGROUND, **options)
        self.assertTrue(background.accepted)
        self.assertIsNone(background.claim.validated_anchor)

    def test_other_teams_applied_equipment_and_plans_do_not_establish_own_usage(self):
        foreign = "北京大学测试中心实际使用自动配样系统制备样品。"
        planned = "魏飞课题组计划使用自动配样系统制备样品。"
        self.assertIs(self._verify_paper(foreign, author_quote="作者单位：魏飞，清华大学").status,
                      domain.ClaimStatus.GAP)
        self.assertIs(self._verify_paper(planned).status, domain.ClaimStatus.GAP)
        self.assertIs(self._verify_paper(foreign, integration=True).status, domain.ClaimStatus.GAP)

    def test_explicit_same_team_or_platform_operation_can_still_count(self):
        ours = "魏飞课题组在反应工程实验室实际使用自动配样系统制备样品。"
        self.assertEqual(self._verify_paper(ours).claim.validated_anchor, 1)
        same_platform = "清华大学材料自动化实验室已接入样品追踪系统记录制样流程。"
        outcome = self._verify_paper(same_platform, subject_unit="清华大学材料自动化实验室", integration=True)
        self.assertTrue(outcome.accepted, outcome.reasons)
