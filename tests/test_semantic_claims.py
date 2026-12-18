"""Fixed-response checks for structured claims through the ordinary reader and verifier."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from mca_harness import domain as d
from mca_harness.runtime.context import ReadingContext, build_reading_context
from mca_harness.runtime.context_budget import ContextBudget
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.semantic_review import review_high_impact
from tests.test_acceptance import NOW, AcceptanceBase

_UNIT = "示例陶瓷有限公司"
_SUBJECT = f"{_UNIT}的检测中心"
_SUBJECT_QUOTE = f"{_SUBJECT}承担示例陶瓷试制项目的表征任务。"
_LIMS = f"{_SUBJECT}已启用LIMS记录陶瓷试样的检测结果。"
_MANUAL = "该中心逐件手动装样，并逐次记录三批陶瓷试样的衍射结果。"


def _row(key: str, quote: str, **changes: Any) -> dict[str, Any]:
    return {
        "judgment_key": key, "fact": quote, "citations": [quote],
        "subject": _SUBJECT, "subject_citation": 1, "attribution": "explicit",
        "polarity": "affirmed", "strength": "direct", "missing_conditions": [],
        **changes,
    }


def _review_reply(payload: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for item in payload["candidates"]:
        row = {"candidate_id": item["candidate_id"], "verdict": "supported"}
        if item["judgment_key"] == "PAIN-BOTTLENECK":
            row["verdict"] = "not_stated"
        if assessment := item.get("reader_assessment"):
            row["assessment"] = {
                name: assessment[name] for name in ("attribution", "polarity", "strength")
            }
            row["assessment"]["citation_numbers"] = [cite["number"] for cite in item["citations"]]
        rows.append(row)
    return {"reviews": rows}


class SemanticClaimTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.opp = self.add_entity(
            track=d.Track.INDUSTRY, name=_UNIT, unit=_UNIT, project_ref="示例陶瓷试制项目",
        )
        self.planner = ReActPlanner(
            self.config, LlmConfig("https://model.invalid", "", "fixture"),
            budget=ContextBudget(max_chars=9000, max_document_chars=550),
        )
        self.addCleanup(self.planner.close)

    def _context(self, text: str) -> ReadingContext:
        doc = self.add_document(
            text=text, title=f"{_UNIT}示例陶瓷试制项目记录", publisher=_UNIT,
            doc_type=d.DocType.PROJECT_RECORD, source_id="S29", url="https://source.invalid/record",
        )
        observation = d.ToolObservation(
            "OBS", self.run.run_id, self.opp.opportunity_id, "", "read_document",
            document_ids=(doc.document_id,), request_count=0,
        )
        return build_reading_context(
            run=self.run, opportunity=self.opp, entity=self.entity, observation=observation,
            documents={doc.document_id: doc}, texts={doc.document_id: text}, claims=(),
            question="核对检测中心的操作、项目经费及数字化系统。"
        )

    def _inspect(self, ctx: ReadingContext, rows: list[dict], **legacy: Any) -> Any:
        response = {"semantic_claims": rows, **legacy}
        with patch.object(self.planner, "_chat_claims", return_value=response) as call:
            result = self.planner.inspect_document(ctx, allow_additional_read=False)
        call.assert_called_once()
        return result

    def test_fixed_response_and_budget_recover_lims_fact_through_verifier(self) -> None:
        ctx = self._context(_LIMS)
        document_id = next(iter(ctx.documents))
        reply = {
            "claims": [{
                "judgment_key": "PAIN-BOTTLENECK", "document_id": document_id,
                "fact": _LIMS, "quote": _LIMS,
            }],
            "semantic_claims": [
                _row("PAIN-BOTTLENECK", _LIMS, strength="partial", missing_conditions=["积压记录"]),
                _row("AUT-IN-USE", _LIMS, proposed_anchor=5, fact_class="automation.traceable"),
            ],
        }
        requests = []

        async def offline_post(
            _client: Any, url: str, payload: dict[str, Any], **kwargs: Any,
        ) -> SimpleNamespace:
            self.assertEqual(url, "https://model.invalid/chat/completions")
            self.assertNotIn("Authorization", kwargs["headers"])
            request = json.loads(payload["messages"][1]["content"])
            requests.append((request, payload["max_tokens"]))
            response = _review_reply(request) if "candidates" in request else reply
            body = {"choices": [{"message": {"content": json.dumps(response, ensure_ascii=False)}}]}
            return SimpleNamespace(json=lambda: body, headers={})

        runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=Mock(spec=[]), planner=self.planner,
            clock=lambda: NOW,
        )
        runner._install_model_budget_hook(self.run.run_id, self.opp.opportunity_id)
        execution = SimpleNamespace(
            observation=ctx.observation, documents=tuple(ctx.documents.values()), texts=ctx.texts,
        )
        original_parser = self.planner._read_semantic_candidates

        def legacy_parser(
            output: dict, reading: ReadingContext, excerpts: dict, rejected: Any, **kwargs: Any,
        ) -> list[d.ClaimProposal]:
            return original_parser(
                {"claims": output["claims"]}, reading, excerpts, rejected, **kwargs,
            )

        with patch("mca_harness.runtime.planner.AsyncHttpClient.post_json", new=offline_post):
            with patch.object(self.planner, "_read_semantic_candidates", side_effect=legacy_parser):
                baseline, _ = runner._read_original(ctx, allow_additional=False, now=NOW)
                before = runner._review_reading_proposals(ctx, baseline, now=NOW)
            proposals, _ = runner._read_original(ctx, allow_additional=False, now=NOW)
            after = runner._review_reading_proposals(ctx, proposals, now=NOW)
            verified = runner._claims_for_execution(
                self.run, self.opp, self.entity, execution, now=NOW, proposals=after.proposals,
                experiment_reviews=after.experiment_reviews, scoring_reviews=after.scoring_reviews,
            )
        self.assertEqual(len(requests), 4)
        self.assertEqual(requests[0], requests[2])
        self.assertEqual(requests[1][1], requests[3][1])
        self.assertEqual(self.ledger.budget_used(self.run.run_id, self.opp.opportunity_id), {
            "model_calls": 4,
        })
        self.assertFalse(before.proposals)
        self.assertEqual([p.judgment_key for p in after.scoring_reviews], ["AUT-IN-USE"])
        proposal, = after.proposals
        self.assertEqual((proposal.quote, proposal.locator), (_LIMS, "正文字符 1"))
        self.assertIsNone(proposal.proposed_anchor)
        restored = d.ClaimProposal.from_dict(proposal.to_dict())
        self.assertEqual(restored.fact_class, proposal.fact_class)
        accepted = [item.claim for item in verified if item.accepted and item.claim is not None]
        self.assertTrue(
            any(c.judgment_key == "AUT-IN-USE" and c.validated_anchor == 3 for c in accepted),
            verified,
        )

    def test_manual_loading_keeps_weak_fact_and_requires_independent_coreference(self) -> None:
        ctx = self._context(_SUBJECT_QUOTE + _MANUAL)
        row = _row(
            "PAIN-RULE-ONLY", _MANUAL, attribution="coreference", subject_citation=2,
            citations=[_MANUAL, _SUBJECT_QUOTE],
            fact=f"{_SUBJECT}逐件手动装样。",
        )
        result = self._inspect(ctx, [row])
        proposal, = result.claims
        self.assertEqual([cite.quote for cite in proposal.citations], [_MANUAL, _SUBJECT_QUOTE])
        reversed_order = self._inspect(self._context(_MANUAL + _SUBJECT_QUOTE), [row])
        self.assertFalse(reversed_order.claims)
        self.assertFalse(review_high_impact(result.claims, ctx).proposals)

        def incomplete(_system: str, encoded: str) -> dict:
            answer = _review_reply(json.loads(encoded))
            answer["reviews"][0]["assessment"]["citation_numbers"] = [1]
            return answer

        self.assertFalse(review_high_impact(result.claims, ctx, model=incomplete).proposals)
        review = review_high_impact(
            result.claims, ctx, model=lambda _, encoded: _review_reply(json.loads(encoded)),
        )
        self.assertEqual(review.proposals, (proposal,))
        self.assertEqual(review.scoring_reviews, (proposal,))

    def test_funding_wording_keeps_same_low_candidate_and_gap_in_scoped_review(self) -> None:
        for term in ("设备购置费", "设备购置经费"):
            with self.subTest(term=term):
                quote = f"{_SUBJECT}的示例陶瓷试制项目获批预算，{term}为35万元。"
                ctx = replace(
                    self._context(quote), review_card=self.config.cards["Q27"],
                    review_judgment_keys=("PUR-PROJECT-FUND", "PUR-SPECIAL"),
                )
                reply = {"semantic_claims": [
                    _row("PUR-SPECIAL", quote, missing_conditions=["拨款时间和归口"]),
                    _row("PUR-PROJECT-FUND", quote),
                    _row("AUT-IN-USE", quote),
                ]}
                with patch.object(self.planner, "_chat_claims", return_value=reply) as call:
                    result = self.planner.review_evidence(ctx)
                call.assert_called_once()
                self.assertEqual(dict(result.claim_rejections), {
                    "semantic_strength_exceeds_conditions": 1, "semantic_unauthorized_judgment": 1,
                })
                self.assertEqual(
                    [p.support for p in result.claims], [d.Support.SUPPORT, d.Support.BACKGROUND],
                )
                review = review_high_impact(
                    result.claims, ctx, model=lambda _, encoded: _review_reply(json.loads(encoded)),
                )
                self.assertEqual(
                    [p.judgment_key for p in review.scoring_reviews], ["PUR-PROJECT-FUND"],
                )
                self.assertEqual(review.decisions[1]["missing_conditions"], "拨款时间和归口")
                self.assertEqual(review.proposals[1].quote, quote)

    def test_conflict_blocks_legacy_duplicate_and_original_cropping_blocks_negation(self) -> None:
        negative = f"{_SUBJECT}尚未启用LIMS，启用时间待核。"
        ctx = self._context(_LIMS + negative)
        doc_id = next(iter(ctx.documents))
        result = self._inspect(
            ctx,
            [
                _row("AUT-IN-USE", _LIMS),
                _row("AUT-IN-USE", _LIMS + negative),
                _row("AUT-IN-USE", negative, citations=[negative, _LIMS], polarity="conflict"),
                _row("AUT-IN-USE", "启用LIMS，启用时间待核。"),
                _row("AUT-MANUAL", negative, polarity="unknown"),
            ],
            claims=[{"judgment_key": "AUT-IN-USE", "document_id": doc_id,
                     "fact": _LIMS, "quote": _LIMS}],
        )
        self.assertFalse(result.claims)
        self.assertEqual(dict(result.claim_rejections), {
            "semantic_polarity_or_subject_unresolved": 2,
            "semantic_quote_not_visible_or_complete": 1,
            "semantic_conflict": 2, "legacy_quote_already_assessed": 1,
        })

    def test_single_newline_cannot_hide_a_condition_or_a_negation(self) -> None:
        for prefix in ("下列说法不属实", "尚未核实", "【设想】"):
            with self.subTest(prefix):
                ctx = self._context(prefix + "\n" + _LIMS)
                result = self._inspect(ctx, [_row("AUT-IN-USE", _LIMS)])
                self.assertFalse(result.claims)
                self.assertEqual(dict(result.claim_rejections), {
                    "semantic_quote_not_visible_or_complete": 1,
                })

    def test_excludes_unshown_sentences_and_reviewer_rejects_wrong_scope(self) -> None:
        foreign = "另一家公司检测中心已启用LIMS记录陶瓷试样的检测结果。"
        hidden = f"{_SUBJECT}已启用ELN记录陶瓷试样的检测结果。"
        ctx = self._context(foreign + ("普通档案目录。" * 140) + hidden)
        self.planner.context_budget = replace(self.planner.context_budget, max_document_chars=100)
        reply = {"semantic_claims": [
            _row("AUT-IN-USE", foreign, subject="另一家公司检测中心"),
            _row("AUT-IN-USE", hidden),
        ]}
        with patch.object(self.planner, "_chat_claims", return_value=reply):
            proposals = self.planner.propose_claims(ctx)
        self.assertEqual([p.quote for p in proposals], [foreign])

        def other_subject(_system: str, encoded: str) -> dict:
            self.assertNotIn(hidden, encoded)
            return {"reviews": [{"candidate_id": "C1", "verdict": "not_stated"}]}

        review = review_high_impact(proposals, ctx, model=other_subject)
        self.assertFalse(review.proposals)

    def test_registry_supplies_dimension_and_class_for_all_seven_dimensions(self) -> None:
        examples = [
            ("DIR-PARTIAL", "开展了多孔陶瓷的显微结构表征。"),
            ("PAIN-RULE-ONLY", "在衍射测量前逐件手工装样。"),
            ("PUR-PROJECT-FUND", "有获批的陶瓷表征研发经费。"),
            ("WIL-PARTIAL", "提出改造试样流转环节的计划。"),
            ("AUT-MENTION", "在检测文件中列出实验室信息管理系统。"),
            ("INT-PARTIAL", "披露了陶瓷压片的规格和上样方式。"),
            ("COM-PARTIAL", "要求检测记录仅能在内网留存。"),
        ]
        quotes = [f"{_SUBJECT}{phrase}" for _, phrase in examples]
        rows = [
            _row(key, quote, dimension="compliance", proposed_anchor=5, fact_class="invented")
            for (key, _), quote in zip(examples, quotes, strict=True)
        ]
        result = self._inspect(self._context("".join(quotes)), rows)
        self.assertEqual({p.dimension for p in result.claims}, set(d.Dimension))
        for proposal in result.claims:
            with self.subTest(key=proposal.judgment_key):
                spec = self.config.judgment_key(proposal.judgment_key)
                self.assertEqual(proposal.fact_class, spec.fact_class)
                self.assertIsNone(proposal.proposed_anchor)

    def test_only_explicit_rebuttal_can_become_zero_anchor_candidate(self) -> None:
        inactive = f"{_SUBJECT}尚未启用LIMS。"
        manual = f"{_SUBJECT}的检测流程全部手工完成，并且没有数字记录。"
        ctx = self._context(inactive + manual)
        rows = [
            _row("AUT-IN-USE", inactive, polarity="negated"),
            _row("AUT-MANUAL", inactive, polarity="unknown"),
            _row("AUT-MANUAL", manual, polarity="negated"),
        ]
        result = self._inspect(ctx, rows)
        self.assertEqual([(p.quote, p.support) for p in result.claims], [
            (manual, d.Support.REBUTTAL),
        ])

        def conflicting_review(_system: str, encoded: str) -> dict:
            response = _review_reply(json.loads(encoded))
            response["reviews"][0]["assessment"]["polarity"] = "conflict"
            return response

        self.assertFalse(review_high_impact(result.claims, ctx, model=conflicting_review).proposals)
