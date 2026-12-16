"""Offline saved-original review through the host, with only model replies scripted."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import Mock

from mca_harness import domain as d
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.q_coverage import coverage_cards
from mca_harness.runtime.q_review import QReview, plan_q_review
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from tests.test_acceptance import NOW, AcceptanceBase

_PUR = d.Dimension.PURCHASING_POWER
_WIL = d.Dimension.WILLINGNESS
_COM = d.Dimension.COMPLIANCE
_CASES = {
    _PUR: ("PUR-PROJECT-FUND", "承担的材料项目已获专项经费80万元。"),
    _WIL: ("WIL-TASK", "负责本期质控实验室改造任务，计划于年底完成。"),
    _COM: ("COM-PARTIAL", "检测数据仅可在内网部署，访问权限由质控室审批。"),
}


class SevenDimensionReviewTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.opp = self.add_entity(name="林华", unit="东川大学")

    def _plan(
        self,
        text: str,
        dimensions: tuple[d.Dimension, ...] = (_PUR, _WIL, _COM),
        *,
        history: tuple[dict, ...] = (),
        limit: int = 2,
        notes: tuple[str, ...] = (),
        anchor: int | None = None,
        second_text: str | None = None,
        **doc_fields: object,
    ) -> QReview | None:
        document = d.DocumentVersion(
            "D",
            self.run.run_id,
            "S29",
            "https://example.invalid",
            publish_date="2026-01-01",
            access_level=d.AccessLevel.FULL_TEXT,
            content_fingerprint="same",
        )
        document = replace(document, **doc_fields)
        mirror = replace(document, document_id="mirror")
        if second_text is not None:
            mirror = replace(mirror, content_fingerprint="distinct")
        score, _, _ = self.evaluate(self.entity, self.opp)
        score = replace(
            score,
            dimensions={
                dim.value: d.DimensionScore(dim, anchor, notes=notes) for dim in dimensions
            },
        )
        obs = d.ToolObservation(
            "O",
            self.run.run_id,
            self.opp.opportunity_id,
            "T",
            "read_document",
            document_ids=("D", "mirror"),
            request_count=0,
        )
        return plan_q_review(
            self.config,
            self.opp,
            self.entity,
            score,
            [obs],
            {"D": document, "mirror": mirror},
            (),
            history,
            lambda ref: text if ref == "D" or second_text is None else second_text,
            cutoff=self.run.cutoff_date,
            document_limit=limit,
        )

    def _review(self, track: d.Track, dimension: d.Dimension, verdict: str = "supported") -> None:
        if track is d.Track.INDUSTRY:
            name = unit = "东川材料有限公司"
        else:
            name, unit = "林华", "东川大学"
        entity, opp = self.add_entity(track=track, name=name, unit=unit)
        key, sentence = _CASES[dimension]
        quote = f"{unit}{name}课题组{sentence}" if track is d.Track.ACADEMIC else name + sentence
        # Repeated competing signals make an unpinned tail fall outside the reader budget.
        filler = "其他单位的项目经费、实验室改造、内网部署记录。\n" * 260
        body = f"{filler}【正文节：本期任务】\n{quote}"
        doc = self.add_document(
            text=body,
            source_id="S29",
            doc_type=d.DocType.PROJECT_RECORD,
            url=f"https://example.invalid/{opp.opportunity_id}",
        )
        task = d.QueryTask(
            f"T-{opp.opportunity_id}",
            self.run.run_id,
            opp.opportunity_id,
            "READ",
            "原件",
            "read_document",
            idempotency_key=opp.opportunity_id,
        )
        self.ledger.add_task(task)
        self.ledger.record_observation(
            d.ToolObservation(
                f"OBS-{opp.opportunity_id}",
                self.run.run_id,
                opp.opportunity_id,
                task.task_id,
                task.tool,
                document_ids=(doc.document_id,),
                request_count=0,
            )
        )
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid", "", "fixture"))
        self.addCleanup(planner.close)
        calls = []

        def respond(_: str, payload: str) -> dict:
            planner._model_call_hook()
            request = json.loads(payload)
            calls.append(request)
            if verdict == "no_candidate":
                return {"claims": []}
            if "candidates" in request:
                return {
                    "reviews": [
                        {"candidate_id": row["candidate_id"], "verdict": verdict}
                        for row in request["candidates"]
                    ]
                }
            return {
                "claims": [
                    {
                        "judgment_key": key,
                        "document_id": doc.document_id,
                        "fact": quote,
                        "quote": quote,
                    },
                    {
                        "judgment_key": "PUR-GROUP-REVENUE",
                        "document_id": doc.document_id,
                        "fact": quote,
                        "quote": quote,
                    },
                ]
            }

        planner._chat = respond
        registry = Mock(spec=[])
        runner = ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=registry,
            planner=planner,
            clock=lambda: NOW,
        )
        runner._install_model_budget_hook(self.run.run_id, opp.opportunity_id)
        before, _, _ = self.evaluate(entity, opp)
        runner._review_saved_evidence(self.run, opp, entity, before, now=NOW)
        if verdict == "no_candidate":
            self.assertEqual(len(calls), 1)
            self.assertIn(key, calls[0]["allowed_judgments"])
            after, claims, _ = self.evaluate(entity, opp)
            self.assertEqual(claims, [])
            self.assertIsNone(after.dimensions[dimension.value].anchor)
            return
        self.assertEqual(len(calls), 2)
        packet, semantic = calls
        self.assertIn(quote, json.dumps(packet, ensure_ascii=False))
        self.assertIn(quote, json.dumps(semantic["candidates"], ensure_ascii=False))
        card_id = packet["q_card"]["id"]
        self.assertIn(card_id, {c.card_id for c in coverage_cards(self.config, track)})
        allowed = set(packet["allowed_judgments"])
        self.assertIn(key, allowed)
        self.assertLessEqual(allowed, set(self.config.cards[card_id].judgment_keys))
        self.assertEqual(
            {self.config.rubric.judgment_keys[k].dimension for k in allowed}, {dimension.value}
        )
        self.assertNotIn("PUR-GROUP-REVENUE", allowed)
        review = runner._saved_evidence_review(self.run.run_id, opp.opportunity_id)
        self.assertTrue(review["reused_passages"])
        self.assertEqual(set(review["review_keys"]), allowed)
        after, claims, _ = self.evaluate(entity, opp)
        self.assertIsNone(after.s)
        self.assertEqual(registry.mock_calls, [])
        if verdict != "supported":
            self.assertIsNone(after.dimensions[dimension.value].anchor)
            return
        (claim,) = claims
        self.assertEqual(claim.quote, quote)
        self.assertEqual(claim.review_card_id, card_id)
        self.assertEqual(claim.status, d.ClaimStatus.ACCEPTED)
        self.assertEqual(claim.support, d.Support.SUPPORT)
        self.assertTrue(claim.locator)
        self.assertEqual(
            after.dimensions[dimension.value].anchor,
            self.config.rubric.judgment_keys[key].base_anchor,
        )

    def test_funding_review_both_tracks(self) -> None:
        for track in d.Track:
            with self.subTest(track=track):
                self._review(track, _PUR)

    def test_intent_review_both_tracks(self) -> None:
        for track in d.Track:
            with self.subTest(track=track):
                self._review(track, _WIL)

    def test_access_review_both_tracks(self) -> None:
        for track in d.Track:
            with self.subTest(track=track):
                self._review(track, _COM)

    def test_background_verdict_does_not_fill_anchor(self) -> None:
        self._review(d.Track.INDUSTRY, _COM, "background_only")

    def test_cue_without_candidate_never_adds_a_fact(self) -> None:
        for dimension in _CASES:
            with self.subTest(dimension=dimension):
                self._review(d.Track.ACADEMIC, dimension, "no_candidate")

    def test_background_and_other_owners_do_not_trigger(self) -> None:
        for text in (
            "林华所在集团营业收入六亿元。",
            "林华参加通用制度培训，主题为访问权限。",
            "林华致谢项目经费支持。",
            "林华收到拟供设备参数，支持本地部署。",
            "致谢\n林华课题组获得项目经费支持。",
            "参考文献\n林华：实验室改造。",
            "林华负责的改造项目已结题。",
            "东川大学另一团队获得专项资金。",
            "林华参会。陈青团队负责实验室改造。",
            "林华参加活动。陈青负责数据留存。",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self._plan(text))
        self.entity, self.opp = self.add_entity(
            name="示例集团", unit="示例集团", track=d.Track.INDUSTRY
        )
        self.opp = replace(self.opp, site="甲基地")
        self.assertIsNone(self._plan("示例集团乙基地购置费80万元。"))

    def test_scope_date_conflict_and_budget_guards(self) -> None:
        text = "林华承担实验室改造任务。"
        for fields in (
            {"publish_date": "2026-12-01"},
            {"publish_date": "2021-11-24"},
            {"access_level": d.AccessLevel.INDEX},
            {"access_level": d.AccessLevel.ABSTRACT},
            {"run_id": "another"},
            {"identifiers": {"candidate_scope": "affiliation_diagnosis"}},
            {"notes": ("R_CONFLICT",)},
            {"anchor": 0},
            {"limit": 0},
        ):
            with self.subTest(fields=fields):
                self.assertIsNone(self._plan(text, **fields))
        self.opp = replace(self.opp, window_status=d.WindowStatus.AWARDED)
        self.assertIsNone(self._plan(text))
        self.opp = replace(
            self.opp, window_status=d.WindowStatus.UNKNOWN, project_ref="ABC-01", lot_ref="1"
        )
        self.assertIsNone(self._plan(f"项目编号：ABC-01\n包号：2\n{text}"))
        self.assertIsNone(self._plan(f"项目编号：ABC-011\n包号：1\n{text}"))
        self.assertIsNotNone(self._plan(f"项目编号：ABC-01\n包号：1\n{text}"))
        self.assertIsNone(self._plan(f"项目编号：ABC-01\n包号：1\n包号：2\n{text}"))
        self.assertIsNone(self._plan(f"项目编号：ABC-01\n包号：1\n截止日期：2026-11-20\n{text}"))

    def test_mixed_card_keeps_only_current_keys(self) -> None:
        text = "林华团队承担改造任务并获得设备费30万元，已在内网部署。"
        focus = self._plan(text, publish_date="2021-11-25")
        self.assertEqual(
            set(focus.judgment_keys), {"PUR-PROJECT-FUND", "PUR-UNIT-FUND", "WIL-TASK"}
        )
        self.assertIsNone(self._plan(text, (_COM,), publish_date="2023-11-24"))
        self.assertIsNotNone(self._plan(text, (_COM,), publish_date="2023-11-25"))

    def test_actual_execution_role_still_precedes_other_review(self) -> None:
        unit = "先进材料研究中心"
        quote = f"{unit}负责实验室改造。"
        action = self.add_document(
            text=quote,
            doc_type=d.DocType.PROJECT_RECORD,
            source_id="S29",
            url="https://lab.new-campus.edu.cn/action",
        )
        team = self.add_document(
            text=f"林华任职于{unit}。林华拥有专项经费80万元。",
            title=f"林华 - {unit}",
            source_id="S29",
            doc_type=d.DocType.OTHER,
            url="https://www.new-campus.edu.cn/teacher",
        )
        claim = d.Claim(
            "C",
            self.run.run_id,
            self.opp.opportunity_id,
            self.entity.entity_id,
            "WIL-TASK",
            _WIL,
            quote,
            quote,
            "第一段",
            action.document_id,
            status=d.ClaimStatus.GAP,
            reason_code=d.RC.R_UNIT_MISMATCH,
        )
        obs = d.ToolObservation(
            "O",
            self.run.run_id,
            self.opp.opportunity_id,
            "T",
            "read_document",
            document_ids=(action.document_id, team.document_id),
            request_count=0,
        )
        score, _, docs = self.evaluate(self.entity, self.opp)

        def plan(limit: int, history: tuple[dict, ...] = ()) -> QReview | None:
            return plan_q_review(
                self.config,
                self.opp,
                self.entity,
                score,
                [obs],
                docs,
                [claim],
                history,
                self.ledger.get_verified_document_text,
                cutoff=self.run.cutoff_date,
                document_limit=limit,
            )

        focus = plan(2)
        self.assertEqual(focus.role.unit, unit)
        self.assertEqual(focus.judgment_keys, ("WIL-TASK",))
        self.assertEqual(focus.document_ids, obs.document_ids)
        for fallback in (plan(1), plan(2, ({"role_review": True},))):
            self.assertIsNone(fallback.role)
            self.assertIn("PUR-PROJECT-FUND", fallback.judgment_keys)
            self.assertEqual(fallback.document_ids, (team.document_id,))

    def test_mirror_and_prior_keys_are_skipped(self) -> None:
        text = "林华课题组设备费预算为60万元。"
        first = self._plan(text)
        self.assertEqual(first.document_ids, ("D",))
        self.assertEqual(set(first.judgment_keys), {"PUR-PROJECT-FUND", "PUR-UNIT-FUND"})
        history = ({"document_ids": ["mirror"], "review_keys": ["PUR-UNIT-FUND"]},)
        self.assertEqual(self._plan(text, history=history).judgment_keys, ("PUR-PROJECT-FUND",))
        self.assertIsNone(
            self._plan(
                text, history=({"document_ids": ["mirror"], "review_keys": first.judgment_keys},)
            )
        )

    def test_mixed_card_cannot_share_keys_between_unrelated_documents(self) -> None:
        focus = self._plan(
            "林华负责实验室改造，并获得专项经费80万元。",
            second_text="林华负责实验室改造。陈青的经费为60万元。",
        )
        self.assertEqual(focus.document_ids, ("D",))
        self.assertIn("WIL-TASK", focus.judgment_keys)
        self.assertIn("PUR-UNIT-FUND", focus.judgment_keys)

    def test_no_registered_anchor_or_eligible_card(self) -> None:
        text = "林华主持实验室改造。"
        original = self.config
        self.config = replace(original, cards={})
        self.assertIsNone(self._plan(text))
        self.config = replace(original, rubric=replace(original.rubric, anchors={}))
        self.assertIsNone(self._plan(text))

    def test_existing_four_questions_remain_available(self) -> None:
        for dim, text in (
            (d.Dimension.DIRECTION, "制备样品"),
            (d.Dimension.PAIN, "手工复测"),
            (d.Dimension.AUTOMATION, "扫码上料"),
            (d.Dimension.INTEGRATION, "样品编号"),
        ):
            with self.subTest(dim=dim):
                focus = self._plan(text, (dim,))
                self.assertTrue(focus.judgment_keys)
                for key in focus.judgment_keys:
                    self.assertEqual(self.config.rubric.judgment_keys[key].dimension, dim.value)
