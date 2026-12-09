"""Offline regressions for historical-unit conflict detection and reporting."""

from __future__ import annotations

import unittest
from dataclasses import replace
from types import SimpleNamespace

from mca_harness.domain import (
    AccessLevel, Claim, ClaimStatus, Dimension, DocType, ObsStatus, Support, ToolObservation, Track,
)
from mca_harness.reporting.publish import validate_summary_text
from mca_harness.reporting.reader import render_reader_report
from mca_harness.runtime.affiliation_conflict import (
    AFFILIATION_SCOPE, academic_affiliation_candidates, classify_academic_affiliation,
)
from mca_harness.runtime.context import PlanningContext
from mca_harness.runtime.context_budget import ContextBudget, pack_planning_context
from tests.test_scoring import CFG, make_doc, make_entity, make_opp


class AffiliationConflictTests(unittest.TestCase):
    def setUp(self):
        self.entity = make_entity(track=Track.ACADEMIC, primary_unit="中国科学院云川应用化学研究所",
                                  canonical_name="何予清", attrs={})
        self.opp = make_opp(track=Track.ACADEMIC, execution_unit=self.entity.primary_unit)
        self.run = SimpleNamespace(run_id=self.opp.run_id, cutoff_date="2026-11-01",
                                   tracks=(Track.ACADEMIC,), material_scope=())
        self.url = "https://www2.byst.example.edu.cn/files/profile.pdf"
        self.rejected = {
            "url": self.url.replace("https://", "http://", 1), "title": self.entity.canonical_name,
            "source_id": "S29", "reason": "target_unit_missing",
        }
        self.search = self.observation("search", "search_records", status=ObsStatus.EMPTY,
                                       actual_params={"relevance_rejected": [self.rejected]})
        self.candidate, = academic_affiliation_candidates(self.entity, [self.search], CFG.policy)
        self.doc = make_doc("D-aff", title="导师简介", url=self.url, source_id="S29",
                            doc_type=DocType.NEWS, access_level=AccessLevel.ARTICLE_TEXT,
                            publish_date="2025-10-10", identifiers={
                                "candidate_scope": AFFILIATION_SCOPE,
                                "affiliation_candidate_id": self.candidate.candidate_id,
                                "affiliation_observation_id": self.candidate.observation_id,
                            })
        self.read = self.observation("read", "read_document", document_ids=(self.doc.document_id,))
        self.text = ("姓名：何予清\n2001-2016 中科院云川应化所研究员博士生导师\n"
                     "2016- 现在北原理工大学教授博士生导师\n")

    def observation(self, task, tool, **kwargs):
        return ToolObservation(f"OBS-{task}", self.opp.run_id, self.opp.opportunity_id,
                               f"QT-{task}", tool, **kwargs)

    def test_only_exact_names_on_policy_allowed_official_domains_are_kept(self):
        details = [
            {**self.rejected, "title": "何予清等发表新论文"},
            {**self.rejected, "url": "https://unsupported.example.com/profile.pdf"},
            {**self.rejected, "url": "http://someone@byst.example.edu.cn/profile.pdf"},
            {**self.rejected, "reason": "target_name_missing"},
            self.rejected, {**self.rejected, "url": self.url},
            {**self.rejected, "url": self.url.replace("profile", "secondary")},
            {**self.rejected, "url": self.url.replace("profile", "tertiary")},
        ]
        observed = replace(self.search, actual_params={"relevance_rejected": details})
        leads = academic_affiliation_candidates(self.entity, [observed], CFG.policy)
        self.assertEqual([item.url for item in leads],
                         [self.url, self.url.replace("profile", "secondary")])
        self.assertEqual(leads[0], self.candidate)

    def test_retained_timeline_confirms_the_old_appointment_has_ended(self):
        fact = classify_academic_affiliation(self.doc, self.text, self.entity, self.run.cutoff_date)
        self.assertTrue(fact.input_period_closed)
        self.assertEqual((fact.previous_unit, fact.previous_until), ("中科院云川应化所", "2016"))
        self.assertEqual((fact.current_unit, fact.current_since), ("北原理工大学", "2016"))
        self.assertIn(fact.current_quote, self.text)
        self.assertEqual(fact.current_line, 3)
        self.assertEqual(self.opp.execution_unit, "中国科学院云川应用化学研究所")
        self.assertIsNone(classify_academic_affiliation(
            replace(self.doc, identifiers={}), self.text, self.entity, self.run.cutoff_date,
        ))

    def test_current_affiliation_is_not_confirmed_by_different_profile_or_future_role(self):
        other = "姓名：何予清\n简介\n姓名：林田\n2016-现在北原理工大学教授\n"
        future = "姓名：何予清\n2026.12-现在北原理工大学教授\n"
        missing_timeline = "姓名：何予清\n2016-现在北原理工大学教授\n"
        for original in (other, future):
            self.assertIsNone(classify_academic_affiliation(
                self.doc, original, self.entity, self.run.cutoff_date,
            ))
        diagnosis = classify_academic_affiliation(
            self.doc, missing_timeline, self.entity, self.run.cutoff_date,
        )
        self.assertFalse(diagnosis.input_period_closed)

    def test_planner_sees_scoring_state_and_old_important_errors_after_trimming_observations(self):
        failure = self.observation("pub", "search_papers", status=ObsStatus.PARTIAL,
            stop_reason="OPENALEX_INSTITUTION_UNRESOLVED", per_source={
                "S03": {"status": "unknown_empty", "count": 0, "error": "机构未解析"},
                "S04": {"status": "ok", "count": 2},
            })
        claim = Claim("C-anchor", self.run.run_id, self.opp.opportunity_id, self.entity.entity_id,
                      "DIR-MENTION", Dimension.DIRECTION, "研究方向明确", "研究方向", "行 1", "D-open",
                      status=ClaimStatus.ACCEPTED, validated_anchor=1)
        claims = (claim, replace(claim, claim_id="C-bg", support=Support.BACKGROUND,
                                validated_anchor=None),
                  replace(claim, claim_id="C-pending", status=ClaimStatus.GAP,
                          reason_code="R_REVIEW_REQUIRED", validated_anchor=None))
        ctx = PlanningContext(self.run, self.opp, self.entity, "gap_check", 1,
                              observations=(self.search, failure, self.read), documents=(self.doc,),
                              claims=claims, evidence_review="我认为已经证实，但这只是一段复核意见。",
                              current_scored_claim_ids=(claim.claim_id,),
                              current_dimension_anchors={"direction": 1},
                              unread_passages=({"passage_id": "P-9"},),
                              action_feedback=({"state": "deferred"},))
        payload = pack_planning_context(ctx, ContextBudget(max_observations=1))
        self.assertEqual(payload["recent_observations"][0]["observation_id"],
                         self.read.observation_id)
        self.assertEqual(payload["source_failures"][0]["observation_stop_reason"],
                         failure.stop_reason)
        self.assertEqual(payload["affiliation_candidates"][0]["diagnostic_document_id"],
                         self.doc.document_id)
        unverified = replace(ctx, observations=(self.search,), documents=())
        self.assertNotIn("affiliation_candidates", pack_planning_context(unverified))
        self.assertEqual(payload["evidence_state"], {"scored": 1, "background": 1, "pending": 1})
        self.assertTrue(payload["known_facts"][0]["counted_in_score"])
        self.assertFalse(payload["known_facts"][1]["counted_in_score"])
        self.assertEqual(payload["unresolved_claim_states"][0]["reason_code"], "R_REVIEW_REQUIRED")
        self.assertIn("模型复核线索", payload["evidence_review"]["status"])
        self.assertEqual(payload["unread_passages"], [{"passage_id": "P-9"}])
        self.assertEqual(payload["action_feedback"], [{"state": "deferred"}])

    def test_report_uses_traced_diagnostic_and_retains_original_unit(self):
        views = {
            "entities": [self.entity], "opportunities": [self.opp], "scores": {}, "claims": [],
            "conflicts": [], "receipt": {}, "documents": {self.doc.document_id: self.doc},
            "observations": [self.search, self.read], "tasks": [],
        }

        def summary():
            return render_reader_report(run=self.run, config=CFG, views=views, kind="summary",
                                        read_affiliation_document=lambda doc_id: self.text)

        result = summary()
        self.assertIn("**任职变更**", result)
        self.assertIn("自 2016 年起在北原理工大学任职", result)
        self.assertIn(self.opp.execution_unit, result)
        self.assertIn(self.url, result)
        self.assertTrue(validate_summary_text(
            result, source_urls=[self.url], reader_format=True,
        )["ok"])
        views["documents"][self.doc.document_id] = replace(
            self.doc, url="https://other.edu.cn/profile.pdf",
        )
        rejected = summary()
        self.assertNotIn("**任职变更**", rejected)
        self.assertNotIn("**任职待核**", rejected)
        self.assertNotIn("https://other.edu.cn/profile.pdf", rejected)
