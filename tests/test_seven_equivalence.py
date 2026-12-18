"""Seven independent evidence paths with real verification and simulated model replies."""

import json
from dataclasses import replace
from typing import Any

from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.domain import Dimension
from mca_harness.evidence.verifier import verify_claim
from mca_harness.reporting.reader import render_reader_report
from mca_harness.runtime.semantic_claims import AXIS_CHECKS
from mca_harness.runtime.semantic_review import review_high_impact
from tests import test_semantic_equivalence as fixture
from tests.test_acceptance import NOW, AcceptanceBase
from tests.test_semantic_equivalence import SITE

CASES = [
    ("DIR-PARTIAL", "以显微镜观察陶瓷样品的晶界形貌", "开展陶瓷样品的显微表征"),
    (
        "PAIN-PARTIAL-METRIC",
        "在本轮检测中由操作员对每份样品多次重新定位",
        "在本轮检测中对每份样品做了重复人工定位",
    ),
    ("PUR-PROJECT-FUND", "已获拨样品检测设备更新项目款48万元", "已获批样品检测设备项目经费48万元"),
    (
        "AUT-IN-USE",
        "的实验样品到达称量台后，由预装流程直接驱动称量并将读数存档",
        "已在实验样品称量环节用程序执行称量和存档",
    ),
    ("WIL-PARTIAL", "已启动样品检测室的扩容工作", "已启动样品检测室改造"),
    (
        "INT-PARTIAL",
        "的检测仪器已将样品结果逐条写入实验室数据库",
        "已对接实验室数据库传输样品检测结果",
    ),
    ("COM-PARTIAL", "的样品检测记录只允许获授权的操作员调阅", "对样品检测记录实施访问权限管理"),
]


def confirm(_system: str, body: str) -> dict[str, Any]:
    """Confirm the criterion only for the supplied exact citation."""
    (candidate,) = json.loads(body)["candidates"]
    assessment = candidate["reader_assessment"]
    assert candidate["axis_check"] in AXIS_CHECKS.values()
    return {
        "reviews": [
            {
                "candidate_id": candidate["candidate_id"],
                "verdict": "supported",
                "workflow_equivalence": candidate["workflow_equivalence_check"],
                "assessment": {
                    **{k: assessment[k] for k in ("attribution", "strength", "polarity")},
                    "citation_numbers": [1],
                },
            }
        ]
    }


class SevenAxisTests(AcceptanceBase):
    _case = fixture.SemanticEquivalenceTests._case
    _score = fixture.SemanticEquivalenceTests._score

    def test_scoped_semantic_scores_and_markdown(self) -> None:
        tested = set()
        for key, quote, fact in CASES:
            with self.subTest(key=key):
                ps, reading, ctx = self._case(key, SITE + quote + "。", SITE + fact + "。")
                reviewed = review_high_impact(ps, reading, model=confirm)
                (proof,) = reviewed.scoring_reviews
                self.assertNotIn("axis_review_scope", proof.to_dict())
                self.assertIsNone(verify_claim(ps[0], ctx).claim.validated_anchor)
                other = replace(ctx.opportunity, opportunity_id="another")
                bound = replace(ctx, scoring_reviews=(proof,))
                wrong = verify_claim(ps[0], replace(bound, opportunity=other))
                self.assertIsNone(wrong.claim.validated_anchor)
                decision = verify_claim(reviewed.proposals[0], bound)
                claim = decision.claim
                tested.add(claim.dimension)
                self.assertIn("AXIS_SEMANTIC_REVIEWED", decision.reasons)
                self.assertEqual(
                    self._score(ctx, decision), self.config.judgment_key(key).base_anchor
                )
                score = evaluate_opportunity(
                    ctx.opportunity, [claim], ctx.documents, self.config, now=NOW, entity=ctx.entity
                )
                views = dict(
                    entities=[ctx.entity],
                    opportunities=[ctx.opportunity],
                    scores={claim.opportunity_id: score},
                    documents=ctx.documents,
                    observations=[reading.observation],
                    receipt={},
                    tasks=[],
                    claims=[claim],
                    conflicts=[],
                    gaps=[],
                )
                for kind in ("summary", "report"):
                    md = render_reader_report(
                        run=self.run,
                        config=self.config,
                        views=views,
                        kind=kind,
                        traceable={claim.claim_id},
                    )
                    self.assertIn("七维语义判断", md)
                    self.assertIn("评分已引用", md)
                    if kind == "report":
                        self.assertIn(quote, md)
                        self.assertIn(AXIS_CHECKS[claim.dimension], md)
        self.assertEqual(tested, set(Dimension))

    def test_wording_never_replaces_amount_or_actual_use(self) -> None:
        for i, old, new in [(2, "48万元", "48元"), (2, "已获拨", "拟申请"), (5, "已将", "尚未将")]:
            key, quote, fact = CASES[i]
            ps, reading, ctx = self._case(
                key, SITE + quote.replace(old, new) + "。", SITE + fact + "。"
            )
            review = review_high_impact(ps, reading, model=confirm)
            result = verify_claim(ps[0], replace(ctx, scoring_reviews=review.scoring_reviews))
            self.assertIsNone(result.claim.validated_anchor)

    def test_all_positive_rubric_keys_and_incomplete_conditions(self) -> None:
        from mca_harness.runtime.semantic_claims import workflow_equivalence_kind

        for key, spec in self.config.rubric.judgment_keys.items():
            if not spec.base_anchor:
                continue
            with self.subTest(key=key):
                quote = SITE + "提供了样品检测的原始记录。"
                proposals, _, _ = self._case(key, quote, quote)
                (proposal,) = proposals
                self.assertEqual(proposal.assessment.scoring_axis, Dimension(spec.dimension))
                self.assertTrue(workflow_equivalence_kind(proposal, quote))
                partial = replace(proposal.assessment, missing_conditions=("缺少独立原件",))
                self.assertFalse(
                    workflow_equivalence_kind(replace(proposal, assessment=partial), quote)
                )

    def test_lost_negation_is_disclosed_instead_of_scored(self) -> None:
        key, quote, fact = CASES[4]
        ps, reading, ctx = self._case(
            key, SITE + quote.replace("已启动", "尚未启动") + "。", SITE + fact + "。"
        )
        reply = review_high_impact(ps, reading, model=confirm)
        decision = verify_claim(ps[0], replace(ctx, scoring_reviews=reply.scoring_reviews))
        self.assertIn("AXIS_SEMANTIC_CONFLICT", decision.reasons)
        self.assertIsNone(decision.claim.validated_anchor)
        views = dict(
            entities=[ctx.entity],
            opportunities=[ctx.opportunity],
            scores={},
            documents=ctx.documents,
            observations=[reading.observation],
            receipt={},
            tasks=[],
            claims=[decision.claim],
            conflicts=[],
            gaps=[],
        )
        md = render_reader_report(run=self.run, config=self.config, views=views, traceable=set())
        self.assertIn("待人工判断，未计分", md)
        self.assertIn("尚未启动", md)
        self.assertIn("原文含否定或中止条件", md)

    def test_other_axis_reply_is_not_proof(self) -> None:
        key, quote, fact = CASES[6]
        ps, reading, _ = self._case(key, SITE + quote + "。", SITE + fact + "。")

        def wrong(system: str, body: str) -> dict[str, Any]:
            result = confirm(system, body)
            result["reviews"][0]["workflow_equivalence"] = "direction"
            return result

        self.assertFalse(review_high_impact(ps, reading, model=wrong).scoring_reviews)
