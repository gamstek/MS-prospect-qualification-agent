"""Offline review responses exercised through exact parsing, verification and scoring."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from typing import Any

from mca_harness import domain as d
from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.evidence.verifier import VerifyContext, verify_claim
from mca_harness.runtime.context import ReadingContext, build_reading_context
from mca_harness.runtime.semantic_claims import SemanticClaimProposal, parse_semantic_claims
from mca_harness.runtime.semantic_review import SemanticReview, review_high_impact
from tests.test_acceptance import CUTOFF, NOW, AcceptanceBase

LAB = "示例材料课题组"
SITE = "示例陶瓷检测基地"
PAIN = "PAIN-PARTIAL-METRIC"
AUT = "AUT-IN-USE"
ACADEMIC_PAIN = f"{LAB}在已完成的表征中对每份实验样品都由操作员多次重新定位。"
ACADEMIC_FACT = f"{LAB}在该轮表征中对每份实验样品做了重复人工定位。"
INDUSTRY_PAIN = f"{SITE}在本轮检测中由操作员对每份样品多次重新定位。"
INDUSTRY_FACT = f"{SITE}在本轮检测中对每份样品做了重复人工定位。"
AUTOMATION = f"{SITE}的实验样品到达称量台后，由预装流程直接驱动称量并将读数存档。"
AUTOMATION_FACT = f"{SITE}已在实验样品称量环节用程序执行称量和存档。"
REVIEWABLE = "WORKFLOW_EQUIVALENCE_REVIEWABLE"
SUPPORTED = "WORKFLOW_EQUIVALENCE_SUPPORTED"


class SemanticEquivalenceTests(AcceptanceBase):
    def _case(
        self, key: str, quote: str, fact: str, *, track: d.Track = d.Track.INDUSTRY,
        subject: str = SITE, original: str | None = None, citations: list[str] | None = None,
        publish_date: str = "2025-03-04", access: d.AccessLevel = d.AccessLevel.FULL_TEXT,
        attributed_study: bool = False,
    ) -> tuple[list[SemanticClaimProposal], ReadingContext, VerifyContext]:
        academic = track is d.Track.ACADEMIC
        entity, opportunity = self.add_entity(
            track=track, name=LAB if academic else SITE, unit="示例大学" if academic else SITE,
            opp_type="research_task" if academic else "site_research",
        )
        original = original or quote
        doc_type = d.DocType.FACILITY_NOTICE if academic else d.DocType.NEWS
        source_id = "S40" if academic else "S29"
        if attributed_study:
            doc_type, source_id = d.DocType.PAPER, "S39"
        document = self.add_document(
            text=original, title="示例流程记录", publisher="示例发布方",
            doc_type=doc_type, source_id=source_id, url="https://source.invalid/record",
            publish_date=publish_date, access_level=access,
        )
        items = ()
        if attributed_study:
            doi = "10.0000/fixture"
            document = replace(document, identifiers={"doi": doi})
            items = (d.ObservationItem(
                "ITEM", "示例流程研究", source_id="S03", doc_type=d.DocType.PAPER,
                identifiers={
                    "doi": doi, "matched_author_name": LAB,
                    "matched_institution": opportunity.execution_unit,
                    "author_affiliation_status": "matched",
                },
            ),)
        doc_id = document.document_id
        observation = d.ToolObservation(
            "OBS", self.run.run_id, opportunity.opportunity_id, "", "read_document",
            document_ids=(doc_id,), request_count=0, items=items,
        )
        documents, texts = {doc_id: document}, {doc_id: original}
        context = build_reading_context(
            run=self.run, opportunity=opportunity, entity=entity, observation=observation,
            documents=documents, texts=texts, claims=(), question="核对实验流程。",
        )
        spec = self.config.judgment_key(key)
        rows = [{
            "judgment_key": key, "fact": fact, "citations": citations or [quote],
            "subject": subject, "subject_citation": 1,
            "attribution": "attributed_study" if attributed_study else "explicit",
            "polarity": "affirmed", "strength": "direct", "missing_conditions": [],
        }]
        proposals, _ = parse_semantic_claims(
            {"semantic_claims": rows}, {doc_id: [{"start": 0, "text": original}]}, texts,
            {key: spec}, attributed_papers=(doc_id,) if attributed_study else (),
            rebuttal_keys=frozenset(), rejections=Counter(),
        )
        verify_ctx = VerifyContext(
            self.run.run_id, CUTOFF, self.config, self.ledger, opportunity, entity,
            documents, texts, current_observations=(observation,) if items else (),
        )
        if proposals:
            proposals[0].applicable_unit = opportunity.execution_unit
        return proposals, context, verify_ctx

    @staticmethod
    def _review(
        proposals: list[SemanticClaimProposal], context: ReadingContext, *,
        verdict: str = "supported", proof: bool = True,
    ) -> SemanticReview:
        def callback(_system: str, body: str) -> dict[str, Any]:
            candidate, = json.loads(body)["candidates"]
            assessment = candidate["reader_assessment"]
            # Echo the fixture's bound assessment only. The real callback is never invoked.
            kind = "observed_workload" if candidate["judgment_key"].startswith("PAIN-") else (
                "observed_automation"
            )
            result = {
                "candidate_id": candidate["candidate_id"], "verdict": verdict,
                "assessment": {
                    **{key: assessment[key] for key in ("attribution", "polarity", "strength")},
                    "citation_numbers": [item["number"] for item in candidate["citations"]],
                },
            }
            if proof:
                result["workflow_equivalence"] = kind
            return {"reviews": [result]}

        return review_high_impact(proposals, context, model=callback)

    def _score(self, ctx: VerifyContext, decision: d.ClaimDecision) -> int | None:
        return evaluate_opportunity(
            ctx.opportunity, [decision.claim], ctx.documents, self.config, now=NOW,
            entity=ctx.entity,
        ).dimensions[decision.claim.dimension.value].anchor

    def test_same_opportunity_semantic_proof_can_pass_wording_checks_and_score(self) -> None:
        cases = (
            (d.Track.ACADEMIC, LAB, PAIN, ACADEMIC_PAIN, ACADEMIC_FACT, 2),
            (d.Track.INDUSTRY, SITE, PAIN, INDUSTRY_PAIN, INDUSTRY_FACT, 2),
            (d.Track.INDUSTRY, SITE, AUT, AUTOMATION, AUTOMATION_FACT, 3),
        )
        for track, subject, key, quote, fact, anchor in cases:
            with self.subTest(track=track, key=key):
                proposals, reading, ctx = self._case(key, quote, fact, track=track, subject=subject)
                proposal, = proposals
                incomplete = self._review(proposals, reading, proof=False)
                before = verify_claim(
                    proposal, replace(ctx, scoring_reviews=incomplete.scoring_reviews),
                )
                self.assertIn(REVIEWABLE, before.reasons)
                self.assertIsNone(self._score(ctx, before))
                self.assertFalse(self._review(proposals, reading, verdict="not_stated").proposals)
                self.assertFalse(review_high_impact(proposals, reading).proposals)

                review = self._review(proposals, reading)
                verified = replace(ctx, scoring_reviews=review.scoring_reviews)
                after = verify_claim(review.proposals[0], verified)
                self.assertIn(SUPPORTED, after.reasons)
                self.assertEqual(after.claim.validated_anchor, anchor)
                self.assertEqual(self._score(ctx, after), anchor)
                self.assertEqual((after.claim.fact, after.claim.quote), (fact, quote))
                self.assertNotIn("workflow_review_scope", review.scoring_reviews[0].to_dict())

                other = replace(ctx.opportunity, opportunity_id="O-OTHER-SAME-UNIT")
                mismatch = verify_claim(proposal, replace(verified, opportunity=other))
                self.assertIsNone(mismatch.claim.validated_anchor)

    def test_hard_boundaries_survive_even_an_overconfident_review_callback(self) -> None:
        cases = (
            ("negated", AUTOMATION.replace("由预装流程", "尚未由预装流程"),
             AUTOMATION_FACT, {}),
            ("future", AUTOMATION.replace("由预装流程", "计划由预装流程"),
             AUTOMATION_FACT, {}),
            ("other actor", AUTOMATION.replace(SITE, "另一示例检测基地"), AUTOMATION_FACT,
             {"subject": "另一示例检测基地"}),
            ("outsourced", AUTOMATION.replace("由预装流程", "委托外协单位以预装流程"),
             AUTOMATION_FACT, {}),
            ("production", AUTOMATION.replace("实验样品", "产线产品"), AUTOMATION_FACT, {}),
            ("future publication", AUTOMATION, AUTOMATION_FACT, {"publish_date": "2028-01-01"}),
            ("future event", AUTOMATION.replace("的实验样品", "在2028年1月1日的实验样品"),
             AUTOMATION_FACT.replace("已在", "已在2028年1月1日的"), {}),
            ("changed quantity", AUTOMATION.replace("读数", "5次读数"),
             AUTOMATION_FACT + "共6次。", {}),
            ("changed unit", AUTOMATION.replace("读数", "5克读数"),
             AUTOMATION_FACT + "重量为5吨。", {}),
            ("unknown unit", AUTOMATION.replace("实验样品", "5桶实验样品"),
             AUTOMATION_FACT.replace("实验样品", "5槽实验样品"), {}),
            ("combined", AUTOMATION, AUTOMATION_FACT, {
                "original": AUTOMATION + "测试记录另有一条样品处理信息。",
                "citations": [AUTOMATION, "测试记录另有一条样品处理信息。"],
            }),
            ("access", AUTOMATION, AUTOMATION_FACT, {"access": d.AccessLevel.ABSTRACT}),
        )
        for name, quote, fact, options in cases:
            with self.subTest(name=name):
                proposals, reading, ctx = self._case(AUT, quote, fact, **options)
                review = self._review(proposals, reading)
                proposal, = review.proposals
                denied = verify_claim(
                    proposal, replace(ctx, scoring_reviews=review.scoring_reviews),
                )
                self.assertNotIn(REVIEWABLE, denied.reasons)
                self.assertNotIn(SUPPORTED, denied.reasons)
                self.assertIsNone(self._score(ctx, denied))

    def test_truncated_and_ambiguous_quotes_do_not_supply_equivalence(self) -> None:
        cropped = AUTOMATION.removesuffix("。")
        proposals, _, _ = self._case(
            AUT, cropped, AUTOMATION_FACT, original=cropped + "，但这只是一项待核方案。",
        )
        self.assertFalse(proposals)
        proposals, _, _ = self._case(
            AUT, AUTOMATION, AUTOMATION_FACT, original=AUTOMATION * 2,
        )
        self.assertFalse(proposals)

    def test_pain_context_does_not_supply_a_recheck_or_score(self) -> None:
        cases = (
            (d.Track.ACADEMIC, LAB, f"{LAB}尚未对实验样品反复调整位置。", ACADEMIC_FACT),
            (d.Track.ACADEMIC, LAB, f"{LAB}计划对实验样品反复调整位置。", ACADEMIC_FACT),
            (d.Track.INDUSTRY, SITE, f"{SITE}的生产线由操作员反复定位工件。",
             INDUSTRY_FACT),
        )
        for track, subject, quote, fact in cases:
            with self.subTest(quote=quote):
                proposals, reading, ctx = self._case(
                    PAIN, quote, fact, track=track, subject=subject,
                )
                review = self._review(proposals, reading)
                proposal, = review.proposals
                decision = verify_claim(
                    proposal, replace(ctx, scoring_reviews=review.scoring_reviews),
                )
                self.assertNotIn(REVIEWABLE, decision.reasons)
                self.assertIsNone(self._score(ctx, decision))

    def test_paper_automation_equivalence_stays_at_study_level(self) -> None:
        quote = "试样放入量测台后，控制器按固定序列驱动加热并保存读数。"
        fact = "该研究在试样测量环节用程序控制加热和读数存档。"
        proposals, reading, ctx = self._case(
            "AUT-MENTION", quote, fact, track=d.Track.ACADEMIC, attributed_study=True,
        )
        review = self._review(proposals, reading)
        proposal, = review.proposals
        verified = replace(ctx, scoring_reviews=review.scoring_reviews)
        accepted = verify_claim(proposal, verified)
        self.assertIn(SUPPORTED, accepted.reasons)
        self.assertEqual(self._score(ctx, accepted), 1)
        self.assertIsNone(self._score(ctx, verify_claim(
            proposal, replace(verified, current_observations=()),
        )))
