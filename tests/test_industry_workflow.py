from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path

from mca_harness import app
from mca_harness.decision import scoring, tiers
from mca_harness.domain import (
    AccessLevel, ClaimProposal, Dimension, DocType, Support, Tier, WindowStatus,
)
from mca_harness.evidence.gap import build_gaps
from mca_harness.evidence.issuer_facts import issuer_automation_mention_proposal
from mca_harness.evidence.procurement import official_lot_event
from mca_harness.evidence.verifier import VerifyContext, verify_claim
from mca_harness.reporting.workbook import _rows_tiered
from mca_harness.store import open_store
from tests.test_scoring import CFG, make_claim, make_doc, make_entity, make_opp


CUTOFF = "2026-11-30"


class IndustryWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.entity = make_entity(canonical_name="示例材料科技有限公司")
        self.opp = make_opp(opportunity_type="site_research", execution_unit="示例基地质控实验室",
                            unit_aliases=("示例基地分析测试中心",), window_status=WindowStatus.IN_RESEARCH)
        self.documents = {"D-1": make_doc(publisher=self.entity.canonical_name, doc_type=DocType.OTHER)}
        self.task = self.claim("C-TASK", "DIR-MATERIAL-TASK", "示例基地质控实验室负责电池材料配方研发与批次检测")
        self.intent = self.claim("C-INTENT", "WIL-TASK", "示例基地质控实验室计划改造电池材料批次放行与电子签核流程")
        self.need = [
            self.claim("C-PAIN", "PAIN-BOTTLENECK", "近三个月批次放行积压，导致质检报告延迟交付"),
            self.claim("C-INT", "INT-CUSTOMER-EVIDENCE", "客户侧原件记录样品载具、流程和许可的结果导出接口"),
            self.claim("C-COM", "COM-CONTROLS", "客户侧原件记录数据权限、留存、审计和审批责任"),
        ]

    def claim(self, claim_id, key, quote, **kwargs):
        spec = CFG.rubric.judgment_keys[key]
        kwargs.setdefault("applicable_unit", self.opp.execution_unit)
        return make_claim(claim_id, spec.fact_class, spec.base_anchor, judgment_key=key,
                          fact=quote, quote=quote, **kwargs)

    def score(self, claims, *, config=CFG):
        return scoring.evaluate_opportunity(self.opp, claims, self.documents, config,
                                            entity=self.entity, cutoff=CUTOFF)

    def assert_steps(self, score, *statuses):
        workflow = score.industry_workflow
        self.assertEqual((workflow.association.status, workflow.intent.status, workflow.need.status), statuses)
        return workflow

    def test_issuer_report_proposes_completed_lab_platform_as_weak_evidence(self) -> None:
        issuer = self.entity.canonical_name
        opportunity = replace(self.opp, opportunity_type="research_task", execution_unit=issuer)
        report = make_doc(source_id="S11", doc_type=DocType.ANNUAL_REPORT, publisher=issuer,
                          url="https://static.cninfo.com.cn/finalpage/2026-04-21/fixture.pdf")
        cover = f"{issuer} 2025年年度报告\n"
        completed = (
            "公司聚焦实验室自动化及数据集构建，实现两套高通量自动化平台上线。",
            f"报告期内持续推进实验数据治理。{issuer}已启用实验室自动化管理系统。",
        )
        for sentence in completed:
            with self.subTest(sentence=sentence):
                original = cover + sentence
                proposal = issuer_automation_mention_proposal(
                    report, original, self.entity, opportunity
                )
                self.assertIsNotNone(proposal)
                self.assertIn(proposal.quote, original)
                verdict = verify_claim(proposal, VerifyContext(
                    run_id=opportunity.run_id, cutoff=date.fromisoformat(CUTOFF), config=CFG,
                    store=None, entity=self.entity, opportunity=opportunity,
                    documents={report.document_id: report},
                    texts={report.document_id: original},
                ))
                self.assertTrue(verdict.accepted, verdict.reason_code)
                self.assertEqual((verdict.claim.judgment_key, verdict.claim.validated_anchor),
                                 ("AUT-MENTION", 1))
        for sentence in (
            "公司拟实现高通量自动化平台上线。",
            "公司实现高通量自动化平台上线准备工作。",
            "公司为客户上线了实验室自动化平台。",
            "供应商已启用实验室自动化管理系统。",
        ):
            with self.subTest(sentence=sentence):
                self.assertIsNone(issuer_automation_mention_proposal(
                    report, cover + sentence, self.entity, opportunity,
                ))
        for document, target in (
            (report, self.opp),
            (replace(report, url="https://example.org/reprint"), opportunity),
            (replace(report, access_level=AccessLevel.ABSTRACT), opportunity),
        ):
            self.assertIsNone(issuer_automation_mention_proposal(
                document, cover + completed[0], self.entity, target,
            ))
        another = f"另一公司 2025年年度报告\n关联方为{issuer}。\n{completed[0]}"
        self.assertIsNone(issuer_automation_mention_proposal(
            report, another, self.entity, opportunity,
        ))

    def test_ordinary_production_process_cannot_support_weak_automation(self) -> None:
        issuer = self.entity.canonical_name
        opportunity = replace(self.opp, opportunity_type="research_task", execution_unit=issuer)
        report = make_doc(source_id="S11", doc_type=DocType.ANNUAL_REPORT, publisher=issuer,
                          url="https://static.cninfo.com.cn/finalpage/2026-04-21/fixture.pdf")
        sentence = f"{issuer}的连续制备工艺流程较短，已实现大批量生产。"
        proposal = ClaimProposal(
            judgment_key="AUT-MENTION", dimension=Dimension.AUTOMATION, fact=sentence,
            quote=sentence, locator="主要产品技术", document_id=report.document_id,
            source_id=report.source_id, applicable_unit=issuer, fact_class="automation.mention",
        )
        verdict = verify_claim(proposal, VerifyContext(
            run_id=opportunity.run_id, cutoff=date.fromisoformat(CUTOFF), config=CFG,
            store=None, entity=self.entity, opportunity=opportunity,
            documents={report.document_id: report},
            texts={report.document_id: f"{issuer} 2025年年度报告\n{sentence}"},
        ))
        self.assertFalse(verdict.accepted)
        self.assertIsNone(verdict.claim.validated_anchor)
        self.assertIn("工艺和产能描述", " ".join(verdict.claim.reasons))

        with_system = f"{issuer}已用MES系统归档生产记录。"
        valid = replace(proposal, fact=with_system, quote=with_system)
        verdict = verify_claim(valid, VerifyContext(
            run_id=opportunity.run_id, cutoff=date.fromisoformat(CUTOFF), config=CFG,
            store=None, entity=self.entity, opportunity=opportunity,
            documents={report.document_id: report},
            texts={report.document_id: f"{issuer} 2025年年度报告\n{with_system}"},
        ))
        self.assertTrue(verdict.needs_review)
        self.assertIsNone(verdict.claim.validated_anchor)

    def test_intent_advances_without_material_task_before_formal_need(self) -> None:
        for claims, statuses, gap_code in (
            ([self.intent, *self.need], ("pending", "passed", "pending"), "G_INDUSTRY_ASSOCIATION"),
            ([self.task, *self.need], ("passed", "pending", "waiting"), "G_INDUSTRY_INTENT"),
            ([self.task, self.intent], ("passed", "passed", "pending"), "G_INDUSTRY_NEED"),
        ):
            with self.subTest(statuses=statuses):
                score = self.score(claims)
                self.assertIsNone(self.assert_steps(score, *statuses).pilot)
                self.assertEqual(build_gaps(self.opp, score, claims, CFG, run_id=self.opp.run_id)[0].reason_code, gap_code)
                score = replace(score, s=95, complete=True)
                self.assertEqual(tiers.tier_for(score, self.opp, claims, CFG, cutoff=CUTOFF), Tier.VERIFY)

        self.entity.attrs = {}
        claims = [*self.need, self.intent, self.task]
        score = self.score(claims)
        workflow = self.assert_steps(score, "passed", "passed", "passed")
        self.assertEqual(workflow.pilot.process, "报告解析与签核")
        self.assertEqual(workflow.pilot.stage, "单环节")
        self.assertEqual(score.qualification["status"], "pending")
        self.assertEqual(type(score).from_dict(score.to_dict()).industry_workflow, workflow)
        columns = next(sheet["columns"] for sheet in CFG.report_map["workbook"]["sheets"] if sheet["source"] == "tiered")
        row = _rows_tiered([score], [self.entity], [self.opp], CFG, claims)[0]
        self.assertTrue(row[columns.index("试点配置")].startswith("单环节｜"))

    def test_information_needs_attributable_originals_and_not_consolidated_revenue(self) -> None:
        revenue = self.claim("C-REV", "PUR-GROUP-REVENUE", "集团合并财务报表营业收入为12.5亿元人民币",
                             applicable_unit=self.entity.canonical_name, claim_scope="group")
        for fake_task in (
            replace(self.task, applicable_unit="另一基地质控室"),
            replace(self.task, claim_scope="group"),
            replace(self.task, entity_id="E-OTHER"),
            replace(self.task, run_id="R-OTHER"),
        ):
            with self.subTest(task=fake_task):
                workflow = self.assert_steps(self.score([revenue, fake_task, self.intent]), "pending", "passed", "pending")
                self.assertTrue(workflow.scope_bound)
                self.assertIsNone(workflow.pilot)
        self.documents["D-1"].access_level = AccessLevel.ABSTRACT
        self.assert_steps(self.score([self.task, self.intent]), "pending", "waiting", "waiting")

    def test_issuer_and_unit_must_be_attributable_before_intent_passes(self) -> None:
        self.documents["D-1"].publisher = "另一家公司"
        workflow = self.assert_steps(self.score([self.intent]), "pending", "waiting", "waiting")
        self.assertFalse(workflow.scope_bound)

    def test_frozen_legacy_configuration_keeps_sequential_outcome(self) -> None:
        qualification = dict(CFG.thresholds.raw["qualification"])
        qualification.pop("parallel_evidence_workflow", None)
        thresholds = replace(CFG.thresholds, raw={**CFG.thresholds.raw, "qualification": qualification})
        workflow = self.assert_steps(self.score([self.intent], config=replace(CFG, thresholds=thresholds)),
                                     "pending", "waiting", "waiting")
        self.assertNotIn("scope_bound", workflow.to_dict())

    def test_intent_and_need_cannot_borrow_scope_from_another_site_or_project(self) -> None:
        for attempt in (
            replace(self.intent, quote="集团计划新建生产线提升单位产量"),
            replace(self.intent, quote="基地不计划改造材料实验室的批次放行流程"),
            replace(self.intent, quote="基地已建成电池材料 XRD 自动进样实验室并投入运行"),
            replace(self.intent, quote="基地计划建设自主实验室，设备范围和工序待明确"),
            replace(self.intent, opportunity_id="O-NEXT-PROJECT"),
            replace(self.intent, applicable_unit="另一基地质控室"),
            replace(self.intent, support=Support.BACKGROUND),
        ):
            with self.subTest(intent=attempt):
                self.assert_steps(self.score([self.task, attempt, *self.need]), "passed", "pending", "waiting")

        alias = self.opp.unit_aliases[0]
        same_site_need = [replace(claim, applicable_unit=alias) for claim in self.need]
        self.assert_steps(self.score([self.task, self.intent, *same_site_need]), "passed", "passed", "passed")
        other_pain = replace(self.need[0], quote="XRD 仪器排队延误实际检测并造成样品积压")
        workflow = self.assert_steps(self.score([self.task, self.intent, other_pain, *self.need[1:]]),
                                     "passed", "passed", "pending")
        self.assertIn("对应关系待核", workflow.need.reason)

        self.opp = replace(self.opp, opportunity_type="project_research", title="质控实验室数字化改造工程")
        self.assert_steps(self.score([self.task, self.intent, *self.need]), "passed", "pending", "waiting")
        project_intent = self.claim("C-PROJECT", "WIL-TIMELINE", f"{self.opp.title}于年内启动，"
                                    "质控实验室计划实施批次放行与电子签核流程改造")
        self.assert_steps(self.score([self.task, project_intent, *self.need]), "passed", "passed", "passed")
        next_phase = replace(project_intent, quote=project_intent.quote.replace(self.opp.title, f"{self.opp.title}二期"))
        self.assert_steps(self.score([self.task, next_phase, *self.need]), "passed", "pending", "waiting")

    def test_bound_notice_uses_original_scope_buyer_and_open_deadline(self) -> None:
        buyer = self.entity.canonical_name
        self.opp = replace(self.opp, opportunity_type="procurement_lot", buyer=buyer, project_ref="LAB-2026-014",
                           execution_unit=buyer, window_status=WindowStatus.OPEN_SOLICITATION, window_deadline="2026-12-18")
        title = "实验室仪器采购公告"
        text = (f"{title}\n采购人：{buyer}\n标段编号：LAB-2026-014\n"
                "标的名称：电池材料批次检测实验室 XRD 自动进样系统\n投标截止时间：2026年12月18日")
        doc = make_doc("D-2", source_id="S34", url="https://gdzbcg.com.cn/display.php?id=8100",
                       title=title, publish_date="2026-11-20")
        self.documents[doc.document_id] = doc
        _, proposal = official_lot_event(doc, text, self.entity, self.opp, cutoff=CUTOFF, include_scope=True)
        result = verify_claim(proposal, VerifyContext(run_id=self.opp.run_id, cutoff=CUTOFF, config=CFG, store=None,
                              opportunity=self.opp, entity=self.entity, documents=self.documents,
                              texts={doc.document_id: text}))
        self.assertTrue(result.accepted, result)
        notice = result.claim
        self.assert_steps(self.score([notice]), "passed", "passed", "pending")

        for bad_notice in (
            replace(notice, quote="标段编号：LAB-2026-0142"),
            replace(notice, additional_citations=tuple(part for part in notice.additional_citations
                    if buyer not in part.quote)),
            replace(notice, additional_citations=tuple(part for part in notice.additional_citations
                    if "电池材料" not in part.quote)),
        ):
            workflow = self.score([bad_notice]).industry_workflow
            self.assertEqual(workflow.association.status, "pending")
            self.assertIn(workflow.intent.status, {"pending", "waiting"})
            self.assertIsNone(workflow.pilot)
        for deadline in (None, "2026-11-30", "2026-11-29"):
            self.opp.window_deadline = deadline
            self.assert_steps(self.score([notice]), "passed", "pending", "waiting")
        self.opp.window_status = WindowStatus.AWARDED
        score = self.score([notice])
        self.assert_steps(score, "passed", "stopped", "stopped")
        self.assertEqual(tiers.tier_for(score, self.opp, [notice], CFG), Tier.EXCLUDED)

    def test_explicit_scope_exclusion_and_historical_rules(self) -> None:
        excluded = self.claim("C-EX", "DIR-EXCLUDED", "该基地仅承担产品分销，未设材料研发、中试或质量检验任务",
                              support=Support.REBUTTAL)
        score = self.score([self.intent, excluded])
        self.assert_steps(score, "stopped", "stopped", "stopped")
        self.assertEqual(tiers.tier_for(score, self.opp, [excluded], CFG), Tier.EXCLUDED)
        self.assertEqual(build_gaps(self.opp, score, [excluded], CFG, run_id=self.opp.run_id), [])

        qualification = dict(CFG.thresholds.raw["qualification"])
        qualification.pop("industry_evidence_workflow")
        thresholds = replace(CFG.thresholds, raw={**CFG.thresholds.raw, "qualification": qualification})
        older = self.score([self.task, self.intent], config=replace(CFG, thresholds=thresholds))
        self.assertNotIn("industry_workflow", older.to_dict())

    def test_normal_batch_persists_and_reports_pending_or_passed_stages(self) -> None:
        for verified in (False, True):
            with self.subTest(verified=verified), tempfile.TemporaryDirectory() as temp:
                info = app.create_run(text=self.entity.canonical_name, track="industry", cutoff=CUTOFF, out_dir=temp)
                run_dir = Path(info["run_dir"])
                run_id = info["run_id"]
                if verified:
                    with open_store(run_dir / "ledger.sqlite") as store:
                        opp = store.list_opportunities(run_id)[0]
                        accepted = [replace(claim, run_id=run_id, opportunity_id=opp.opportunity_id,
                                            entity_id=opp.entity_id, applicable_unit=opp.execution_unit)
                                    for claim in [self.task, self.intent, *self.need]]
                        document = replace(self.documents["D-1"], run_id=run_id)
                        store.upsert_document(document, "\n".join(claim.quote for claim in accepted))
                        store.add_claims(accepted)
                result = app.run_batch(run_dir, offline=True, use_react=False)
                workflow = result["opportunities"][0]["score"]["industry_workflow"]
                expected = ["passed"] * 3 if verified else ["pending", "waiting", "waiting"]
                self.assertEqual([workflow[step]["status"] for step in ("association", "intent", "need")], expected)
                with open_store(run_dir / "ledger.sqlite") as store:
                    snapshot = store.latest_snapshot(run_id)
                    self.assertEqual(snapshot.payload["scores"][0]["industry_workflow"], workflow)
                from tests.report_stub import offline_report_writer
                with offline_report_writer():
                    report = app.generate_reports(run_dir)
                self.assertTrue(report["manifest"]["validation"]["ok"])
                industry = (run_dir / "reports" / "report.md").read_text(encoding="utf-8")
                self.assertIn("企业业务与执行基地", industry)
                self.assertIn("后续核实与推进条件", industry)
                if verified:
                    self.assertIn("**试点范围** 建议首期按单环节开展，验证对象为报告解析与签核", industry)
                    self.assertIn("负责电池材料配方研发与批次检测", industry.split("## 评估范围与依据")[0])
                else:
                    self.assertNotIn("**试点范围**", industry)
                    self.assertIn("对照取样、送检、检测、复检和放行时间", industry)
