"""Tests for mca_harness.evidence.gap (补证队列, CONTRACTS §5.5)."""

from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import config as config_mod
from mca_harness.config import Card, Playbook
from mca_harness.domain import (
    DIMENSION_ORDER,
    DIMENSIONS,
    Dimension,
    DimensionScore,
    Claim,
    ClaimStatus,
    Confidence,
    Gap,
    Opportunity,
    OpportunityScore,
    Support,
    Tier,
    Track,
    WindowStatus,
)
from mca_harness.evidence import gap as gap_mod

CFG = config_mod.load_config(ROOT / "config")
RUN_ID = "R-GAP"
OPP_ID = "O-IND-00001-01"
NOW = "2026-11-25T08:00:00Z"


def make_opp(
    *,
    opportunity_id: str = OPP_ID,
    track: Track = Track.INDUSTRY,
    window: WindowStatus = WindowStatus.OPEN_SOLICITATION,
) -> Opportunity:
    return Opportunity(
        opportunity_id=opportunity_id,
        run_id=RUN_ID,
        entity_id="E-IND-00001",
        track=track,
        execution_unit="测试材料集团研发中心",
        experiment_stage="待定位",
        window_status=window,
    )


def dim_score(
    dimension: Dimension,
    anchor: int | None,
    confidence: Confidence = Confidence.MEDIUM,
    notes: tuple = (),
) -> DimensionScore:
    return DimensionScore(
        dimension,
        anchor,
        (f"C-{dimension.value}",) if anchor is not None else (),
        (),
        confidence,
        notes,
    )


def make_score(
    dims: dict[str, DimensionScore] | None = None,
    *,
    s: float | None = 40.0,
    confidence: Confidence = Confidence.MEDIUM,
    complete: bool = False,
    qualification: str = "pass",
    window: str = "open_solicitation",
) -> OpportunityScore:
    dimensions = dims if dims is not None else {}
    return OpportunityScore(
        score_id="SC-1",
        run_id=RUN_ID,
        opportunity_id=OPP_ID,
        track=Track.INDUSTRY,
        dimensions=dimensions,
        s=s,
        l=None if s is not None else 30.0,
        u=None if s is not None else 60.0,
        coverage=1.0 if s is not None else 0.5,
        confidence=confidence,
        complete=complete,
        qualification={"status": qualification, "reasons": ["REVENUE_MISSING"], "revenue": {}},
        window_status=window,
        ordering={"formal": s is not None, "opportunity_id": OPP_ID},
    )


def make_claim(
    claim_id: str,
    *,
    dimension: Dimension = Dimension.INTEGRATION,
    fact_class: str = "integration.partial",
    status: ClaimStatus = ClaimStatus.ACCEPTED,
    proposed: int | None = 4,
) -> Claim:
    return Claim(
        claim_id=claim_id,
        run_id=RUN_ID,
        opportunity_id=OPP_ID,
        entity_id="E-IND-00001",
        judgment_key="INT-BOTH-DOCS",
        dimension=dimension,
        fact="事实",
        quote="计划在2026年完成高通量XRD表征平台建设",
        locator="p1",
        document_id="D-1",
        support=Support.SUPPORT,
        fact_class=fact_class,
        proposed_anchor=proposed,
        status=status,
    )


