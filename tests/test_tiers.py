"""Tests for mca_harness.decision.tiers (V2 §5 tiers and ordering)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import config as config_mod
from mca_harness.decision import tiers
from mca_harness.domain import (
    Claim,
    ClaimStatus,
    Confidence,
    Dimension,
    DimensionScore,
    Opportunity,
    OpportunityScore,
    Support,
    Tier,
    Track,
    WindowStatus,
)

CFG = config_mod.load_config(ROOT / "config")
RUN_ID = "R-TIER"
NOW = "2026-11-25T08:00:00Z"


def make_opp(
    *,
    opportunity_id: str = "O-IND-00001-01",
    track: Track = Track.INDUSTRY,
    window: WindowStatus = WindowStatus.OPEN_SOLICITATION,
    entity_id: str = "E-IND-00001",
) -> Opportunity:
    return Opportunity(
        opportunity_id=opportunity_id,
        run_id=RUN_ID,
        entity_id=entity_id,
        track=track,
        execution_unit="测试材料集团研发中心" if track is Track.INDUSTRY else "北京大学材料学院",
        experiment_stage="待定位",
        window_status=window,
    )


def make_score(
    s: float | None,
    *,
    confidence: Confidence = Confidence.MEDIUM,
    complete: bool = True,
    qualification: str = "pass",
    opportunity_id: str = "O-IND-00001-01",
    track: Track = Track.INDUSTRY,
    ordering: dict | None = None,
    reasons: tuple = (),
    risk: tuple = (),
) -> OpportunityScore:
    return OpportunityScore(
        score_id=f"SC-{opportunity_id}",
        run_id=RUN_ID,
        opportunity_id=opportunity_id,
        track=track,
        dimensions={},
        s=s,
        l=None if s is not None else 40.0,
        u=None if s is not None else 70.0,
        coverage=1.0 if s is not None else 0.6,
        confidence=confidence,
        complete=complete,
        reasons=reasons,
        risk=risk,
        qualification={"status": qualification, "reasons": [], "revenue": {}},
        window_status="open_solicitation",
        ordering=ordering
        or {
            "total": s,
            "confidence_rank": confidence.rank,
            "latest_evidence_date": "2025-06-01",
            "pain": 3,
            "compliance_risk": 0,
            "opportunity_id": opportunity_id,
            "formal": s is not None,
        },
        computed_at=NOW,
    )


def ban_claim(claim_id: str = "C-BAN") -> Claim:
    return Claim(
        claim_id=claim_id,
        run_id=RUN_ID,
        opportunity_id="O-IND-00001-01",
        entity_id="E-IND-00001",
        judgment_key="COM-BLOCKED",
        dimension=Dimension.COMPLIANCE,
        fact="存在已核实的禁联",
        quote="该单位明确拒绝合作",
        locator="p1",
        document_id="D-1",
        fact_class="compliance.rebuttal_blocked",
        support=Support.REBUTTAL,
        validated_anchor=0,
        status=ClaimStatus.ACCEPTED,
    )


class TierBoundaryTest(unittest.TestCase):
    def test_priority_at_70_boundary(self):
        score = make_score(70.0)
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.PRIORITY)

    def test_past_and_same_day_procurement_deadlines_require_review(self):
        cases = (("2026-11-24", Tier.VERIFY), ("2026-11-25", Tier.VERIFY),
                 ("2026-11-26", Tier.PRIORITY))
        for date, expected in cases:
            with self.subTest(date=date):
                opp = make_opp()
                opp.window_deadline = date
                self.assertIs(tiers.tier_for(make_score(90.0), opp, [], CFG, cutoff="2026-11-25"), expected)

    def test_69_9_goes_to_verify(self):
        score = make_score(69.9, confidence=Confidence.HIGH)
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.VERIFY)

    def test_verify_at_40_boundary(self):
        self.assertIs(tiers.tier_for(make_score(40.0), make_opp(), [], CFG), Tier.VERIFY)

    def test_below_40_with_sufficient_evidence_is_excluded(self):
        score = make_score(39.9, confidence=Confidence.MEDIUM)
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.EXCLUDED)

    def test_below_40_with_low_confidence_stays_verify(self):
        score = make_score(39.9, confidence=Confidence.LOW)
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.VERIFY)

    def test_below_40_with_unknown_window_stays_verify(self):
        opp = make_opp(window=WindowStatus.UNKNOWN)
        self.assertIs(tiers.tier_for(make_score(39.9), opp, [], CFG), Tier.VERIFY)

    def test_academic_priority_requires_task_evidence_for_the_same_opportunity(self):
        opp = make_opp(track=Track.ACADEMIC, opportunity_id="O-ACA-01")
        score = make_score(85.0, track=Track.ACADEMIC, opportunity_id=opp.opportunity_id)
        claim = ban_claim("C-TASK")
        claim.fact_class = "direction.material_method_task"
        claim.judgment_key = "DIR-MATERIAL-TASK"
        claim.dimension = Dimension.DIRECTION
        claim.support = Support.SUPPORT
        claim.validated_anchor = 3
        self.assertIs(tiers.tier_for(score, opp, [claim], CFG), Tier.VERIFY)
        claim.opportunity_id = opp.opportunity_id
        self.assertIs(tiers.tier_for(score, opp, [claim], CFG), Tier.PRIORITY)

    def test_missing_formal_score_goes_to_verify(self):
        score = make_score(None, complete=False)
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.VERIFY)

    def test_high_score_low_confidence_goes_to_verify(self):
        score = make_score(85.0, confidence=Confidence.LOW)
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.VERIFY)

    def test_high_score_pending_qualification_goes_to_verify(self):
        score = make_score(85.0, qualification="pending")
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.VERIFY)

    def test_high_score_unknown_window_goes_to_verify(self):
        opp = make_opp(window=WindowStatus.UNKNOWN)
        self.assertIs(tiers.tier_for(make_score(85.0), opp, [], CFG), Tier.VERIFY)

    def test_unresolved_conflict_blocks_priority(self):
        score = make_score(85.0, reasons=("CONFLICT:pain",))
        self.assertIs(tiers.tier_for(score, make_opp(), [], CFG), Tier.VERIFY)


class HardExclusionTest(unittest.TestCase):
    def test_closed_windows_exclude_even_high_score(self):
        for window in (
            WindowStatus.AWARDED,
            WindowStatus.TERMINATED,
            WindowStatus.ACCEPTED,
            WindowStatus.OPERATIONAL,
        ):
            with self.subTest(window=window):
                opp = make_opp(window=window)
                self.assertIs(
                    tiers.tier_for(make_score(95.0), opp, [], CFG), Tier.EXCLUDED
                )

    def test_open_window_does_not_exclude(self):
        self.assertIs(
            tiers.tier_for(make_score(95.0), make_opp(), [], CFG), Tier.PRIORITY
        )

    def test_compliance_ban_excludes(self):
        self.assertIs(
            tiers.tier_for(make_score(95.0), make_opp(), [ban_claim()], CFG), Tier.EXCLUDED
        )

    def test_qualification_fail_excludes(self):
        self.assertIs(
            tiers.tier_for(make_score(95.0, qualification="fail"), make_opp(), [], CFG),
            Tier.EXCLUDED,
        )


class OrderingTest(unittest.TestCase):
    def test_ordering_keys_follow_contract_order(self):
        high = make_score(
            80.0,
            confidence=Confidence.HIGH,
            ordering={
                "total": 80.0,
                "confidence_rank": 3,
                "latest_evidence_date": "2026-01-01",
                "pain": 5,
                "compliance_risk": 0,
                "opportunity_id": "O-A",
                "formal": True,
            },
        )
        low = make_score(
            70.0,
            confidence=Confidence.MEDIUM,
            ordering={
                "total": 70.0,
                "confidence_rank": 2,
                "latest_evidence_date": "2025-01-01",
                "pain": 3,
                "compliance_risk": 1,
                "opportunity_id": "O-B",
                "formal": True,
            },
        )
        self.assertLess(tiers.ordering_keys(high, CFG), tiers.ordering_keys(low, CFG))
        # tie on total -> higher confidence first
        a = make_score(70.0, confidence=Confidence.HIGH)
        b = make_score(70.0, confidence=Confidence.MEDIUM)
        self.assertLess(tiers.ordering_keys(a, CFG), tiers.ordering_keys(b, CFG))
        # tie on total+confidence -> newer evidence first
        a = make_score(70.0, ordering={"total": 70.0, "confidence_rank": 2,
                                       "latest_evidence_date": "2026-01-01", "pain": 1,
                                       "compliance_risk": 0, "opportunity_id": "O-A",
                                       "formal": True})
        b = make_score(70.0, ordering={"total": 70.0, "confidence_rank": 2,
                                       "latest_evidence_date": "2025-01-01", "pain": 1,
                                       "compliance_risk": 0, "opportunity_id": "O-B",
                                       "formal": True})
        self.assertLess(tiers.ordering_keys(a, CFG), tiers.ordering_keys(b, CFG))
        # tie on everything -> opportunity id ascending
        a = make_score(70.0, opportunity_id="O-A")
        b = make_score(70.0, opportunity_id="O-B")
        self.assertLess(tiers.ordering_keys(a, CFG), tiers.ordering_keys(b, CFG))


class RankScoresTest(unittest.TestCase):
    def test_upcoming_procurement_deadline_breaks_priority_ties(self):
        later = make_opp(opportunity_id="O-IND-00001-01")
        earlier = make_opp(opportunity_id="O-IND-00002-01")
        higher = make_opp(opportunity_id="O-IND-00003-01")
        later.window_deadline, earlier.window_deadline = "2026-12-20", "2026-11-26"
        opps = (later, earlier, higher)
        scores = [make_score(total, opportunity_id=opp.opportunity_id)
                  for total, opp in zip((80.0, 80.0, 85.0), opps)]
        ranked = tiers.rank_scores(scores, opps, CFG, cutoff="2026-11-25")
        self.assertEqual([score.opportunity_id for score in ranked],
                         [opp.opportunity_id for opp in (higher, earlier, later)])
        self.assertEqual([score.rank for score in ranked], [1, 2, 2])

    def test_same_evidence_and_score_share_a_rank_with_stable_id_order(self):
        ids = ("O-IND-00001-01", "O-IND-00002-01", "O-IND-00003-01")
        opps = [make_opp(opportunity_id=opp_id) for opp_id in ids]
        scores = [make_score(total, opportunity_id=opp_id)
                  for total, opp_id in zip((80.0, 80.0, 70.0), ids)]
        ranked = tiers.rank_scores(list(reversed(scores)), opps, CFG)
        self.assertEqual([score.opportunity_id for score in ranked], list(ids))
        self.assertEqual([score.rank for score in ranked], [1, 1, 3])

    def test_ranks_per_track_and_tier(self):
        opp_a = make_opp(opportunity_id="O-IND-00001-01")
        opp_b = make_opp(opportunity_id="O-IND-00002-01", entity_id="E-IND-00002")
        opp_c = make_opp(opportunity_id="O-IND-00003-01", entity_id="E-IND-00003")
        opp_aca = make_opp(opportunity_id="O-ACA-00001-01", track=Track.ACADEMIC,
                           entity_id="E-ACA-00001")
        opps = {opp.opportunity_id: opp for opp in (opp_a, opp_b, opp_c, opp_aca)}
        score_a = make_score(82.0, opportunity_id=opp_a.opportunity_id)
        score_b = make_score(75.0, opportunity_id=opp_b.opportunity_id)
        score_c = make_score(45.0, opportunity_id=opp_c.opportunity_id)
        score_aca = make_score(90.0, opportunity_id=opp_aca.opportunity_id,
                               track=Track.ACADEMIC, confidence=Confidence.HIGH)
        for score, opp in (
            (score_a, opp_a), (score_b, opp_b), (score_c, opp_c), (score_aca, opp_aca)
        ):
            score.tier = tiers.tier_for(score, opp, [], CFG)
        ranked = tiers.rank_scores([score_a, score_b, score_c, score_aca], opps, CFG)
        self.assertEqual(len(ranked), 4)
        # academic rank restarts at 1 even though its total is the highest
        self.assertEqual(score_aca.rank, 1)
        self.assertEqual(score_a.rank, 1)
        self.assertEqual(score_b.rank, 2)
        self.assertEqual(score_c.rank, 1)
        self.assertEqual(ranked[0].opportunity_id, opp_aca.opportunity_id)

    def test_missing_formal_score_is_last_and_rank_none(self):
        opps = [make_opp(opportunity_id="O-IND-00001-01"),
                make_opp(opportunity_id="O-IND-00002-01", entity_id="E-IND-00002")]
        formal = make_score(55.0, opportunity_id=opps[0].opportunity_id)
        informal = make_score(None, complete=False, opportunity_id=opps[1].opportunity_id)
        for score, opp in zip((formal, informal), opps):
            score.tier = tiers.tier_for(score, opp, [], CFG)
        ranked = tiers.rank_scores([informal, formal], opps, CFG)
        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0].opportunity_id, formal.opportunity_id)
        self.assertEqual(ranked[0].rank, 1)
        self.assertEqual(ranked[1].opportunity_id, informal.opportunity_id)
        self.assertIsNone(ranked[1].rank)

    def test_computes_tier_when_missing(self):
        opp = make_opp()
        score = make_score(80.0)
        self.assertIsNone(score.tier)
        ranked = tiers.rank_scores([score], {opp.opportunity_id: opp}, CFG)
        self.assertIs(ranked[0].tier, Tier.PRIORITY)

    def test_accepts_opportunity_list(self):
        opp = make_opp()
        score = make_score(80.0)
        ranked = tiers.rank_scores({opp.opportunity_id: score}, [opp], CFG)
        self.assertEqual(ranked[0].rank, 1)

    def test_no_cross_track_rank_mixing(self):
        opp_ind = make_opp()
        opp_aca = make_opp(opportunity_id="O-ACA-00001-01", track=Track.ACADEMIC,
                           entity_id="E-ACA-00001")
        ind = make_score(50.0, opportunity_id=opp_ind.opportunity_id)
        aca = make_score(50.0, opportunity_id=opp_aca.opportunity_id, track=Track.ACADEMIC)
        ind.tier = aca.tier = Tier.VERIFY
        ranked = tiers.rank_scores([ind, aca], [opp_ind, opp_aca], CFG)
        self.assertEqual(ind.rank, 1)
        self.assertEqual(aca.rank, 1)
        self.assertEqual([s.track for s in ranked], [Track.ACADEMIC, Track.INDUSTRY])


if __name__ == "__main__":
    unittest.main()
