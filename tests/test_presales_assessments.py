"""Offline coverage of the frozen presales projection and its publication paths."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from mca_harness.config import default_config_dir, load_config
from mca_harness.domain import (
    DIMENSIONS,
    AccessLevel,
    BusinessWorkflow,
    Claim,
    ClaimStatus,
    Conflict,
    Dimension,
    DimensionScore,
    DocumentVersion,
    Entity,
    Opportunity,
    OpportunityScore,
    PilotPlan,
    Run,
    Support,
    Tier,
    ToolObservation,
    Track,
    WindowStatus,
    WorkflowStep,
)
from mca_harness.reporting import narrative, publish, workbook
from mca_harness.reporting.information import build_information_profiles
from mca_harness.reporting.information_types import InformationProfile
from mca_harness.reporting.presales import (
    PresalesAssessment,
    build_presales_assessments,
)
from mca_harness.reporting.reader import render_reader_report
from tests.test_report_narrative import _reply

_KEY = "O-TEST"
_DAY = "2026-11-01"
_AUTOMATION = (
    "示例材料厂的中试实验室已部署自动进样，样品编号与仪器状态自动回传，"
    "数据回传和维护责任由测试组管理。"
)


class PresalesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(default_config_dir())
        self.run = Run("R-TEST", "2026-11-30", tracks=("industry",))
        self.entity = Entity("E-TEST", self.run.run_id, Track.INDUSTRY, "示例材料厂")
        self.opp = Opportunity(
            _KEY,
            self.run.run_id,
            self.entity.entity_id,
            Track.INDUSTRY,
            "示例材料厂",
            "样品检测",
            window_status=WindowStatus.IN_RESEARCH,
        )
        self.score = OpportunityScore(
            "SC-TEST",
            self.run.run_id,
            _KEY,
            self.opp.track,
            tier=Tier.VERIFY,
            qualification={"status": "pass"},
            window_status=self.opp.window_status.value,
        )
        self.traceable: set[str] = set()
        self.views: dict[str, Any] = {
            "entities": [self.entity],
            "opportunities": [self.opp],
            "documents": {},
            "scores": {_KEY: self.score},
            "claims": [],
            "conflicts": [],
            "observations": [],
            "receipt": {},
            "tasks": [],
            "gaps": [],
        }

    def _claim(self, dim: Dimension, anchor: int) -> str:
        key = f"C-TEST-{dim.value}"
        doc = DocumentVersion(
            f"D-{dim.value}",
            self.run.run_id,
            "S01",
            f"https://source.example/{dim.value}",
            publish_date=_DAY,
            access_level=AccessLevel.FULL_TEXT,
            locator_kind="paragraph",
        )
        claim = Claim(
            key,
            self.run.run_id,
            _KEY,
            self.entity.entity_id,
            f"J-{dim.value}",
            dim,
            "本次试验的待评估条件",
            "示例材料厂试验组执行粉体样品的制备与检测。",
            "段落 1",
            doc.document_id,
            status=ClaimStatus.ACCEPTED,
            applicable_unit=self.opp.execution_unit,
            validated_anchor=anchor,
            support=Support.SUPPORT if anchor else Support.REBUTTAL,
        )
        self.views["documents"][doc.document_id] = doc
        self.views["claims"].append(claim)
        self.score.dimensions[dim.value] = DimensionScore(dim, anchor, (key,))
        self.traceable.add(key)
        return key

    def _stable_case(self) -> None:
        keys = {
            dim: self._claim(dim, anchor)
            for dim, anchor in zip(DIMENSIONS, (4, 5, 4, None, 5, 3, 3), strict=True)
            if anchor is not None
        }
        plan = PilotPlan(
            "单机",
            "候机与测量",
            "检测",
            "时长",
            "人工接管",
            "超限",
            (
                keys[Dimension.DIRECTION],
                keys[Dimension.PAIN],
                keys[Dimension.INTEGRATION],
                keys[Dimension.COMPLIANCE],
            ),
        )
        self.score.industry_workflow = BusinessWorkflow(
            WorkflowStep("passed", "", (keys[Dimension.DIRECTION],)),
            WorkflowStep("passed", "", (keys[Dimension.WILLINGNESS],)),
            WorkflowStep("passed", "", plan.claim_ids),
            pilot=plan,
        )

    def _profiles(self) -> None:
        doc = DocumentVersion(
            "D-TEST-AUT",
            self.run.run_id,
            "S01",
            "https://source.example/lab",
            title="示例材料厂中试实验室",
            publish_date=_DAY,
            access_level=AccessLevel.FULL_TEXT,
            locator_kind="paragraph",
        )
        self.views["documents"][doc.document_id] = doc
        self.views["observations"].append(
            ToolObservation(
                "OBS-AUT", self.run.run_id, _KEY, "T-AUT", "read", document_ids=(doc.document_id,)
            )
        )
        self.views["information_profiles"] = build_information_profiles(
            self.run,
            self.config,
            self.views,
            traceable=self.traceable,
            read_text=lambda did: (
                _AUTOMATION
                if did == doc.document_id
                else "示例材料厂试验组执行粉体样品的制备与检测。"
            ),
        )

    def _build(self) -> dict[str, PresalesAssessment]:
        return build_presales_assessments(
            self.run,
            self.config,
            self.views,
            traceable=self.traceable,
        )

    def test_sparse_stable_priority_and_full_total_preserve_frozen_scores(self) -> None:
        self._stable_case()
        snapshot = self.score.to_dict()
        sparse = self._build()[_KEY]
        self.assertEqual((sparse.lower, sparse.upper, sparse.verified_weight), (76, 86, 90))
        self.assertEqual((sparse.action, sparse.business_tier), ("priority", Tier.PRIORITY))
        self.assertEqual(sparse.match_strength, 84.4444)
        self.assertIsNone(sparse.verified_total)
        self.assertEqual(self.score.to_dict(), snapshot)
        json.dumps(sparse.to_dict())
        self._claim(Dimension.AUTOMATION, 3)
        self.score.complete = True
        self.score.s = 82.0
        self.score.rank = 7
        self.assertEqual(self._build()[_KEY].verified_total, self.score.s)
        self.assertEqual(self.score.rank, 7)

    def test_unknown_and_closed_windows_and_qualification_precede_strength(self) -> None:
        self._stable_case()
        self.opp.window_status = WindowStatus.UNKNOWN
        result = self._build()[_KEY]
        self.assertEqual((result.lower, result.upper, result.action), (76, 86, "manual_check"))
        self.assertIsNone(result.business_tier)
        self.assertIn("时区", result.next_question)
        self.opp.window_status = WindowStatus.AWARDED
        self.assertEqual(self._build()[_KEY].action, "window_closed")
        self.assertIsNone(self._build()[_KEY].research_order)
        self.score.qualification = {"status": "fail"}
        self.assertEqual(self._build()[_KEY].action, "qualification_failed")
        key = self.score.dimensions[Dimension.COMPLIANCE.value].claim_ids[0]
        claim = next(c for c in self.views["claims"] if c.claim_id == key)
        claim.judgment_key = "COM-BLOCKED"
        claim.support = Support.REBUTTAL
        claim.validated_anchor = 0
        self.assertEqual(self._build()[_KEY].action, "do_not_contact")

    def test_zero_counts_and_single_dimension_never_shows_a_strength(self) -> None:
        self._claim(Dimension.DIRECTION, 5)
        single = self._build()[_KEY]
        self.assertIsNone(single.match_strength)
        self.assertEqual(single.compliance, "unknown")
        self.assertEqual(single.axes[0].anchor, 5)
        self._claim(Dimension.COMPLIANCE, 0)
        result = self._build()[_KEY]
        self.assertEqual(
            (result.match_strength, result.verified_weight, result.lower),
            (60, 25, 15),
        )
        self.assertEqual(result.compliance, "low")

    def test_cross_entity_child_and_untraceable_claims_reject_entire_axis(self) -> None:
        self._stable_case()
        claim = self.views["claims"][0]
        for updates in (
            {"entity_id": "E-OTHER"},
            {"opportunity_id": "O-OTHER"},
            {"document_id": "D-WRONG"},
            {"applicable_unit": "异地子公司基地"},
            {"quote": ""},
        ):
            with self.subTest(updates=updates):
                self.views["claims"][0] = replace(claim, **updates)
                result = self._build()[_KEY]
                self.assertNotIn(Dimension.DIRECTION, [axis.dimension for axis in result.axes])
                self.assertIsNone(result.business_tier)
        self.views["claims"][0] = claim
        self.traceable.remove(claim.claim_id)
        self.assertIsNone(self._build()[_KEY].match_strength)
        child = replace(self.opp, opportunity_id="O-Z-CHILD", parent_opportunity_id=_KEY)
        self.views["opportunities"].append(child)
        self.views["scores"][child.opportunity_id] = replace(
            self.score, opportunity_id=child.opportunity_id
        )
        self.assertEqual(self._build()[child.opportunity_id].axes, ())
        self.assertTrue(self._build()[_KEY].representative)
        self.assertFalse(self._build()[child.opportunity_id].representative)

    def test_same_legal_entity_does_not_let_a_different_lot_count(self) -> None:
        self.opp.project_ref = "P-123"
        self.opp.lot_ref = "LOT-02"
        self._claim(Dimension.DIRECTION, 4)
        claim = self.views["claims"][0]
        claim.quote = "示例材料厂在项目 P-123 的 LOT-01 标包制备试样并检测。"
        self.assertEqual(self._build()[_KEY].axes, ())
        claim.quote = "示例材料厂在项目 P-123 的 LOT-02 标包制备试样并检测。"
        self.assertEqual(self._build()[_KEY].axes[0].anchor, 4)

    def test_estimate_is_kept_for_missing_axis_and_cannot_raise_verified_value(self) -> None:
        self._claim(Dimension.DIRECTION, 4)
        self._profiles()
        result = self._build()[_KEY]
        self.assertEqual((result.verified_weight, result.available_weight), (15, 35))
        auto = next(axis for axis in result.axes if axis.dimension is Dimension.AUTOMATION)
        self.assertEqual(auto.status, "estimated")
        self.assertIsNotNone(result.match_strength)
        profile = self.views["information_profiles"][_KEY]
        self.views["observations"][0].opportunity_id = "O-WRONG"
        self.assertEqual(self._build()[_KEY].available_weight, 15)
        self.views["observations"][0].opportunity_id = _KEY
        old = self.views["documents"]["D-TEST-AUT"]
        self.views["documents"]["D-TEST-AUT"] = replace(old, run_id="R-OTHER")
        self.assertEqual(self._build()[_KEY].available_weight, 15)
        self.views["documents"]["D-TEST-AUT"] = old
        self._claim(Dimension.AUTOMATION, 1)
        result = self._build()[_KEY]
        auto = next(axis for axis in result.axes if axis.dimension is Dimension.AUTOMATION)
        self.assertEqual(auto.anchor, 1)
        self.assertEqual(result.review_upgrades, (Dimension.AUTOMATION,))
        self.views["conflicts"] = [
            Conflict("CF-TEST", self.run.run_id, _KEY, "AUT-MENTION", (), status="open"),
        ]
        result = self._build()[_KEY]
        self.assertEqual(result.available_weight, 25)
        self.assertEqual(result.conflicts, (Dimension.AUTOMATION,))
        self.assertIn(Dimension.AUTOMATION, profile.estimates)

    def test_due_queue_separate_from_formal_rank_and_cutoff_blocks_priority(self) -> None:
        self._stable_case()
        self.opp.window_status = WindowStatus.OPEN_SOLICITATION
        self.opp.window_deadline = self.run.cutoff_date
        self.views["opportunities"].append(
            replace(
                self.opp,
                opportunity_id="O-B",
                window_deadline=None,
                window_status=WindowStatus.UNKNOWN,
            )
        )
        rows = self._build()
        self.assertIsNone(rows[_KEY].business_tier)
        self.assertEqual(rows[_KEY].research_order, 1)
        self.assertEqual(rows["O-B"].research_order, 2)
        self.assertIsNone(self.score.rank)

    def test_reader_writer_workbook_and_csv_share_the_projection(self) -> None:
        self._stable_case()
        self.views["information_profiles"] = {_KEY: InformationProfile(_KEY, {}, 0, "待核")}
        self.views["presales_assessments"] = self._build()
        kwargs = {
            "run": self.run,
            "config": self.config,
            "views": self.views,
            "traceable": self.traceable,
        }
        chat = Mock(side_effect=lambda _, payload, **_kwargs: _reply(json.loads(payload)))
        writer = narrative._ReportWriter(chat, "fixture", 0, max_tokens=1024)
        reports = (
            render_reader_report(**kwargs, kind="summary"),
            render_reader_report(**kwargs, kind="report"),
            writer.render(**kwargs, read_document=lambda _: ""),
        )
        for report in reports:
            self.assertIn("76–86", report)
            self.assertIn("已核区间支持优先", report)
            self.assertIn("覆盖 90%", report)
        self.assertNotIn("已核区间支持优先", str(chat.call_args_list))
        baseline = dict(self.views)
        baseline.pop("presales_assessments")
        baseline.pop("information_profiles")
        writer.render(**{**kwargs, "views": baseline}, read_document=lambda _: "")
        self.assertEqual(chat.call_args_list[0], chat.call_args_list[1])
        allowed = {doc.url for doc in self.views["documents"].values()}
        self.assertTrue(
            publish.validate_summary_text(
                reports[0],
                source_urls=allowed,
                reader_format=True,
            )["ok"]
        )
        for report in reports[1:]:
            result = publish.validate_comprehensive_text(
                report,
                source_urls=allowed,
                reader_format=True,
            )
            self.assertTrue(result["ok"], result)
        export = dict(self.views)
        export.pop("conflicts")
        with tempfile.TemporaryDirectory() as temp:
            paths = workbook.export_csv_dir(temp, **export, run=self.run, config=self.config)
            with Path(paths[-1]).open(encoding="utf-8-sig", newline="") as file:
                row = next(csv.DictReader(file))
            self.assertEqual(row["已核下限"], "76.0")
            self.assertEqual(row["已核总分"], "")
            self.assertEqual(row["销售行动"], "优先跟进")
            xlsx = workbook.export_workbook(
                Path(temp) / "Candidates.xlsx",
                **export,
                run=self.run,
                config=self.config,
            )
            import openpyxl

            loaded = openpyxl.load_workbook(xlsx, read_only=True)
            try:
                headers, cells = loaded["售前初评与行动"].values
                record = dict(zip(headers, cells, strict=True))
                self.assertEqual(record["已核上限"], 86)
                self.assertIsNone(record["已核总分"])
            finally:
                loaded.close()