class GapSourceTest(unittest.TestCase):
    def test_missing_dimensions_in_weight_order(self):
        present = {
            "pain": dim_score(Dimension.PAIN, 5),
            "compliance": dim_score(Dimension.COMPLIANCE, 5),
        }
        gaps = gap_mod.build_gaps(make_opp(), make_score(present), [], CFG, run_id=RUN_ID)
        missing = [g for g in gaps if g.reason_code == gap_mod.G_MISSING_DIMENSION]
        self.assertEqual({g.dimension.value for g in missing}, {"direction", "purchasing_power",
                                                                 "automation", "willingness", "integration"})
        # 15-weight directions first (fixed dimension order breaks the tie)
        self.assertEqual(missing[0].dimension, Dimension.DIRECTION)
        self.assertGreaterEqual(missing[0].priority, missing[-1].priority)
        # V2 §5: 按本轨权重排序补证，同权重按维度表顺序
        track_value = make_opp().track.value
        track_weights = CFG.rubric.weights.get(track_value, {})
        weights = {
            dim.value: int(track_weights.get(dim.value, 0)) for dim in DIMENSIONS
        }
        for g in missing:
            self.assertEqual(
                g.priority,
                float(weights[g.dimension.value] * 10 + (len(DIMENSIONS) - DIMENSION_ORDER[g.dimension.value])),
            )

    def test_low_confidence_gap(self):
        dims = {"direction": dim_score(Dimension.DIRECTION, 3, Confidence.LOW)}
        gaps = gap_mod.build_gaps(make_opp(), make_score(dims), [], CFG, run_id=RUN_ID)
        low = [g for g in gaps if g.reason_code == gap_mod.G_LOW_CONFIDENCE]
        self.assertEqual(len(low), 1)
        self.assertEqual(low[0].dimension, Dimension.DIRECTION)

    def test_unresolved_conflict_gap(self):
        claim = make_claim("C-CF", status=ClaimStatus.CONFLICT)
        gaps = gap_mod.build_gaps(make_opp(), make_score(), [claim], CFG, run_id=RUN_ID)
        conflicts = [g for g in gaps if g.reason_code == "R_CONFLICT"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].dimension, Dimension.INTEGRATION)
        self.assertEqual(conflicts[0].judgment_key, "INT-BOTH-DOCS")
        self.assertIn("C-CF", conflicts[0].description)

    def test_qualification_pending_gap(self):
        score = make_score(qualification="pending")
        gaps = gap_mod.build_gaps(make_opp(), score, [], CFG, run_id=RUN_ID)
        self.assertTrue(any(g.reason_code == gap_mod.G_QUALIFICATION_PENDING for g in gaps))

    def test_window_unknown_gap(self):
        score = make_score(window="unknown")
        gaps = gap_mod.build_gaps(make_opp(), score, [], CFG, run_id=RUN_ID)
        self.assertTrue(any(g.reason_code == gap_mod.G_WINDOW_UNKNOWN for g in gaps))

    def test_device_table_missing_gap(self):
        config = dataclasses.replace(CFG, device_table=None)
        claim = make_claim("C-DEV", proposed=4)
        gaps = gap_mod.build_gaps(make_opp(), make_score(), [claim], config, run_id=RUN_ID)
        device = [g for g in gaps if g.reason_code == "R_DEVICE_TABLE_REQUIRED"]
        self.assertEqual(len(device), 1)
        self.assertEqual(device[0].dimension, Dimension.INTEGRATION)

    def test_no_device_gap_when_table_present(self):
        claim = make_claim("C-DEV", proposed=4)
        gaps = gap_mod.build_gaps(make_opp(), make_score(), [claim], CFG, run_id=RUN_ID)
        self.assertFalse(any(g.reason_code == "R_DEVICE_TABLE_REQUIRED" for g in gaps))

    def test_review_claim_gap(self):
        claim = make_claim("C-RV", status=ClaimStatus.GAP)
        gaps = gap_mod.build_gaps(make_opp(), make_score(), [claim], CFG, run_id=RUN_ID)
        review = [g for g in gaps if g.reason_code == "R_REVIEW_REQUIRED"]
        self.assertEqual(len(review), 1)
        self.assertIn("C-RV", review[0].description)

    def test_score_none_is_supported(self):
        gaps = gap_mod.build_gaps(make_opp(), None, [], CFG, run_id=RUN_ID)
        missing = [g for g in gaps if g.reason_code == gap_mod.G_MISSING_DIMENSION]
        self.assertEqual(len(missing), len(DIMENSIONS))
        self.assertTrue(any(g.reason_code == gap_mod.G_QUALIFICATION_PENDING for g in gaps))
        self.assertTrue(any(g.reason_code == gap_mod.G_WINDOW_UNKNOWN for g in gaps))

    def test_gaps_are_deterministic_and_deduplicated(self):
        claim = make_claim("C-CF", status=ClaimStatus.CONFLICT)
        first = gap_mod.build_gaps(make_opp(), make_score(), [claim], CFG, run_id=RUN_ID)
        second = gap_mod.build_gaps(make_opp(), make_score(), [claim], CFG, run_id=RUN_ID)
        self.assertEqual(
            [(g.gap_id, g.reason_code, g.priority) for g in first],
            [(g.gap_id, g.reason_code, g.priority) for g in second],
        )
        self.assertEqual(len({g.gap_id for g in first}), len(first))
        self.assertEqual(len({(g.reason_code, g.dimension, g.judgment_key) for g in first}), len(first))

    def test_blockers_outrank_missing_dimensions(self):
        claim = make_claim("C-RV", status=ClaimStatus.GAP)
        gaps = gap_mod.build_gaps(
            make_opp(), make_score(qualification="pending"), [claim], CFG, run_id=RUN_ID
        )
        missing_priority = max(
            g.priority for g in gaps if g.reason_code == gap_mod.G_MISSING_DIMENSION
        )
        by_code = {g.reason_code: g.priority for g in gaps}
        self.assertGreater(by_code[gap_mod.G_QUALIFICATION_PENDING], missing_priority)
        self.assertGreater(by_code["R_REVIEW_REQUIRED"], missing_priority)


