"""Same-original checks for the review, recovery and scoring boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import Mock

from mca_harness import domain as d
from mca_harness.events import EventType
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.verification_recovery import recovery_plan
from tests.test_acceptance import NOW, AcceptanceBase, proposal
from tests.test_semantic_claims import _review_reply, _row

_ACTOR = "示例大学示例甲课题组"
_DIM = d.Dimension.PURCHASING_POWER
_FEE = f"{_ACTOR}获批设备购置费30万元。"


class VerificationRecoveryTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.opp = self.add_entity(name="示例甲", unit="示例大学")

    def _record(self, text: str, key: str = "PUR-PROJECT-FUND") -> d.ClaimDecision:
        doc = self.add_document(
            text=text, title="实验室建设消息", source_id="S29", doc_type=d.DocType.NEWS,
            publish_date="2026-04-03",
        )
        spec = self.config.rubric.judgment_keys[key]
        candidate = proposal(doc, {
            "judgment_key": key, "dimension": spec.dimension, "fact_class": spec.fact_class,
            "fact": text, "quote": text,
        }, self.opp)
        return self.verify(
            self.entity, self.opp, [candidate], {doc.document_id: doc}, {doc.document_id: text}
        )[0]

    def test_both_equipment_fee_phrasings_have_the_same_limited_effect(self) -> None:
        for fee in ("设备购置费", "设备购置经费", "仪器购置费"):
            with self.subTest(fee):
                decision = self._record(_FEE.replace("设备购置费", fee))
                self.assertTrue(decision.accepted, decision)
                self.assertEqual(decision.claim.validated_anchor, 2)
        score, _, _ = self.evaluate(self.entity, self.opp)
        self.assertEqual(score.dimensions[_DIM.value].anchor, 2)
        self.assertEqual(self.opp.window_status, d.WindowStatus.UNKNOWN)
        self.assertIsNone(score.s)

    def test_unfunded_unbound_and_conditional_fee_do_not_score(self) -> None:
        for text in (
            _FEE.replace("示例甲", "样例乙"), _FEE.replace("获批", "未获批"),
            _FEE.replace("获批", "拟申请"), _FEE.replace("30万元", "0元"),
            _FEE.replace("获批", "获批后取消"), _FEE.replace("获批", "拟获批"),
            f"{_ACTOR}申请设备购置费30万元。其他课题组获批。",
            f"{_ACTOR}承担实验，样例乙获批仪器购置费30万元。",
            f"{_ACTOR}协助样例乙课题组获批仪器购置费30万元。",
        ):
            with self.subTest(text):
                self.assertFalse(self._record(text).accepted)
        score, _, _ = self.evaluate(self.entity, self.opp)
        self.assertIsNone(score.dimensions[_DIM.value].anchor)

    def test_rejected_and_missing_records_suggest_distinct_checks(self) -> None:
        claim = self._record(_FEE.replace("获批", "未获批")).claim
        score, _, _ = self.evaluate(self.entity, self.opp)
        for reason, action in (
            (d.RC.R_QUOTE_NOT_FOUND, "quote"), (d.RC.R_UNIT_MISMATCH, "scope"),
            (d.RC.R_DATE_OUT_OF_WINDOW, "date"), (d.RC.R_DOC_MISSING, "original"),
            (d.RC.R_ANCHOR_UNSUPPORTED, "classify"), (d.RC.R_REVIEW_REQUIRED, "manual"),
        ):
            candidate = replace(claim, reason_code=reason, reasons=())
            plan = recovery_plan(self.config, self.opp, score, [candidate])
            self.assertEqual(plan[_DIM].action, action)
        for blocked in (
            replace(claim, opportunity_id="other"), replace(claim, entity_id="other"),
            replace(claim, run_id="other"), replace(claim, status=d.ClaimStatus.CONFLICT),
        ):
            self.assertFalse(recovery_plan(self.config, self.opp, score, [blocked]))
        score.dimensions[_DIM.value].anchor = 0
        self.assertFalse(recovery_plan(self.config, self.opp, score, [claim]))

    def test_general_review_prefers_unseen_versions_in_the_same_four_slots(self) -> None:
        run_id, oid = self.run.run_id, self.opp.opportunity_id
        docs = [self.add_document(
            text=f"样例甲的测试记录第{i}号。", source_id="S29", doc_type=d.DocType.OTHER,
            url=f"https://example.invalid/notes/{i}",
        ) for i in range(5)]
        task = d.QueryTask(
            "T", run_id, oid, "READ", "原件", "read_document", idempotency_key="review",
        )
        self.ledger.add_task(task)
        self.ledger.record_observation(d.ToolObservation(
            "OBS", run_id, oid, task.task_id, task.tool, request_count=0,
            document_ids=tuple(doc.document_id for doc in docs),
        ))
        for doc in docs[:2]:
            self.ledger.log_event(run_id, "gap_check", EventType.EVIDENCE_REVIEW, {
                "review_card_id": "Q05", "document_ids": [doc.document_id],
            }, opportunity_id=oid, now=NOW)
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid", "", "test"))
        self.addCleanup(planner.close)
        planner._chat = Mock(return_value={"claims": []})
        runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=Mock(spec=[]), planner=planner,
            clock=lambda: NOW,
        )
        score, _, _ = self.evaluate(self.entity, self.opp)
        runner._review_saved_evidence(self.run, self.opp, self.entity, score, now=NOW)
        planner._chat.assert_called_once()
        receipt = runner._saved_evidence_review(run_id, oid)
        self.assertEqual(len(receipt["document_ids"]), 4)
        self.assertTrue({doc.document_id for doc in docs[2:]} <= set(receipt["document_ids"]))

    def test_prior_amount_triggers_scoped_recheck_without_gifting_four_points(self) -> None:
        amount = self._record(_FEE, "PUR-AMOUNT-OWNER").claim
        score, claims, _ = self.evaluate(self.entity, self.opp)
        self.assertIsNone(score.dimensions[_DIM.value].anchor)
        plan = recovery_plan(self.config, self.opp, score, claims)
        self.assertEqual(plan[_DIM].keys, ("PUR-UNIT-FUND",))
        task = d.QueryTask(
            "T", self.run.run_id, self.opp.opportunity_id, "READ", "原件", "read_document",
            idempotency_key="host",
        )
        self.ledger.add_task(task)
        self.ledger.record_observation(d.ToolObservation(
            "OBS", task.run_id, task.opportunity_id, task.task_id, task.tool,
            document_ids=(amount.document_id,), request_count=0,
        ))
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid", "", "test"))
        self.addCleanup(planner.close)
        packets = []

        def respond(_: str, payload: str) -> dict:
            planner._model_call_hook()
            request = json.loads(payload)
            packets.append(request)
            if "candidates" in request:
                return _review_reply(request)
            return {"semantic_claims": [
                _row("PUR-PROJECT-FUND", _FEE, subject=_ACTOR, document_id=amount.document_id)
            ]}

        planner._chat = respond
        runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=Mock(spec=[]), planner=planner,
            clock=lambda: NOW,
        )
        runner._install_model_budget_hook(task.run_id, task.opportunity_id)
        gaps = runner._build_gaps(self.opp, score, claims, task.run_id, now=NOW)
        self.assertTrue(any("PUR-UNIT-FUND" in gap.description for gap in gaps))
        runner._review_saved_evidence(self.run, self.opp, self.entity, score, now=NOW)
        self.assertEqual(len(packets), 2)
        self.assertIn("待核类别 PUR-UNIT-FUND", json.dumps(packets[0], ensure_ascii=False))
        self.assertIn("PUR-PROJECT-FUND", packets[0]["allowed_judgments"])
        after, claims, _ = self.evaluate(self.entity, self.opp)
        self.assertEqual(after.dimensions[_DIM.value].anchor, 2)
        self.assertNotIn(_DIM, recovery_plan(self.config, self.opp, after, claims))
        self.assertEqual(self.ledger.budget_used(task.run_id, task.opportunity_id),
                         {"model_calls": 2})
