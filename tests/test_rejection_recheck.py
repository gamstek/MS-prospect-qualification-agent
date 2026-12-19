"""Exercise the bounded original reread and independent verifier with simulated replies."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from unittest.mock import Mock, patch

from mca_harness import domain as d
from mca_harness.events import EventType
from mca_harness.evidence.verifier import verify_claim
from mca_harness.runtime.candidate_review import POOL
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.verification_recovery import RECHECK_KIND, rejection_kind
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import ExecutionResult
from tests import test_semantic_equivalence as examples
from tests.test_acceptance import NOW, AcceptanceBase


class RejectionRecheckTests(AcceptanceBase):
    _case = examples.SemanticEquivalenceTests._case

    def setUp(self) -> None:
        super().setUp()
        guard = patch("socket.socket.connect", side_effect=AssertionError("unexpected network"))
        guard.start()
        self.addCleanup(guard.stop)
        self.planner = ReActPlanner(self.config, LlmConfig("https://model.invalid", "", "fixture"))
        self.planner.prepare_async = Mock()
        self.addCleanup(self.planner.close)
        self.runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=Mock(spec=[]),
            planner=self.planner, clock=lambda: NOW,
        )
        self.sent: list[str] = []

    def _install_model(
        self, oid: str, *, verdict: str = "supported", repeat_reader_transport: bool = False,
        quote: str = examples.AUTOMATION, fact: str = examples.AUTOMATION_FACT,
    ) -> None:
        self.runner._install_model_budget_hook(self.run.run_id, oid)

        def reply(_system: str, body: str) -> dict[str, Any]:
            self.planner._model_call_hook()
            payload = json.loads(body)
            if "verification_feedback" in payload:
                self.sent.append("reader")
                self.assertIn(quote, json.dumps(payload, ensure_ascii=False))
                if repeat_reader_transport:
                    self.planner._model_call_hook()
                return {"semantic_claims": [{
                    "judgment_key": examples.AUT, "fact": fact,
                    "citations": [quote], "subject": examples.SITE, "subject_citation": 1,
                    "attribution": "explicit", "polarity": "affirmed", "strength": "direct",
                    "missing_conditions": [],
                }]}
            self.sent.append("semantic")
            candidate, = payload["candidates"]
            self.assertEqual(candidate["citations"][0]["quote"], quote)
            return {"reviews": [{
                "candidate_id": candidate["candidate_id"], "verdict": verdict,
                "assessment": {
                    "attribution": "explicit", "polarity": "affirmed", "strength": "direct",
                    "citation_numbers": [1],
                },
                "workflow_equivalence": "observed_automation",
            }]}

        self.planner._chat = Mock(side_effect=reply)

    def _receipts(self, oid: str) -> list[dict]:
        return [
            event["payload"] for event in self.ledger.list_events(
                self.run.run_id, opportunity_id=oid, event_type=EventType.SEMANTIC_REVIEW.value,
            ) if event["payload"].get("kind") == RECHECK_KIND
        ]

    def _wording_case(self) -> tuple:
        proposals, reading, ctx = self._case(
            examples.AUT, examples.AUTOMATION, examples.AUTOMATION_FACT,
        )
        before = verify_claim(proposals[0], ctx, now=NOW)
        self.assertIn(examples.REVIEWABLE, before.reasons)
        return proposals, reading, ctx, before

    def test_execution_uses_original_and_fresh_independent_receipt_offline(self) -> None:
        proposals, reading, ctx, before = self._wording_case()
        oid = ctx.opportunity.opportunity_id
        self._install_model(oid)
        verified = replace(
            reading, observation=replace(reading.observation, task_id="T-ORIGINAL"),
        )
        self.ledger.add_task(d.QueryTask(
            "T-ORIGINAL", self.run.run_id, oid, "READ", "示例", "read_document",
            idempotency_key="fixture-candidate",
            params={"candidate_review": {"candidate_id": "C-FIXTURE", "observation_id": "OBS-S"}},
        ))
        self.ledger.record_observation(d.ToolObservation(
            "OBS-S", self.run.run_id, oid, "T-SEARCH", "search_records",
            actual_params={POOL: [{
                "id": "C-FIXTURE", "review_basis": "technical_paraphrase",
                "url": "https://source.invalid/record",
            }]},
        ))
        execution = ExecutionResult(verified.observation, tuple(ctx.documents.values()), ctx.texts)
        baseline_review = examples.SemanticEquivalenceTests._review(proposals, reading, proof=False)
        review_method = self.runner._review_reading_proposals

        def review(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("rejection_recheck"):
                return review_method(*args, **kwargs)
            return baseline_review

        read_method = self.runner._read_original

        def read(*args: Any, **kwargs: Any) -> Any:
            return read_method(*args, **kwargs) if kwargs.get("review") else (proposals, {})

        with (
            patch.object(self.runner, "_reading_context_for_execution", return_value=verified),
            patch.object(self.runner, "_read_original", side_effect=read),
            patch.object(self.runner, "_review_reading_proposals", side_effect=review),
        ):
            batch, = self.runner._claims_for_executions(
                self.run, ctx.opportunity, ctx.entity, [execution], now=NOW,
            )
        recovered, = batch
        self.assertIsNone(before.claim.validated_anchor)
        self.assertEqual(recovered.claim.validated_anchor, 3)
        self.assertEqual(recovered.claim.quote, before.claim.quote)
        persisted = self.runner._persist_execution(
            execution, batch, self.run, ctx.opportunity, 1, now=NOW,
        )
        self.assertEqual([claim.claim_id for claim in persisted], [recovered.claim.claim_id])
        score, _, _ = self.evaluate(ctx.entity, ctx.opportunity)
        self.assertEqual(score.dimensions[d.Dimension.AUTOMATION.value].anchor, 3)
        receipts = self.ledger.list_events(
            self.run.run_id, opportunity_id=oid, event_type=EventType.CLAIMS_VERIFIED.value,
        )
        self.assertEqual(receipts[-1]["payload"]["rejection_counts"], {})
        self.runner._recheck_rejection(verified, proposals, [before], now=NOW)
        started, terminal = self._receipts(oid)
        self.assertEqual((started["outcome"], terminal["outcome"]), ("started", "verified"))
        self.assertEqual(terminal["category"], "wording_mismatch")
        self.assertEqual(terminal["prior_claim_id"], terminal["recovered_claim_id"])
        self.assertEqual((terminal["reader_requests"], terminal["semantic_requests"]), (1, 1))
        self.assertTrue(terminal["candidate_review_origin"])
        self.assertEqual(terminal["admission_basis"], "technical_paraphrase")
        self.assertNotIn(examples.SITE, json.dumps(terminal, ensure_ascii=False))
        self.assertEqual(self.sent, ["reader", "semantic"])

    def test_missing_scope_requires_contiguous_context_in_the_same_original(self) -> None:
        base = f"{examples.SITE}已启用LIMS记录陶瓷试样的检测结果"
        quote = f"{base}，本轮实验结果已存档。"
        proposals, reading, ctx = self._case(examples.AUT, quote, quote)
        short = replace(proposals[0], quote=base, claim_scope="unknown")
        before = verify_claim(short, ctx, now=NOW)
        self.assertEqual(rejection_kind(before), "missing_context")
        oid = ctx.opportunity.opportunity_id
        self._install_model(oid, quote=quote, fact=quote)
        batch = [before]
        self.runner._recheck_rejection(reading, [short], batch, now=NOW)
        self.assertEqual(self.sent, ["reader", "semantic"])
        self.assertIsNone(batch[0].claim.validated_anchor)
        self.assertEqual(batch[1].claim.validated_anchor, 3)
        self.assertEqual(batch[1].claim.quote, quote)
        self.assertEqual(self._receipts(oid)[-1]["category"], "missing_context")

    def test_transport_failure_and_veto_preserve_pending_and_do_not_repeat(self) -> None:
        for repeat, outcome, sent in (
            (True, "unavailable", ["reader"]),
            (False, "independent_review_unconfirmed", ["reader", "semantic"]),
        ):
            with self.subTest(outcome=outcome):
                proposals, reading, ctx, before = self._wording_case()
                oid = ctx.opportunity.opportunity_id
                self.sent.clear()
                self._install_model(oid, verdict="contradicted", repeat_reader_transport=repeat)
                batch = [before]
                self.runner._recheck_rejection(reading, proposals, batch, now=NOW)
                self.runner._recheck_rejection(reading, proposals, batch, now=NOW)
                self.assertEqual(batch, [before])
                self.assertEqual(self._receipts(oid)[-1]["outcome"], outcome)
                self.assertEqual(self.sent, sent)
                self.assertEqual(
                    self.ledger.budget_used(self.run.run_id, oid)["model_calls"], len(sent),
                )

    def test_budget_and_hard_rejections_do_not_call_model(self) -> None:
        proposals, reading, ctx, before = self._wording_case()
        oid = ctx.opportunity.opportunity_id
        self._install_model(oid)
        limit = self.runner.enforcer.model_calls_per_opportunity
        self.ledger.add_budget(
            self.run.run_id, oid, "model_calls", limit - 1,
        )
        self.runner._recheck_rejection(reading, proposals, [before], now=NOW)
        self.runner._recheck_rejection(reading, proposals, [before], now=NOW)
        self.assertEqual([x["outcome"] for x in self._receipts(oid)], ["budget_exhausted"])

        proposals, reading, ctx, _ = self._wording_case()
        oid = ctx.opportunity.opportunity_id
        self._install_model(oid)
        for changes, category in (
            ({"quote": "示例原件中没有这句。"}, "invalid_citation"),
            ({"applicable_unit": "外部试验基地"}, "wrong_subject"),
            ({"candidate_opportunity_id": "O-FOREIGN"}, "cross_opportunity"),
        ):
            denied = verify_claim(replace(proposals[0], **changes), ctx, now=NOW)
            self.assertEqual(rejection_kind(denied), category, denied.reasons)
            self.runner._recheck_rejection(reading, proposals, [denied], now=NOW)
        blocked = replace(next(iter(ctx.documents.values())), access_level=d.AccessLevel.METADATA)
        denied = verify_claim(
            proposals[0], replace(ctx, documents={blocked.document_id: blocked}), now=NOW,
        )
        self.assertEqual(rejection_kind(denied), "hard_permission")
        self.runner._recheck_rejection(reading, proposals, [denied], now=NOW)
        quote = examples.AUTOMATION.replace("由预装流程", "尚未由预装流程")
        unsupported, reading, ctx = self._case(examples.AUT, quote, examples.AUTOMATION_FACT)
        denied = verify_claim(unsupported[0], ctx, now=NOW)
        self.assertIsNone(denied.claim.validated_anchor)
        self.runner._install_model_budget_hook(self.run.run_id, ctx.opportunity.opportunity_id)
        self.runner._recheck_rejection(reading, unsupported, [denied], now=NOW)
        self.assertEqual(self._receipts(ctx.opportunity.opportunity_id), [])
        self.planner._chat.assert_not_called()
        self.assertEqual(self._receipts(oid), [])
