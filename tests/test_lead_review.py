"""Saved information leads through the model transport, semantic review and scoring."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from mca_harness import domain as d
from mca_harness.reporting.information_signals import extract_signals
from mca_harness.runtime.lead_review import saved_leads
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.q_review import plan_q_review
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from tests.test_acceptance import NOW, AcceptanceBase
from tests.test_semantic_claims import _review_reply, _row

_PAIN = d.Dimension.PAIN
_KEY = "PAIN-PARTIAL-METRIC"
_QUOTE = "东川大学林华课题组的检测室记录了试样周转耗时36小时。"
_WRONG = "东川大学陈青课题组的检测室记录了试样周转耗时72小时。"
_FILLER = "这是按日期整理的本期工作说明，附后备查。\n" * 320


class LeadReviewTests(AcceptanceBase):
    def _original(
        self, quote: str, *, doc_type: d.DocType = d.DocType.OTHER, source_id: str = "S29"
    ) -> d.DocumentVersion:
        return self.add_document(
            text=f"{_FILLER}\n【正文节：本期记录】\n{quote}",
            title="东川大学林华课题组的本期记录",
            source_id=source_id,
            doc_type=doc_type,
            publish_date="2026-03-01",
            url="https://fictional-example.edu.cn/retained-source",
        )

    def _observe(
        self, opportunity: d.Opportunity, doc: d.DocumentVersion
    ) -> d.ToolObservation:
        task = d.QueryTask(
            f"T-{opportunity.opportunity_id}", self.run.run_id, opportunity.opportunity_id,
            "READ", "固定原件", "read_document", idempotency_key=opportunity.opportunity_id,
        )
        self.ledger.add_task(task)
        observation = d.ToolObservation(
            f"OBS-{opportunity.opportunity_id}", self.run.run_id, opportunity.opportunity_id,
            task.task_id, task.tool, document_ids=(doc.document_id,), request_count=0,
        )
        self.ledger.record_observation(observation)
        return observation

    def _host(
        self,
        opportunity: d.Opportunity,
        document: d.DocumentVersion,
        *,
        quote: str | None = None,
        verdict: str = "supported",
        structured: bool = False,
    ) -> tuple[ResearchRunner, list[dict], Mock]:
        calls = []

        async def respond(_url, payload, **_kwargs):
            packet = json.loads(payload["messages"][-1]["content"])
            calls.append(packet)
            if structured and "candidates" in packet:
                content = _review_reply(packet)
            elif structured:
                content = {"semantic_claims": [
                    _row(_KEY, _QUOTE, subject="林华课题组", document_id=document.document_id)
                ]}
            elif "candidates" in packet:
                content = {"reviews": [
                    {"candidate_id": row["candidate_id"], "verdict": verdict}
                    for row in packet["candidates"]
                ]}
            else:
                content = {"claims": [] if quote is None else [{
                    "judgment_key": _KEY, "document_id": document.document_id,
                    "fact": quote, "quote": quote,
                }]}
            return httpx.Response(200, json={"choices": [{"message": {
                "content": json.dumps(content, ensure_ascii=False),
            }}]})

        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid", "", "fixture"))
        self.addCleanup(planner.close)
        planner._http_client = Mock(post_json=AsyncMock(side_effect=respond))
        registry = Mock(spec=[])
        runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=registry, planner=planner,
            clock=lambda: NOW,
        )
        runner._install_model_budget_hook(self.run.run_id, opportunity.opportunity_id)
        return runner, calls, registry

    def test_same_budget_recovers_previously_unselected_excerpt(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        doc = self._original(_QUOTE)
        self._observe(opportunity, doc)
        runner, calls, registry = self._host(opportunity, doc, quote=_QUOTE)
        before, claims, _ = self.evaluate(entity, opportunity)
        self.assertEqual(claims, [])
        with patch("mca_harness.runtime.q_review.saved_leads", return_value=()):
            self.assertEqual(runner._review_saved_evidence(
                self.run, opportunity, entity, before, now=NOW
            ), 0)
        self.assertEqual(calls, [])
        self.assertEqual(runner._review_saved_evidence(
            self.run, opportunity, entity, before, now=NOW
        ), 1)
        packet, semantic = calls
        self.assertEqual(set(packet["allowed_judgments"]), {_KEY})
        self.assertIn(_QUOTE, json.dumps(packet["documents"], ensure_ascii=False))
        self.assertIn(_QUOTE, json.dumps(semantic["candidates"], ensure_ascii=False))
        receipt = runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(receipt["review_card_id"], packet["q_card"]["id"])
        self.assertTrue(receipt["reused_passages"])
        scope = receipt["saved_lead"]
        body = self.ledger.get_verified_document_text(doc.document_id)
        self.assertEqual(body[scope["start"] - 1:scope["end"]], _QUOTE)
        after, claims, _ = self.evaluate(entity, opportunity)
        self.assertEqual(after.dimensions[_PAIN.value].anchor, 2)
        self.assertEqual(claims[0].quote, _QUOTE)
        self.assertEqual(registry.mock_calls, [])
        budget = runner.enforcer.budget(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(budget.model_calls_used, 2)

    def test_located_lead_survives_structured_reading_and_independent_review(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        doc = self._original(_QUOTE)
        self._observe(opportunity, doc)
        runner, calls, _ = self._host(opportunity, doc, structured=True)
        before, _, _ = self.evaluate(entity, opportunity)
        runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW)
        after, claims, _ = self.evaluate(entity, opportunity)
        self.assertEqual(after.dimensions[_PAIN.value].anchor, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(claims[0].quote, _QUOTE)
        self.assertIn("reader_assessment", calls[1]["candidates"][0])

    def test_empty_reply_does_not_score_and_review_is_deduplicated(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        doc = self._original(_QUOTE)
        self._observe(opportunity, doc)
        runner, calls, _ = self._host(opportunity, doc)
        before, _, _ = self.evaluate(entity, opportunity)
        for _ in range(2):
            self.assertEqual(runner._review_saved_evidence(
                self.run, opportunity, entity, before, now=NOW
            ), 0)
        self.assertEqual(len(calls), 1)
        after, claims, _ = self.evaluate(entity, opportunity)
        self.assertIsNone(after.dimensions[_PAIN.value].anchor)
        self.assertEqual(claims, [])
        receipt = runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(receipt["recovery_action"], "other_source")
        gaps = runner._build_gaps(opportunity, after, claims, self.run.run_id, now=NOW)
        self.assertTrue(any(
            gap.dimension is _PAIN and "改查同机会其他原件" in gap.description for gap in gaps
        ))

    def test_response_citing_wrong_person_in_delivered_passage_does_not_score(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        doc = self._original(f"{_QUOTE}{_WRONG}")
        self._observe(opportunity, doc)
        runner, calls, _ = self._host(opportunity, doc, quote=_WRONG)
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(
            self.run, opportunity, entity, before, now=NOW
        ), 0)
        self.assertEqual(len(calls), 1)
        self.assertIn(_WRONG, json.dumps(calls[0]["documents"], ensure_ascii=False))
        after, claims, _ = self.evaluate(entity, opportunity)
        self.assertIsNone(after.dimensions[_PAIN.value].anchor)
        self.assertEqual(claims, [])

    def test_semantic_review_can_withhold_an_in_scope_proposal(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        doc = self._original(_QUOTE)
        self._observe(opportunity, doc)
        runner, calls, _ = self._host(opportunity, doc, quote=_QUOTE, verdict="background_only")
        before, _, _ = self.evaluate(entity, opportunity)
        runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW)
        self.assertEqual(len(calls), 2)
        after, _, _ = self.evaluate(entity, opportunity)
        self.assertIsNone(after.dimensions[_PAIN.value].anchor)
        receipt = runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(receipt["recovery_action"], "semantic")

    def test_out_of_scope_and_conflicted_leads_do_not_reach_review(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        before, _, _ = self.evaluate(entity, opportunity)
        wrong_lot = "项目编号：DEMO-01\n包号：2\n"
        wrong_project = "项目编号：DEMO-02\n"
        wrong_unit = "西川大学林华课题组的检测室记录了试样周转耗时72小时。"
        for case, scoped, doc, notes in (
            ("person", opportunity, self._original(_WRONG), ()),
            ("unit", opportunity, self._original(wrong_unit), ()),
            ("paper", opportunity, self._original(_QUOTE, doc_type=d.DocType.PAPER), ()),
            ("source", opportunity, self._original(_QUOTE, source_id="S36"), ()),
            ("conflict", opportunity, self._original(_QUOTE), ("R_CONFLICT",)),
            ("lot", replace(opportunity, project_ref="DEMO-01", lot_ref="1"),
             self._original(wrong_lot + _QUOTE), ()),
            ("project", replace(opportunity, project_ref="DEMO-01"),
             self._original(wrong_project + _QUOTE), ()),
        ):
            with self.subTest(case=case):
                body = self.ledger.get_verified_document_text(doc.document_id)
                if case in {"paper", "source", "conflict", "lot"}:
                    self.assertTrue(any(
                        signal.dimension is _PAIN for signal in extract_signals(
                            body, entity=entity, opportunity=scoped, document=doc
                        )
                    ))
                score = replace(before, dimensions={_PAIN.value: d.DimensionScore(
                    _PAIN, None, notes=notes,
                )})
                obs = d.ToolObservation(
                    "O", self.run.run_id, scoped.opportunity_id, "T", "read_document",
                    document_ids=(doc.document_id,), request_count=0,
                )
                self.assertIsNone(plan_q_review(
                    self.config, scoped, entity, score, [obs], {doc.document_id: doc},
                    (), (), self.ledger.get_verified_document_text,
                    cutoff=self.run.cutoff_date, document_limit=1,
                ))

    def test_cross_opportunity_observation_is_ignored(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        _, other_opp = self.add_entity(name="林华", unit="东川大学")
        doc = self._original(_QUOTE)
        self._observe(other_opp, doc)
        self.assertTrue(tuple(saved_leads(
            doc, self.ledger.get_verified_document_text(doc.document_id), entity,
            opportunity, {_PAIN.value},
        )))
        before, _, _ = self.evaluate(entity, opportunity)
        runner, calls, _ = self._host(opportunity, doc, quote=_QUOTE)
        self.assertEqual(runner._review_saved_evidence(
            self.run, opportunity, entity, before, now=NOW
        ), 0)
        self.assertEqual(calls, [])

    def test_industry_lead_stays_with_the_named_execution_site(self) -> None:
        entity, opportunity = self.add_entity(
            name="镜泊材料有限公司", unit="镜泊材料有限公司", track=d.Track.INDUSTRY,
        )
        opportunity = replace(opportunity, execution_unit="甲基地", site="甲基地")
        before, _, _ = self.evaluate(entity, opportunity)
        score = replace(before, dimensions={_PAIN.value: d.DimensionScore(_PAIN, None)})
        for site in ("甲基地", "乙基地"):
            with self.subTest(site=site):
                quote = f"{entity.canonical_name}{site}检测室记录了试样周转耗时36小时。"
                doc = self._original(quote)
                obs = d.ToolObservation(
                    "O", self.run.run_id, opportunity.opportunity_id, "T", "read_document",
                    document_ids=(doc.document_id,), request_count=0,
                )
                focus = plan_q_review(
                    self.config, opportunity, entity, score, [obs], {doc.document_id: doc},
                    (), (), self.ledger.get_verified_document_text,
                    cutoff=self.run.cutoff_date, document_limit=1,
                )
                if site == opportunity.site:
                    self.assertIsNotNone(focus)
                    self.assertIn(_KEY, focus.judgment_keys)
                else:
                    self.assertIsNone(focus)

    def test_exhausted_model_budget_skips_the_saved_lead(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        doc = self._original(_QUOTE)
        self._observe(opportunity, doc)
        runner, calls, _ = self._host(opportunity, doc, quote=_QUOTE)
        self.ledger.add_budget(
            self.run.run_id, opportunity.opportunity_id, "model_calls",
            runner.enforcer.model_calls_per_opportunity,
        )
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(
            self.run, opportunity, entity, before, now=NOW
        ), 0)
        self.assertEqual(calls, [])
