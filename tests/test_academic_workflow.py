from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from mca_harness import app
from mca_harness.academic_papers import COOPERATIVE_PAPER_TASK_REASON
from mca_harness.decision import scoring, tiers
from mca_harness.domain import AccessLevel, ClaimStatus, Support, Tier, Track, WindowStatus
from mca_harness.evidence.gap import build_gaps
from mca_harness.reporting.workbook import _rows_tiered
from mca_harness.store import open_store
from tests.test_scoring import CFG, make_claim, make_doc, make_entity, make_opp


class AcademicWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.entity = make_entity(track=Track.ACADEMIC, canonical_name="示例研究员", primary_unit="示例课题组")
        self.opp = make_opp(track=Track.ACADEMIC, execution_unit=self.entity.primary_unit,
                            window_status=WindowStatus.IN_RESEARCH)
        self.documents = {"D-1": make_doc()}
        self.task = self.claim("C-TASK", "DIR-MATERIAL-TASK", "实际以 XRD 测量本组制备的独立材料样品")
        self.intent = self.claim("C-INTENT", "WIL-TASK", "示例研究员课题组计划改造 XRD 自动进样系统")
        self.need = [
            self.claim("C-PAIN", "PAIN-BOTTLENECK", "仪器排队造成样品持续积压并延误测量"),
            self.claim("C-INTEGRATION", "INT-CUSTOMER-EVIDENCE", "原件记载样品载具、流程及导出接口"),
            self.claim("C-COMPLIANCE", "COM-CONTROLS", "原件记载数据权限、留存、审计和部署责任"),
        ]

    def claim(self, claim_id: str, key: str, quote: str, **overrides):
        spec = CFG.rubric.judgment_keys[key]
        return make_claim(claim_id, spec.fact_class, spec.base_anchor, judgment_key=key,
                          fact=quote, quote=quote, applicable_unit=self.opp.execution_unit, **overrides)

    def score(self, claims, *, config=CFG):
        return scoring.evaluate_opportunity(self.opp, claims, self.documents, config,
                                            entity=self.entity, cutoff="2026-11-30")

    def test_intent_advances_without_material_task_before_formal_need(self) -> None:
        score = self.score([self.intent, *self.need])
        self.assertEqual(score.academic_workflow.association.status, "pending")
        self.assertTrue(score.academic_workflow.scope_bound)
        self.assertEqual(score.academic_workflow.intent.status, "passed")
        self.assertEqual(score.academic_workflow.need.status, "pending")
        self.assertIsNone(score.academic_workflow.pilot)

        score = self.score([self.task, *self.need])
        self.assertEqual(score.academic_workflow.association.status, "passed")
        self.assertEqual(score.academic_workflow.intent.status, "pending")
        self.assertEqual(score.academic_workflow.need.status, "waiting")
        self.assertIsNone(score.academic_workflow.pilot)
        score = replace(score, s=90.0, complete=True)
        self.assertEqual(tiers.tier_for(score, self.opp, [self.task], CFG), Tier.VERIFY)
        self.assertEqual(build_gaps(self.opp, score, [self.task], CFG, run_id=self.opp.run_id)[0].reason_code,
                         "G_ACADEMIC_INTENT")

        workflow = self.score([self.task, self.intent]).academic_workflow
        self.assertEqual(workflow.intent.claim_ids, (self.intent.claim_id,))
        self.assertEqual(workflow.need.status, "pending")
        self.assertIsNone(workflow.pilot)

        score = self.score([*self.need, self.intent, self.task])
        workflow = score.academic_workflow
        self.assertEqual(workflow.need.status, "passed")
        self.assertEqual(workflow.intent_scope, "单机或单环节")
        self.assertEqual(workflow.pilot.stage, "单机")
        self.assertEqual(type(score).from_dict(score.to_dict()).academic_workflow, workflow)
        self.assertEqual(workflow, self.score([self.task, self.intent, *self.need]).academic_workflow)

    def test_cooperative_paper_scores_direction_without_binding_lab_execution(self) -> None:
        paper_task = replace(self.task, reasons=(COOPERATIVE_PAPER_TASK_REASON,))
        claims = [paper_task, self.intent, *self.need]
        score = self.score(claims)
        self.assertEqual(score.dimensions["direction"].anchor, 3)
        self.assertEqual(score.academic_workflow.association.status, "pending")
        self.assertIsNone(score.academic_workflow.pilot)
        self.assertIn("Q03", next(gap.suggested_cards for gap in
            build_gaps(self.opp, score, claims, CFG, run_id=self.opp.run_id)
            if gap.reason_code == "G_ACADEMIC_ASSOCIATION"))
        self.assertFalse(tiers._hard_gate_evidence(self.opp, claims, CFG))
        self.assertTrue(tiers._hard_gate_evidence(self.opp, [*claims, self.task], CFG))

    def test_unbound_identity_and_institution_only_intent_do_not_promote(self) -> None:
        for claim_scope in ("institution", "unit"):
            institution_intent = replace(self.intent, claim_scope=claim_scope, quote="示例大学计划改造 XRD 自动进样系统")
            workflow = self.score([institution_intent]).academic_workflow
            self.assertTrue(workflow.scope_bound)
            self.assertEqual(workflow.intent.status, "pending")
            self.assertEqual(workflow.need.status, "waiting")
        self.entity.identity_status = "ambiguous"
        workflow = self.score([self.intent]).academic_workflow
        self.assertFalse(workflow.scope_bound)
        self.assertEqual(workflow.intent.status, "waiting")
        self.assertIsNone(workflow.pilot)

    def test_frozen_legacy_configuration_keeps_sequential_outcome(self) -> None:
        qualification = dict(CFG.thresholds.raw["qualification"])
        qualification.pop("parallel_evidence_workflow", None)
        thresholds = replace(CFG.thresholds, raw={**CFG.thresholds.raw, "qualification": qualification})
        workflow = self.score([self.intent], config=replace(CFG, thresholds=thresholds)).academic_workflow
        self.assertEqual(workflow.intent.status, "waiting")
        self.assertNotIn("scope_bound", workflow.to_dict())

    def test_intent_requires_current_scope_on_the_same_opportunity(self) -> None:
        attempts = [
            replace(self.intent, status=ClaimStatus.GAP),
            replace(self.intent, support=Support.BACKGROUND),
            replace(self.intent, opportunity_id="O-OTHER"),
            replace(self.intent, applicable_unit="相邻但不同的课题组"),
            replace(self.intent, quote="该课题组已建成 XRD 自动进样系统并投入使用"),
            replace(self.intent, quote="该课题组计划建设自主实验室，具体标的后续确定"),
            replace(self.intent, quote="该课题组承担电池材料研发及常规测量任务"),
        ]
        for intent in attempts:
            with self.subTest(intent=intent):
                workflow = self.score([self.task, intent, *self.need]).academic_workflow
                self.assertEqual(workflow.intent.status, "pending")
                self.assertEqual(workflow.need.status, "waiting")
        self.documents["D-1"].access_level = AccessLevel.ABSTRACT
        self.assertEqual(self.score([self.task, self.intent]).academic_workflow.intent.status, "pending")

    def test_unknown_or_closed_window_and_conflict_block_need(self) -> None:
        self.opp.window_status = WindowStatus.UNKNOWN
        self.assertEqual(self.score([self.task, self.intent]).academic_workflow.intent.status, "pending")
        self.opp.window_status = WindowStatus.AWARDED
        self.assertEqual(self.score([self.task, self.intent]).academic_workflow.need.status, "stopped")
        self.opp.window_status = WindowStatus.IN_RESEARCH
        conflict = replace(self.intent, claim_id="C-CONFLICT", status=ClaimStatus.CONFLICT)
        workflow = self.score([self.task, self.intent, conflict]).academic_workflow
        self.assertEqual(workflow.intent.claim_ids, (conflict.claim_id,))
        self.assertEqual(workflow.need.status, "waiting")

    def test_open_notice_must_bind_the_exact_procurement_reference(self) -> None:
        self.opp.window_status = WindowStatus.OPEN_SOLICITATION
        self.opp.project_ref = "LAB-2026-07"
        self.opp.window_deadline = "2026-12-12"
        notice = self.claim("C-NOTICE", "WIL-PROC-OPEN", "LAB-2026-07 XRD 自动进样系统招标公告")
        self.assertEqual(self.score([self.task, notice]).academic_workflow.intent.status, "passed")
        notice.quote = "LAB-2026-070 XRD 自动进样系统招标公告"
        self.assertEqual(self.score([self.task, notice]).academic_workflow.intent.status, "pending")

    def test_single_instrument_intent_does_not_release_an_unrelated_process(self) -> None:
        other_pain = replace(self.need[0], quote="报告签核积压多日并影响交付")
        workflow = self.score([self.task, self.intent, other_pain, *self.need[1:]]).academic_workflow
        self.assertEqual(workflow.intent.status, "passed")
        self.assertEqual(workflow.need.status, "pending")
        self.assertEqual(workflow.need.reason, "已核瓶颈与建设标的的对应关系待核")

    def test_workbook_uses_the_frozen_gate(self) -> None:
        columns = next(sheet["columns"] for sheet in CFG.report_map["workbook"]["sheets"] if sheet["source"] == "tiered")
        pilot_column = columns.index("试点配置")
        claims = [self.task, *self.need]
        score = self.score(claims)
        row = _rows_tiered([score], [self.entity], [self.opp], CFG, claims)[0]
        self.assertTrue(row[pilot_column].startswith("需求方案待放行"))
        claims.append(self.intent)
        score = self.score(claims)
        row = _rows_tiered([score], [self.entity], [self.opp], CFG, claims)[0]
        self.assertTrue(row[pilot_column].startswith("单机｜"))

    def test_normal_batch_persists_decisions_and_explains_the_block_in_reports(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            info = app.create_run(text="示例研究员 | 示例课题组", track="academic",
                                  cutoff="2026-11-30", out_dir=temp)
            run_dir = Path(info["run_dir"])
            run_id = info["run_id"]
            result = app.run_batch(run_dir, offline=True, use_react=False)
            row = result["opportunities"][0]["score"]["academic_workflow"]
            self.assertEqual(row["association"]["status"], "pending")
            self.assertTrue(row["scope_bound"])
            self.assertEqual(row["intent"]["status"], "pending")
            self.assertEqual(row["need"]["status"], "waiting")
            with open_store(run_dir / "ledger.sqlite") as store:
                snapshot = store.latest_snapshot(run_id)
                self.assertEqual(snapshot.payload["scores"][0]["academic_workflow"], row)
            from tests.report_stub import offline_report_writer
            with offline_report_writer():
                report = app.generate_reports(run_dir)
            self.assertTrue(report["manifest"]["validation"]["ok"])
            academic = (run_dir / "reports" / "report.md").read_text(encoding="utf-8")
            self.assertIn("## 学者、团队与实验归属", academic)
            self.assertIn("确认样品由谁制备、在哪个实验室测量", academic)
            self.assertIn("应取得明确对应课题组的立项、改造或采购文件", academic)
            self.assertNotIn("**试点范围**", academic)

    def test_verified_evidence_releases_the_plan_in_a_normal_batch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            info = app.create_run(text="示例研究员 | 示例课题组", track="academic",
                                  cutoff="2026-11-30", out_dir=temp)
            run_dir = Path(info["run_dir"])
            run_id = info["run_id"]
            with open_store(run_dir / "ledger.sqlite") as store:
                opportunity = store.list_opportunities(run_id)[0]
                accepted = [replace(claim, run_id=run_id, opportunity_id=opportunity.opportunity_id,
                                    entity_id=opportunity.entity_id, applicable_unit=opportunity.execution_unit)
                            for claim in (self.task, self.intent, *self.need)]
                store.upsert_document(make_doc(run_id=run_id), "\n".join(claim.quote for claim in accepted))
                store.add_claims(accepted)
            result = app.run_batch(run_dir, offline=True, use_react=False)
            workflow = result["opportunities"][0]["score"]["academic_workflow"]
            self.assertEqual([workflow[step]["status"] for step in ("association", "intent", "need")], ["passed"] * 3)
            self.assertEqual(workflow["pilot"]["stage"], "单机")
            from tests.report_stub import offline_report_writer
            with offline_report_writer():
                report = app.generate_reports(run_dir)
            self.assertTrue(report["manifest"]["validation"]["ok"])
            academic = (run_dir / "reports" / "report.md").read_text(encoding="utf-8")
            self.assertIn("**试点范围** 建议首期按单机开展，验证对象为候机与测量", academic)
            overview = academic.split("## 评估范围与依据")[0]
            self.assertIn("计划改造 XRD 自动进样系统", overview)
            self.assertIn("测量本组制备的独立材料样品", overview)
            self.assertIn("https://example.org/", academic)
            self.assertNotIn(self.intent.claim_id, academic)