class SuggestedCardsTest(unittest.TestCase):
    def _config_with_playbook(self):
        def card(card_id, keys):
            return Card(
                card_id=card_id, task="任务", track="both", source_ids=(),
                query_templates={}, expected_facts=(), misjudgments=(),
                judgment_keys=tuple(keys), stages=(), priority=1, max_results=10,
                target_gap="", stop_conditions=(), requires_fields=(),
            )

        cards = {
            "Q01": card("Q01", ("WIL-TASK",)),
            "Q02": card("Q02", ("WIL-TIMELINE",)),
            "Q03": card("Q03", ("PAIN-BOTTLENECK",)),
            "Q04": card("Q04", ("COM-REVIEWABLE",)),
        }
        playbook = Playbook(
            track="industry", version="test", stages=(),
            first_round=("Q04",), targeted_rounds=("Q03", "Q01", "Q02"),
        )
        return dataclasses.replace(CFG, cards=cards, playbooks={"industry": playbook})

    def test_suggested_cards_from_playbook_and_judgment_keys(self):
        config = self._config_with_playbook()
        gaps = gap_mod.build_gaps(
            make_opp(), make_score({"pain": dim_score(Dimension.PAIN, 5), "direction": dim_score(Dimension.DIRECTION, 3),
                                    "purchasing_power": dim_score(Dimension.PURCHASING_POWER, 3),
                                    "automation": dim_score(Dimension.AUTOMATION, 3),
                                    "integration": dim_score(Dimension.INTEGRATION, 2),
                                    "compliance": dim_score(Dimension.COMPLIANCE, 5)}),
            [], config, run_id=RUN_ID,
        )
        willingness = [g for g in gaps if g.dimension is Dimension.WILLINGNESS][0]
        self.assertEqual(list(willingness.suggested_cards), ["Q01", "Q02"])
        self.assertLessEqual(len(willingness.suggested_cards), 2)

    def test_qualification_gap_suggests_identity_or_revenue_cards(self):
        config = self._config_with_playbook()
        gaps = gap_mod.build_gaps(make_opp(), make_score(qualification="pending"), [], config,
                                  run_id=RUN_ID)
        qualification = [g for g in gaps if g.reason_code == gap_mod.G_QUALIFICATION_PENDING][0]
        self.assertLessEqual(len(qualification.suggested_cards), 2)

    def test_window_gap_suggests_procurement_cards(self):
        gaps = gap_mod.build_gaps(make_opp(), make_score(window="unknown"), [], CFG, run_id=RUN_ID)
        window = [g for g in gaps if g.reason_code == gap_mod.G_WINDOW_UNKNOWN][0]
        playbook = CFG.playbooks["industry"]
        allowed = set(playbook.targeted_rounds) | set(playbook.first_round)
        self.assertLessEqual(len(window.suggested_cards), 2)
        for card_id in window.suggested_cards:
            self.assertIn(card_id, allowed)

    def test_suggested_cards_at_most_two_real_config(self):
        gaps = gap_mod.build_gaps(make_opp(), make_score(), [], CFG, run_id=RUN_ID)
        for gap in gaps:
            self.assertLessEqual(len(gap.suggested_cards), 2)


class PriorityTest(unittest.TestCase):
    def test_missing_dimension_priority_formula(self):
        missing_pain = Gap(
            gap_id="G1", run_id=RUN_ID, opportunity_id=OPP_ID,
            reason_code=gap_mod.G_MISSING_DIMENSION, description="",
            dimension=Dimension.PAIN,
        )
        missing_compliance = Gap(
            gap_id="G2", run_id=RUN_ID, opportunity_id=OPP_ID,
            reason_code=gap_mod.G_MISSING_DIMENSION, description="",
            dimension=Dimension.COMPLIANCE,
        )
        self.assertEqual(gap_mod.priority_for(missing_pain, CFG), 256.0)
        self.assertEqual(gap_mod.priority_for(missing_compliance, CFG), 101.0)

    def test_priority_is_track_aware_via_max_weight(self):
        pain = Gap(
            gap_id="G1", run_id=RUN_ID, opportunity_id=OPP_ID,
            reason_code=gap_mod.G_MISSING_DIMENSION, description="",
            dimension=Dimension.PAIN,
        )
        value = gap_mod.priority_for(pain, CFG)
        self.assertGreaterEqual(value, 25 * 10)  # max(pain weight)


if __name__ == "__main__":
    unittest.main()
