"""Check information coverage against immutable, opportunity-scoped source views."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

from mca_harness import app
from mca_harness.domain import (
    DIMENSIONS,
    RC,
    AccessLevel,
    BusinessWorkflow,
    ClaimStatus,
    Dimension,
    DimensionScore,
    DocType,
    ObservationItem,
    ObsStatus,
    OpportunityScore,
    Run,
    Snapshot,
    Support,
    Tier,
    ToolObservation,
    Track,
    WorkflowStep,
)
from mca_harness.errors import StoreError
from mca_harness.reporting import workbook
from mca_harness.reporting.information import build_information_profiles
from mca_harness.reporting.information_types import InformationProfile
from mca_harness.store import open_store
from mca_harness.tools.academic_funding import index_funding_line, index_funding_records
from tests.report_stub import offline_report_writer
from tests.test_scoring import (
    CFG,
    CUTOFF,
    NOW,
    OPP_ID,
    RUN_ID,
    make_claim,
    make_doc,
    make_entity,
    make_opp,
)


class InformationProfilesTest(TestCase):
    def setUp(self) -> None:
        self.run = Run(RUN_ID, CUTOFF.isoformat())
        self.doc = make_doc()
        self.opp = make_opp()
        self.obs = ToolObservation("O", RUN_ID, OPP_ID, "T", "read_document", document_ids=("D-1",))
        self.text = "测试材料集团研发中心负责薄膜试样制备和电镜表征。"
        self.read = Mock(return_value=self.text)
        rule = CFG.rubric.judgment_keys["DIR-MATERIAL-TASK"]
        self.claim = make_claim(
            "C1",
            rule.fact_class,
            3,
            judgment_key="DIR-MATERIAL-TASK",
            quote=self.text,
            fact=self.text,
        )
        self.views: dict[str, Any] = {
            "entities": [make_entity()],
            "opportunities": [self.opp],
            "documents": {"D-1": self.doc},
            "claims": [self.claim],
            "observations": [self.obs],
            "scores": {},
        }

    def profile(self, *accepted: str) -> InformationProfile:
        before = deepcopy(self.views)
        profiles = build_information_profiles(
            self.run, CFG, self.views, traceable=set(accepted), read_text=self.read
        )
        self.assertEqual(before, self.views)
        return profiles[OPP_ID]

    def test_levels_do_not_create_a_score_and_deduplicate_direct_excerpts(self) -> None:
        self.views["observations"].append(self.obs)
        profile = self.profile("C1")
        self.read.assert_called_once_with("D-1")
        self.assertEqual(list(profile.levels), list(DIMENSIONS))
        self.assertEqual(profile.levels[Dimension.DIRECTION], 3)
        self.assertEqual(profile.levels[Dimension.INTEGRATION], 1)
        self.assertEqual((profile.covered, profile.coverage_percent), (2, 25))
        self.assertEqual(len(profile.leads), 2)
        self.assertEqual(profile.maturity, "未评估")
        self.assertFalse(self.views["scores"])

    def test_only_a_traceable_scoped_original_can_reach_direct_level(self) -> None:
        self.assertEqual(self.profile().levels[Dimension.DIRECTION], 1)
        self.doc.access_level = AccessLevel.ABSTRACT
        self.assertEqual(self.profile("C1").levels[Dimension.DIRECTION], 2)
        self.doc.publish_date = None
        self.assertEqual(self.profile("C1").levels[Dimension.DIRECTION], 1)
        self.doc.publish_date = "2001-01-01"
        self.assertIn("历史资料", self.profile("C1").leads[0].reason)
        self.doc.publish_date = "2099-01-01"
        self.assertFalse(self.profile("C1").leads)
        self.doc.publish_date = None
        self.read.side_effect = StoreError("unavailable")
        self.assertEqual(self.profile("C1").covered, 0)

    def test_conflict_and_rebuttal_are_visible_but_never_endorse_a_sale(self) -> None:
        self.claim.status = ClaimStatus.CONFLICT
        lead = next(l for l in self.profile().leads if l.claim_id)
        self.assertEqual(lead.level, 1)
        self.assertIn("冲突", lead.reason)
        self.claim.status = ClaimStatus.ACCEPTED
        self.claim.support = Support.REBUTTAL
        self.claim.validated_anchor = 0
        lead = next(l for l in self.profile("C1").leads if l.claim_id)
        self.assertIn("反证", lead.reason)
        self.assertFalse(self.views["scores"])

    def test_recoverable_rejections_use_the_quote_and_not_model_prose(self) -> None:
        self.claim.status = ClaimStatus.GAP
        self.claim.reason_code = RC.R_REVIEW_REQUIRED
        self.claim.fact = "从未提及的预算和销售预测"
        lead = next(l for l in self.profile().leads if l.claim_id)
        self.assertEqual((lead.excerpt, lead.level), (self.text, 1))
        self.assertNotIn(self.claim.fact, str(lead))
        self.claim.quote = "正文中根本不存在的引用"
        self.assertFalse(any(l.claim_id for l in self.profile().leads))
        self.claim.reason_code = RC.R_ENTITY_MISMATCH
        self.assertEqual(self.profile().covered, 0)

    def test_unrelated_runs_lots_and_groups_cannot_fill_a_dimension(self) -> None:
        self.views["observations"] = [
            replace(self.obs, run_id="other"),
            replace(self.obs, opportunity_id="other"),
        ]
        self.claim.entity_id = "other"
        self.assertFalse(self.profile("C1").leads)
        self.views["observations"] = [self.obs]
        self.opp.lot_ref = "LOT-55"
        self.assertTrue(self.profile().leads)
        self.assertTrue(all(l.separate for l in self.profile().leads))
        self.assertEqual(self.profile().coverage_percent, 0)
        self.opp.lot_ref = None
        self.doc.run_id = "another"
        self.assertFalse(self.profile().leads)

    def test_search_hits_need_a_real_subject_content_and_safe_link(self) -> None:
        self.views["claims"] = []
        item = ObservationItem("H", "测试材料集团", "https://example.org/info", snippet=self.text)
        self.obs.document_ids = ()
        self.obs.items = (
            item,
            item,
            replace(item, url="javascript:alert(1)"),
            replace(item, url="https://example.org/any?token=private"),
            replace(item, publish_date="2099-01-01"),
            replace(item, snippet=""),
        )
        profile = self.profile()
        self.assertEqual(profile.covered, 2)
        self.assertEqual(len(profile.leads), 2)
        self.assertTrue(all(l.level == 1 and l.url == item.url for l in profile.leads))
        self.obs.status = ObsStatus.BLOCKED
        self.assertEqual(self.profile().covered, 0)

    def test_same_frozen_fact_needs_independent_sources_and_business_gates(self) -> None:
        self.views["claims"].append(replace(self.claim, claim_id="C2", document_id="D-2"))
        self.views["documents"]["D-2"] = make_doc("D-2", source_family=self.doc.source_family)
        self.assertEqual(self.profile("C1", "C2").levels[Dimension.DIRECTION], 3)
        self.views["documents"]["D-2"].source_family = "another"
        self.assertEqual(self.profile("C1", "C2").levels[Dimension.DIRECTION], 4)
        step = WorkflowStep("passed", "", ("C1",))
        row = DimensionScore(Dimension.DIRECTION, 3, ("C1",))
        score = OpportunityScore(
            "S",
            RUN_ID,
            OPP_ID,
            Track.INDUSTRY,
            {"direction": row},
            tier=Tier.PRIORITY,
            complete=True,
            s=85,
            window_status="intent",
            industry_workflow=BusinessWorkflow(step, step, step),
        )
        self.views["scores"][OPP_ID] = score
        self.assertEqual(self.profile("C1", "C2").levels[Dimension.DIRECTION], 5)
        score.tier = Tier.EXCLUDED
        self.assertEqual(self.profile("C1", "C2").levels[Dimension.DIRECTION], 4)
        self.assertIn("排除", self.profile("C1", "C2").maturity)
        self.views["claims"][1].fact = "不同的工作内容"
        self.assertEqual(self.profile("C1", "C2").levels[Dimension.DIRECTION], 3)

    def test_capacity_has_a_warning_but_does_not_add_pain_information(self) -> None:
        rule = CFG.rubric.judgment_keys["PAIN-PARTIAL-METRIC"]
        text = "设计产能 10 万吨/年，产能利用率约百分之八十。"
        self.read.return_value = text
        self.views["claims"] = [
            make_claim("C1", rule.fact_class, 2, judgment_key="PAIN-PARTIAL-METRIC", quote=text)
        ]
        result = self.profile("C1")
        self.assertEqual(result.levels[Dimension.PAIN], 0)
        self.assertIn("产能表", result.leads[0].reason)

    def test_flagged_production_row_without_header_remains_review_only(self) -> None:
        key = "PAIN-PARTIAL-METRIC"
        row = "示例制品 1200 84.30% 400"
        self.read.return_value = "产品 设计产能 产能利用率 在建产能\n" + row
        claim = make_claim(
            "C1", CFG.rubric.judgment_keys[key].fact_class, 2, judgment_key=key, quote=row
        )
        self.views["claims"] = [
            replace(
                claim,
                status=ClaimStatus.GAP,
                reason_code=RC.R_REVIEW_REQUIRED,
                reasons=(RC.R_REVIEW_REQUIRED, "PAIN_PRODUCTION_CAPACITY"),
                validated_anchor=None,
            )
        ]
        profile = self.profile()
        self.assertEqual(profile.levels[Dimension.PAIN], 0)
        self.assertNotIn(Dimension.PAIN, profile.estimates)
        self.assertIn("产能表", next(lead for lead in profile.leads if lead.claim_id).reason)

    def test_grant_identifiers_require_an_exact_row_and_verified_byline(self) -> None:
        unit = "示例材料学院"
        name = "测试甲"
        self.opp.execution_unit = unit
        self.opp.track = Track.ACADEMIC
        self.views["entities"] = [
            make_entity(track=Track.ACADEMIC, canonical_name=name, primary_unit=unit)
        ]
        self.doc.doc_type = DocType.PAPER
        self.doc.access_level = AccessLevel.ABSTRACT
        self.doc.source_id = "S03"
        records = index_funding_records([("示例基金", "ZZ-940012"), ("示例基金", "ZZ-940013")])
        self.doc.identifiers["index_funding_records"] = records
        byline = f"署名：{name} | 作者单位：{unit}"
        self.read.return_value = byline + "\n" + index_funding_line(records[0])
        self.claim.judgment_key = "DIR-IDENTITY"
        self.claim.source_id = "S03"
        self.claim.quote = byline
        index = [item for item in self.profile("C1").leads if item.source_kind == "论文资助索引"]
        self.assertEqual(len(index), 1)
        self.assertIn("ZZ-940012", index[0].excerpt)
        self.assertEqual(index[0].level, 1)
        self.assertFalse(any(i.source_kind == "论文资助索引" for i in self.profile().leads))
        self.claim.quote = "署名：测试甲 | 作者单位：其他学院"
        self.assertFalse(any(i.source_kind == "论文资助索引" for i in self.profile("C1").leads))

    def test_publication_and_standalone_export_use_the_same_queue(self) -> None:
        with TemporaryDirectory() as temp:
            info = app.create_run(
                text="企业全称\n测试材料集团",
                track="industry",
                run_id=RUN_ID,
                cutoff=self.run.cutoff_date,
                out_dir=Path(temp),
            )
            folder = Path(info["run_dir"])
            with open_store(folder / "ledger.sqlite") as store:
                run = store.get_run(RUN_ID)
                self.assertEqual(store.list_opportunities(RUN_ID)[0].opportunity_id, OPP_ID)
                store.record_observation(self.obs, [self.doc], {"D-1": self.text}, claims=[])
                store.save_snapshot(
                    Snapshot(
                        "S",
                        RUN_ID,
                        NOW,
                        run.config_digest,
                        store.evidence_digest(RUN_ID),
                        {"run": run.to_dict(), "scores": []},
                    )
                )
            with (
                offline_report_writer(),
                patch.object(workbook, "export_workbook", wraps=workbook.export_workbook) as export,
            ):
                pub = app.generate_reports(folder)
                app.export_workbook(folder, Path(temp) / "standalone.xlsx")
            self.assertTrue(pub["manifest"]["validation"]["ok"])
            profiles = [c.kwargs["information_profiles"] for c in export.call_args_list]
            self.assertEqual(len(profiles), 2)
            self.assertEqual(profiles[0], profiles[1])
            self.assertEqual(profiles[0][OPP_ID].coverage_percent, 25)
            metrics_text = Path(pub["files"]["metrics"]).read_text(encoding="utf-8")
            info_metrics = json.loads(metrics_text)["information_profiles"][OPP_ID]
            self.assertEqual(info_metrics["coverage_percent"], 25)
            self.assertEqual(info_metrics["covered_dimensions"], 2)
            self.assertEqual(info_metrics["review_rows"], 2)
            self.assertNotIn(self.text, metrics_text)
            with open_store(folder / "ledger.sqlite") as store:
                self.assertFalse(store.list_scores(RUN_ID))
                self.assertFalse(store.list_claims_by_run(RUN_ID))
