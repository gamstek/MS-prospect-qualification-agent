"""Tests for the report-product agent upgrades: context budget, ReAct policy,
and host-level tool resilience.

All tests are offline and deterministic; model output is faked at the transport
method level (no network) so the policy/packing logic is exercised directly.
"""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from mca_harness import domain
from mca_harness.events import EventType
from mca_harness.runtime.context import (
    build_planning_context, build_reading_context, first_round_issue_limit,
)
from mca_harness.runtime.context_budget import (
    ContextBudget,
    estimate_tokens,
    pack_planning_context,
    pack_reading_context,
)
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.planner import HeuristicPlanner, LlmConfig
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import ExecutionResult

from tests.test_acceptance import AcceptanceBase, legacy_q_config

NOW = "2026-11-25T00:00:00Z"


class _RaisingRegistry:
    def __init__(self):
        self.calls = 0

    def execute(self, *args, **kwargs):
        self.calls += 1
        raise RuntimeError("simulated upstream failure")


class _FlakyRegistry:
    def __init__(self):
        self.calls = 0

    def execute(self, task, opportunity, entity, *, now):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("first call fails")
        return ExecutionResult(domain.ToolObservation(
            "TO-FLAKY", task.run_id, task.opportunity_id, task.task_id, task.tool,
            status=domain.ObsStatus.EMPTY, request_count=1, created_at=now))


class ContextBudgetTests(AcceptanceBase):
    def _reading_context(self):
        entity, opportunity = self.add_entity()
        long_text = ("材料平台预约规则与测试条件说明。" * 800)[:20000]
        document = self.add_document(text=long_text, doc_type=domain.DocType.NEWS)
        item = domain.ObservationItem(
            item_id="i1", title="预约通知", url=document.url, source_id="S08",
            snippet="预约规则说明", raw={"document_id": document.document_id})
        observation = domain.ToolObservation(
            observation_id="TO-CTX", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-CTX",
            tool="search_records", status=domain.ObsStatus.OK, items=(item,),
            document_ids=(document.document_id,), created_at=NOW)
        context = build_reading_context(
            run=self.run, opportunity=opportunity, entity=entity,
            observation=observation,
            documents={document.document_id: document},
            texts={document.document_id: long_text}, claims=[])
        return context, document

    def test_reading_payload_is_budgeted_and_provenance_preserved(self):
        context, document = self._reading_context()
        budget = ContextBudget(max_chars=4000, max_documents=2, max_document_chars=1000)
        payload = pack_reading_context(context, budget)
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertLessEqual(len(encoded), 4000 + 2000)
        self.assertIn(document.document_id, encoded)
        self.assertEqual(payload["documents"][0]["document_id"], document.document_id)
        self.assertTrue(payload["documents"][0]["text_truncated"])
        self.assertIn("上下文已裁剪", payload["documents"][0]["text"])
        # deterministic
        self.assertEqual(json.dumps(payload, ensure_ascii=False),
                         json.dumps(pack_reading_context(context, budget), ensure_ascii=False))

    def test_planning_payload_contains_errors_and_known_facts(self):
        entity, opportunity = self.add_entity()
        error_obs = domain.ToolObservation(
            observation_id="TO-ERR", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-ERR",
            tool="search_papers", status=domain.ObsStatus.BLOCKED,
            per_source={"S03": {"status": "blocked", "count": 0,
                                 "error": "HTTP 429 rate limited"}},
            error="HTTP 429 rate limited", stop_reason="ACCESS_DENIED", created_at=NOW)
        claim = domain.Claim(
            claim_id="C-CTX", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, entity_id=entity.entity_id,
            judgment_key="DIR-MENTION", dimension=domain.Dimension.DIRECTION,
            fact="有方向提及。", quote="方向提及", locator="p1", document_id="D-1",
            support=domain.Support.SUPPORT, fact_class="direction.mention",
            status=domain.ClaimStatus.ACCEPTED)
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check",
            round_index=1, gaps=[], claims=[claim], documents=[], observations=[error_obs],
            tasks=[], config=self.config, cards_remaining=2, rounds_remaining=1,
            requests_remaining=20, requests_used=4)
        budget = ContextBudget(max_chars=6000, max_observations=3)
        payload = pack_planning_context(context, budget)
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertLessEqual(len(encoded), 6000 + 3000)
        self.assertIn("HTTP 429", encoded)
        self.assertIn("C-CTX", encoded)
        self.assertEqual(payload["recent_observations"][0]["status"], "blocked")
        self.assertIn("context_meta", payload)

    def test_estimate_tokens_is_positive_and_monotonic(self):
        self.assertGreater(estimate_tokens("中文内容"), 0)
        self.assertGreaterEqual(estimate_tokens("a" * 100), estimate_tokens("a" * 10))

    def test_react_focuses_structured_web_text_on_the_card_question(self):
        ctx, old_document = self._reading_context()
        fact = "现场采样工序由本课题组独立承担，试件来自第二批样品。"
        original = ("项目背景与公开工作安排。\n" * 500) + "\n2. 现场采样工序\n" + fact
        document = replace(old_document, identifiers={"html_body_scope": "article"})
        ctx = replace(ctx, question="现场采样工序由谁承担", documents={document.document_id: document},
                      texts={document.document_id: original})
        planner = ReActPlanner(self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"))

        def chat(_system, user):
            payload = json.loads(user)
            self.assertEqual(payload["question"], ctx.question)
            self.assertNotIn("unread_passages", payload)
            found = next(part for part in payload["documents"][0]["passages"] if fact in part["text"])
            self.assertGreater(found["start"], 4000)
            self.assertEqual(original[found["start"]:found["end"]], found["text"])
            return {"claims": []}

        planner._chat_claims = chat
        self.assertEqual(planner.propose_claims(ctx), [])
        self.assertEqual(planner.last_error, "")


class ReActPolicyTests(AcceptanceBase):
    def _planning_context(self, observations=()):
        entity, opportunity = self.add_entity()
        return build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="planning",
            round_index=0, gaps=[], claims=[], documents=[], observations=list(observations),
            tasks=[], config=self.config, cards_remaining=2, rounds_remaining=2,
            requests_remaining=40, requests_used=0)

    def _planner(self):
        return ReActPlanner(
            self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"),
            fallback=HeuristicPlanner(self.config), max_actions=3, repair_attempts=1)

    def test_valid_action_is_parsed_and_restricted_to_available_cards(self):
        context = self._planning_context()
        card_id = context.available_cards[0].card_id
        planner = self._planner()

        def fake_chat(system, user):
            return {"actions": [{"action": "search", "card_id": card_id,
                                 "target_gap": "缺口", "tool": "search_records",
                                 "params": {"query": "x"}, "rationale_tags": ["react"]}]}

        planner._chat = fake_chat
        proposals = planner.propose_actions(context)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0].card_id, card_id)
        self.assertEqual(planner.last_error, "")

    def test_invalid_action_falls_back_and_records_error(self):
        context = self._planning_context()
        planner = self._planner()
        planner._chat = lambda system, user: {"actions": [{"action": "drop_database"}]}
        proposals = planner.propose_actions(context)
        self.assertTrue(proposals)  # deterministic fallback always proposes something
        self.assertIn("REACT_RESPONSE_WITHOUT_VALID_ACTIONS", planner.last_error)

    def test_error_observation_is_visible_to_the_model(self):
        error_obs = domain.ToolObservation(
            observation_id="TO-R", run_id=self.run.run_id,
            opportunity_id="O-X", task_id="QT-R", tool="search_papers",
            status=domain.ObsStatus.BLOCKED,
            per_source={"S03": {"status": "blocked", "count": 0,
                                 "error": "HTTP 403 forbidden"}},
            error="HTTP 403 forbidden", created_at=NOW)
        context = self._planning_context([error_obs])
        card_id = context.available_cards[0].card_id
        captured = {}

        def fake_chat(system, user):
            captured["user"] = user
            return {"actions": [{"action": "finish", "stop_reason": "S_REVIEWABLE"}]}

        planner = self._planner()
        planner._chat = fake_chat
        planner.propose_actions(context)
        self.assertIn("HTTP 403", captured["user"])
        self.assertLessEqual(len(captured["user"]), 40000)

    def test_reading_claim_requires_known_document(self):
        entity, opportunity = self.add_entity()
        document = self.add_document(text="通知：送样请提前 3 天预约。",
                                     doc_type=domain.DocType.FACILITY_NOTICE)
        observation = domain.ToolObservation(
            observation_id="TO-READ", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-READ",
            tool="read_document", status=domain.ObsStatus.OK, items=(),
            document_ids=(document.document_id,), created_at=NOW)
        context = build_reading_context(
            run=self.run, opportunity=opportunity, entity=entity,
            observation=observation,
            documents={document.document_id: document},
            texts={document.document_id: "通知：送样请提前 3 天预约。"}, claims=[])
        planner = self._planner()
        planner._chat = lambda system, user: {"claims": [{
            "judgment_key": "PAIN-RULE-ONLY", "dimension": "pain",
            "fact": "预约规则。", "quote": "送样请提前 3 天预约",
            "locator": "p1", "document_id": document.document_id,
            "support": "support", "fact_class": "pain.claim_only",
            "applicable_unit": opportunity.execution_unit,
        }]}
        claims = planner.propose_claims(context)
        self.assertEqual(len(claims), 1)
        # unknown document is rejected, then fallback still runs without error
        planner._chat = lambda system, user: {"claims": [{
            "judgment_key": "PAIN-RULE-ONLY", "dimension": "pain",
            "fact": "x", "quote": "x", "locator": "p1",
            "document_id": "D-UNKNOWN", "support": "support",
            "fact_class": "pain.claim_only"}]}
        planner.propose_claims(context)
        self.assertIsInstance(planner.last_error, str)



class HostPlanTests(AcceptanceBase):
    def test_planner_cannot_masquerade_as_a_host_stop(self) -> None:
        entity, opportunity = self.add_entity()
        config = legacy_q_config(self.config)
        planner = ReActPlanner(config, LlmConfig("http://localhost/v1", "", "fixture"))
        planner._chat = lambda _system, _user: {"actions": [
            {"action": "finish", "stop_reason": domain.RC.S_CANCELLED},
        ]}
        runner = ResearchRunner(
            config=config, store=self.ledger, registry=object(), planner=planner,
        )
        plan = runner._plan_round(self.run, opportunity, entity, 0, now=NOW)
        self.assertIsInstance(plan, dict)
        self.assertEqual(plan["finish_reason"], "")
        rejected = self.ledger.list_events(self.run.run_id, event_type="plan_rejected")
        self.assertTrue(any(
            "P_ACTION_INVALID:stop_reason" in item["errors"]
            for event in rejected for item in event["payload"]["rejected"]
        ))


    def test_model_params_cannot_claim_host_discovery_provenance(self) -> None:
        entity, opportunity = self.add_entity()
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        proposal = domain.ActionProposal(
            domain.ActionName.SEARCH, card_id="Q02", tool="search_records",
            params={"query": entity.canonical_name, "academic_discovery": "untrusted"},
        )

        task = runner._build_task(proposal, self.run, opportunity, entity, NOW)

        self.assertIsNotNone(task)
        self.assertNotIn("academic_discovery", task.params)


    def test_planner_cannot_queue_q_card_behind_other_objects_task(self) -> None:
        entity, opportunity = self.add_entity()
        _, other = self.add_entity()
        self.ledger.add_task(domain.QueryTask(
            task_id="QT-OTHER", run_id=self.run.run_id, opportunity_id=other.opportunity_id,
            card_id="Q01", target_gap="测试", tool="search_records", idempotency_key="other-task",
        ))
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        proposal = domain.ActionProposal(
            domain.ActionName.SEARCH, card_id="Q02", tool="search_records",
            params={"query": entity.canonical_name}, depends_on=("QT-OTHER",),
        )
        rejection = []

        task = runner._build_task(proposal, self.run, opportunity, entity, NOW, rejection=rejection)

        self.assertIsNone(task)
        self.assertEqual(rejection, [domain.RC.P_DEPENDENCY_UNMET])


class ToolResilienceTests(AcceptanceBase):
    def _task(self, task_id, source="S99"):
        return domain.QueryTask(
            task_id=task_id, run_id=self.run.run_id,
            opportunity_id="", card_id="Q01", target_gap="",
            tool="search_records", sources=(source,), params={"query": "x"},
            idempotency_key=f"k-{task_id}", status=domain.TaskStatus.QUEUED,
            created_at=NOW, updated_at=NOW)

    def test_transient_tool_failure_is_retried_once(self):
        from mca_harness.runtime.runner import ResearchRunner
        entity, opportunity = self.add_entity()
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=_FlakyRegistry())
        task = self._task("QT-FLAKY")
        task.opportunity_id = opportunity.opportunity_id
        self.ledger.add_task(task)
        results = runner._execute_tasks([task], self.run, opportunity, entity, 0,
                                        now=NOW, errors=[])
        self.assertEqual(len(results), 1)
        self.assertEqual(runner.registry.calls, 2)

    def test_serial_q_card_queue_drains_more_than_twenty_tasks(self) -> None:
        entity, opportunity = self.add_entity()
        dispatched = []

        class Registry:
            def execute(self, task, _opportunity, _entity, *, now):
                dispatched.append(task.card_id)
                return ExecutionResult(domain.ToolObservation(
                    observation_id=f"OBS-{task.task_id}", run_id=task.run_id,
                    opportunity_id=task.opportunity_id, task_id=task.task_id,
                    tool=task.tool, status=domain.ObsStatus.EMPTY, created_at=now,
                ))

        cards = list(self.config.cards)[:22]
        self.assertEqual(len(cards), 22)
        for rank, card in enumerate(cards):
            task = self._task(f"QT-{card}")
            task.opportunity_id = opportunity.opportunity_id
            task.card_id = card
            task.params["q_coverage_rank"] = rank
            self.ledger.add_task(task)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=Registry())

        results = runner._execute_ready_tasks(
            self.run, opportunity, entity, 0, now=NOW, errors=[],
        )

        self.assertEqual(dispatched, cards)
        self.assertEqual(len(results), len(cards))

    def test_repeated_source_failure_opens_circuit_without_aborting(self):
        from mca_harness.runtime.runner import ResearchRunner
        entity, opportunity = self.add_entity()
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=_RaisingRegistry())
        for index in range(3):
            task = self._task(f"QT-CB-{index}")
            task.opportunity_id = opportunity.opportunity_id
            self.ledger.add_task(task)
        errors: list[str] = []
        for task_id in ("QT-CB-0", "QT-CB-1"):
            results = runner._execute_tasks(
                [self.ledger.get_task(task_id, self.run.run_id)],
                self.run, opportunity, entity, 0, now=NOW, errors=errors)
            self.assertEqual(results, [])
        # source circuit is now open: the remaining queued task is skipped, and
        # the host continues instead of raising
        skipped = runner._execute_ready_tasks(self.run, opportunity, entity, 0,
                                              now=NOW, errors=errors)
        self.assertEqual(skipped, [])
        third = self.ledger.get_task("QT-CB-2", self.run.run_id)
        self.assertIs(third.status, domain.TaskStatus.SKIPPED)
        self.assertTrue(any("circuit_open_skipped" in error for error in errors))


if __name__ == "__main__":
    unittest.main()


class PublicationTests(unittest.TestCase):
    def test_generate_reports_writes_analysis_gate_journal_and_metrics(self):
        import tempfile
        from pathlib import Path
        from mca_harness import app, store
        from tests.report_stub import freeze_demo_run, offline_report_writer

        with tempfile.TemporaryDirectory() as tmp, offline_report_writer():
            target = freeze_demo_run(Path(tmp))
            run_id = "R-DEMO-FIX"
            with store.Store(target / "ledger.sqlite", read_only=True) as ledger:
                accepted = ledger.list_claims_by_run(run_id, status="accepted")
            result = app.generate_reports(target)
            reports = Path(result["reports_dir"])
            self.assertTrue((reports / "run_journal.jsonl").exists())
            self.assertTrue((reports / "metrics.json").exists())
            self.assertTrue((reports / "analysis.json").exists())
            self.assertEqual({path.name for path in reports.glob("*.md")}, {"summary.md", "report.md"})
            manifest = json.loads((reports / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["validation"]["ok"])
            self.assertGreater(manifest["validation"]["journal_entries"], 0)
            self.assertIn("journal", manifest["files"])
            self.assertIn("metrics", manifest["files"])
            self.assertIn("analysis_json", manifest["files"])
            metrics = json.loads((reports / "metrics.json").read_text(encoding="utf-8"))
            self.assertEqual(metrics["run_id"], run_id)
            self.assertGreater(len(accepted), 0)
            self.assertEqual(metrics["accepted_claims"], len(accepted))
            journal = (reports / "run_journal.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertGreater(len(journal), 0)
            first = json.loads(journal[0])
            self.assertIn("event_id", first)
            self.assertIn("event_type", first)

    def test_publish_validator_rejects_unknown_claim_id(self):
        from mca_harness.reporting.publish import validate_report_text
        from tests.test_acceptance import AcceptanceBase

        class _Case(AcceptanceBase):
            def runTest(self):
                self.add_entity()

        case = _Case()
        case.setUp()
        try:
            entity, opportunity = case.add_entity()
            claims = case.ledger.list_claims(opportunity.opportunity_id, case.run.run_id)
            text = "\n".join(f"## {i}. x" for i in range(1, 9)) + "\nC-NOT-EXIST-999"
            result = validate_report_text(text, claims=claims, config=case.config,
                                          track="academic")
            self.assertFalse(result["ok"])
            self.assertTrue(any("不存在的证据" in error for error in result["errors"]))
        finally:
            case.tearDown()


class LlmPlannerContextTests(AcceptanceBase):
    def test_llm_prompt_uses_budgeted_context(self):
        from mca_harness.runtime.planner import LlmPlanner
        entity, opportunity = self.add_entity()
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="planning",
            round_index=0, gaps=[], claims=[], documents=[], observations=[], tasks=[],
            config=self.config, cards_remaining=2, rounds_remaining=2,
            requests_remaining=40, requests_used=0)
        planner = LlmPlanner(self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"))
        captured = {}

        def fake_chat(system, user):
            captured["user"] = user
            return {"actions": [{"action": "finish", "stop_reason": "S_REVIEWABLE"}]}

        planner._chat = fake_chat
        proposals = planner.propose_actions(context)
        self.assertTrue(proposals)
        self.assertIn("context_meta", captured["user"])
        self.assertIn("available_cards", captured["user"])
        self.assertLessEqual(len(captured["user"]), 40000)


class ReActRunnerIntegrationTests(AcceptanceBase):
    def test_react_policy_drives_a_real_offline_opportunity(self):
        from mca_harness.runtime.runner import ResearchRunner
        from mca_harness.tools import build_registry
        entity, opportunity = self.add_entity(
            name="中国科学院物理研究所", unit="中国科学院物理研究所")
        registry = build_registry(self.config, self.config.policy, self.ledger,
                                  offline_only=True)
        planner = ReActPlanner(
            self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"),
            fallback=HeuristicPlanner(self.config), max_actions=2)
        calls = {"plan": 0, "read": 0}

        def fake_chat(system, user):
            if "规划" in system or "决策" in system:
                calls["plan"] += 1
                if calls["plan"] == 1:
                    return {"decision_summary": "材料研究方向待核，先定位同一作者的论文",
                            "actions": [{
                        "action": "search",
                        "card_id": "Q02",
                        "target_gap": "方向",
                        "decision_summary": "先锁定实验方法\nAPI_KEY=sk-test-log-secret",
                        "tool": "search_papers",
                        "params": {"query": "高通量材料", "sources": ["S03"],
                                   "max_results": 3, "filters": {}},
                        "rationale_tags": ["react"],
                    }]}
                return {"actions": [{"action": "finish",
                                      "stop_reason": "S_REVIEWABLE"}]}
            calls["read"] += 1
            return {"claims": []}

        planner._chat = fake_chat
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=registry, planner=planner, max_rounds=2)
        result = runner.run_opportunity(opportunity.opportunity_id)
        self.assertIn(result.stop_reason, ("S_REVIEWABLE", "S_NO_NEW_FACT",
                                           "S_REPEAT_SOURCE", "S_REVIEW_REQUESTED"))
        self.assertGreaterEqual(calls["plan"], 1)
        self.assertGreater(result.observations, 0)
        events = self.ledger.list_events(self.run.run_id)
        event_types = {event.get("event_type") for event in events}
        self.assertIn("plan_proposed", event_types)
        self.assertIn("model_call_started", event_types)
        self.assertIn("tool_call_started", event_types)
        plan = next(event["payload"] for event in events if event["event_type"] == "plan_proposed")
        self.assertEqual(plan["decision_summary"], "材料研究方向待核，先定位同一作者的论文")
        action = next(action for action in plan["actions"] if action["card_id"] == "Q02")
        self.assertIn("先锁定实验方法", action["decision_summary"])
        self.assertNotIn("sk-test-log-secret", action["decision_summary"])
        self.assertNotIn("\n", action["decision_summary"])
        score_event = next(event["payload"] for event in events if event["event_type"] == "score")
        self.assertEqual(score_event["stop_reason"], result.stop_reason)
        self.assertGreater(score_event["requests_used"], 0)


class ReActDefaultTests(AcceptanceBase):
    def test_react_is_default_when_configured(self):
        self.assertTrue(bool(self.config.thresholds.get("agent", {}).get("react_enabled")))

    def test_default_batch_degrades_to_heuristic_without_llm(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from mca_harness import app
        from mca_harness import config as config_mod
        from mca_harness.errors import ConfigError
        from mca_harness.store import open_store
        root = Path(__file__).resolve().parents[1]
        clean_env = {key: value for key, value in os.environ.items()
                     if not key.startswith("MCA_LLM_")}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, clean_env, clear=True):
            info = app.create_run(inputs=[root / "fixtures" / "demo_academic.csv"],
                                  track="academic", cutoff="2026-11-25",
                                  run_id="R-DEFAULT-REACT", out_dir=tmp)
            result = app.run_batch(Path(info["run_dir"]), offline=True)
            self.assertIn(result["status"], ("partial", "frozen"))
            ledger = open_store(Path(info["run_dir"]) / "ledger.sqlite")
            events = ledger.list_events("R-DEFAULT-REACT")
            ledger.close()
            self.assertTrue(any(event.get("event_type") == "agent_fallback"
                                for event in events))
            self.assertTrue(any("react" in str(event.get("payload", {}))
                                for event in events
                                if event.get("event_type") == "agent_fallback"))
            with self.assertRaises(ConfigError):
                app.run_batch(Path(info["run_dir"]), offline=True, use_react=True)


class AcademicCoverageTests(AcceptanceBase):
    def test_first_round_covers_identity_methods_and_reserves_followup_cards(self):
        entity, opportunity = self.add_entity()
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="planning",
            round_index=0, gaps=[], claims=[], documents=[], observations=[],
            tasks=[], config=self.config, cards_remaining=8, rounds_remaining=3,
            requests_remaining=40, requests_used=0)
        actions = HeuristicPlanner(self.config).propose_actions(context)
        cards = [a.card_id for a in actions]
        # 首轮先锁身份与方法边界，并为首轮之外的补查轮预留卡（默认预留 2 张）。
        self.assertEqual([c.card_id for c in context.available_cards[:4]],
                         ["Q01", "Q02", "Q03", "Q04"])
        self.assertEqual(len(cards), first_round_issue_limit(self.config))
        self.assertLess(len(cards), 6)
        # 预留的卡必须真的能在补查轮出现，否则"预留"等于丢弃。
        tried = [domain.QueryTask(task_id=f"T-{card_id}", run_id=self.run.run_id,
                                  opportunity_id=opportunity.opportunity_id,
                                  card_id=card_id, target_gap=card_id,
                                  tool="search_records")
                 for card_id in ("Q01", "Q02", "Q03", "Q04")]
        followup = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check",
            round_index=1, gaps=[], claims=[], documents=[], observations=[],
            tasks=tried, config=self.config, cards_remaining=4, rounds_remaining=2,
            requests_remaining=40, requests_used=4)
        available = [card.card_id for card in followup.available_cards]
        self.assertIn("Q05", available)
        self.assertIn("Q06", available)
        self.assertNotIn("Q01", available)

    def test_first_round_issue_limit_follows_reserve_setting(self):
        budgets = {"cards_per_opportunity_first_round": 6, "first_round_reserve_cards": 2}
        stub = SimpleNamespace(thresholds=SimpleNamespace(budgets=budgets))
        self.assertEqual(first_round_issue_limit(stub), 4)
        budgets["first_round_reserve_cards"] = 0
        self.assertEqual(first_round_issue_limit(stub), 6)
        budgets["first_round_reserve_cards"] = 99
        self.assertEqual(first_round_issue_limit(stub), 1)


class HostCoverageTests(AcceptanceBase):
    def test_planner_sees_when_input_already_binds_the_academic_subject(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学", identity="pending")
        tried = [domain.QueryTask("T-Q01", self.run.run_id, opportunity.opportunity_id,
                                  "Q01", "官网入口", "search_records")]
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check", round_index=1,
            gaps=[], claims=[], documents=[], observations=[], tasks=tried, config=self.config,
            cards_remaining=4, rounds_remaining=2, requests_remaining=20, requests_used=2)
        self.assertTrue(pack_planning_context(context)["entity"]["target_bound_by_input"])
        unclear = replace(context, entity=replace(entity, identity_status="ambiguous"))
        self.assertFalse(pack_planning_context(unclear)["entity"]["target_bound_by_input"])

    def test_deferred_academic_cards_get_the_remaining_slots_before_general_gaps(self):
        entity, opportunity = self.add_entity()
        tried = [domain.QueryTask(f"T-{card}", self.run.run_id, opportunity.opportunity_id,
                                  card, card, "search_records")
                 for card in ("Q01", "Q02", "Q03", "Q04", "Q15", "Q28", "READ")]
        gap = domain.Gap("G-1", self.run.run_id, opportunity.opportunity_id,
                         "G_ACADEMIC_ASSOCIATION", "待补原件", suggested_cards=("Q26", "Q30"))
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check", round_index=1,
            gaps=[gap], claims=[], documents=[], observations=[], tasks=tried, config=self.config,
            cards_remaining=2, rounds_remaining=2, requests_remaining=20, requests_used=16)
        self.assertEqual(context.card_ids(), ["Q05", "Q06"])
        self.assertEqual(context.budget.cards_used, 6)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        unrelated = domain.ActionProposal(domain.ActionName.SEARCH, card_id="Q30", tool="search_records")
        actions = runner._ensure_deferred_academic_coverage(context, [unrelated], now=NOW)
        self.assertEqual([action.card_id for action in actions[:2]], ["Q05", "Q06"])
        self.assertTrue(all(entity.canonical_name in action.params["query"] for action in actions[:2]))

    def test_academic_window_lookup_executes_alongside_a_competing_gap_search(self):
        from mca_harness.tools import build_registry
        from mca_harness.tools.connectors.base import HttpResponse
        from mca_harness.tools.connectors.bocha import BochaSearchConnector

        unit = "示例材料研究所"
        instrument = "激光晶体生长炉"
        cases = (
            ("Q05已尝试", ("Q05",), domain.WindowStatus.UNKNOWN, False, True),
            ("与Q05同轮", (), domain.WindowStatus.UNKNOWN, False, True),
            ("已有窗口", ("Q05",), domain.WindowStatus.INTENT, False, False),
            ("已有Q14", ("Q05", "Q14"), domain.WindowStatus.UNKNOWN, False, False),
            ("离线运行", ("Q05",), domain.WindowStatus.UNKNOWN, True, False),
        )
        for label, extra_cards, status, offline, expect_procurement in cases:
            with self.subTest(label=label):
                entity, opportunity = self.add_entity(unit=unit, attrs={"instrument": instrument})
                opportunity.window_status = status
                self.ledger.update_opportunity(opportunity)
                for card in ("Q01", "Q02", "Q03", "Q04", "Q06", *extra_cards):
                    self.ledger.add_task(domain.QueryTask(
                        f"T-{opportunity.opportunity_id}-{card}", self.run.run_id,
                        opportunity.opportunity_id, card, card, "search_records",
                        idempotency_key=f"{opportunity.opportunity_id}-{card}", status=domain.TaskStatus.DONE,
                    ))
                self.ledger.save_gaps([domain.Gap(
                    f"G-{opportunity.opportunity_id}", self.run.run_id, opportunity.opportunity_id,
                    "G_WINDOW_UNKNOWN", "采购窗口待核", suggested_cards=("Q14",),
                )])
                quote = f"{entity.canonical_name}任{unit}研究员。"
                document = self.add_document(text=quote, doc_type=domain.DocType.NEWS, source_id="S29",
                                             url=f"https://test.edu.cn/{opportunity.opportunity_id}.html")
                self.ledger.add_claim(domain.Claim(
                    f"C-{opportunity.opportunity_id}", self.run.run_id, opportunity.opportunity_id,
                    entity.entity_id, "DIR-IDENTITY", domain.Dimension.DIRECTION, quote, quote,
                    "正文", document.document_id, source_id="S29", applicable_unit=unit,
                    fact_class="direction.identity", status=domain.ClaimStatus.ACCEPTED,
                ))
                search = domain.ActionProposal(
                    domain.ActionName.SEARCH, target_gap="核对晶体项目验收", card_id="Q26", tool="search_records",
                    params={"query": f"{entity.canonical_name} {unit} 晶体项目验收", "sources": ["S29"]},
                )
                executed = []
                procurement_queries = []

                def transport(request):
                    procurement_queries.append(json.loads(request.body)["query"])
                    return HttpResponse(200, b'{"data":{"webPages":{"value":[]}}}')

                registry = build_registry(
                    self.config, self.config.policy, None,
                    extra_connectors={"bocha": BochaSearchConnector(api_key="fixture-key", transport=transport)},
                )

                def execute(task, current_opportunity, current_entity, *, now):
                    executed.append(task)
                    if task.card_id == "Q14":
                        return registry.execute(task, current_opportunity, current_entity, now=now)
                    return ExecutionResult(domain.ToolObservation(
                        f"O-{task.task_id}", task.run_id, task.opportunity_id, task.task_id, task.tool,
                        status=domain.ObsStatus.EMPTY, request_count=1, created_at=now,
                    ))

                def prefer_competing_gap(_run, _opportunity, _round, options, *_args, **_kwargs):
                    selected = tuple(option.option_id for option in options if option.card_id == "Q26")
                    return selected, {}

                runner = ResearchRunner(
                    config=legacy_q_config(self.config), store=self.ledger,
                    registry=SimpleNamespace(offline_only=offline, execute=execute),
                    planner=SimpleNamespace(name="heuristic", propose_actions=lambda _context: [search]),
                )
                runner._select_evidence_step = prefer_competing_gap
                errors = []
                runner._round(self.run, opportunity, entity, 1, now=NOW, errors=errors)
                self.assertFalse(errors)
                self.assertIn("Q26", [task.card_id for task in executed])
                self.assertEqual(any(task.card_id == "Q05" for task in executed), "Q05" not in extra_cards)
                notices = [task for task in executed if task.card_id == "Q14"]
                self.assertEqual(len(notices), int(expect_procurement))
                if notices:
                    self.assertEqual(notices[0].sources, ("S29",))
                self.assertEqual(procurement_queries,
                                 [f'"{unit}" {instrument} 招标公告'] if expect_procurement else [])

    def test_model_narrow_plan_is_merged_with_first_round_baseline(self):
        from mca_harness.domain import ActionName, ActionProposal
        from mca_harness.runtime.runner import ResearchRunner
        entity, opportunity = self.add_entity()
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="planning",
            round_index=0, gaps=[], claims=[], documents=[], observations=[],
            tasks=[], config=self.config, cards_remaining=8, rounds_remaining=3,
            requests_remaining=40, requests_used=0)

        class NarrowPlanner:
            name = "fake-react"
            fallback = HeuristicPlanner(self.config)

            def propose_actions(self, ctx):
                return [ActionProposal(action=ActionName.SEARCH, card_id=card_id,
                                       tool="search_records", params={"query": "精确查询"})
                        for card_id in ("Q05", "Q26")]

        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=object(), planner=NarrowPlanner())
        merged = runner._ensure_first_round_coverage(
            self.run.run_id, opportunity, context, NarrowPlanner().propose_actions(context),
            round_index=0, now=NOW)
        cards = [p.card_id for p in merged]
        # 首轮只发未预留的卡；模型点名但被预留的 Q05 仍按原查询保留，
        # 其余预留卡（Q06）留到补查轮。
        for card_id in ("Q01", "Q02", "Q03", "Q04"):
            self.assertIn(card_id, cards)
        self.assertNotIn("Q06", cards)
        self.assertIn("Q26", cards)
        self.assertEqual(next(p.params["query"] for p in merged if p.card_id == "Q05"), "精确查询")


class SiteOpportunityHostTests(AcceptanceBase):
    SITE_HOST = "materials-fixture.example"
    GOV_HOST = "procurement-fixture.gov.cn"

    def setUp(self):
        super().setUp()
        original_source = self.config.sources["S36"]
        policy = replace(self.config.policy, raw={
            **self.config.policy.raw,
            "allowed_domains": (*self.config.policy.allowed_domains, self.SITE_HOST, self.GOV_HOST),
        })
        self.config = replace(self.config, policy=policy, sources={
            **self.config.sources,
            "S36": replace(original_source, url=f"https://{self.SITE_HOST}/search", supports={}),
        })
        self.entity, self.parent = self.add_entity(
            track=domain.Track.INDUSTRY, name="样本新材科技集团有限公司",
            unit="样本新材集团", opp_type="group_research")

    def _company_article(self, slug, unit, *, text, mention="", publish_date="2026-05-12",
                         access_level=domain.AccessLevel.ARTICLE_TEXT):
        document = self.add_document(
            text=text, title="新材料试验进展", publisher=self.entity.canonical_name,
            doc_type=domain.DocType.NEWS, source_id="S36", access_level=access_level,
            publish_date=publish_date, url=f"https://{self.SITE_HOST}/news/{slug}")
        item = domain.ObservationItem(
            item_id=slug, title=f"{unit} 实验条件升级", url=document.url, source_id=document.source_id,
            snippet=f"{unit}公开开展材料试验。", publish_date="2026-05-12", identifiers={
                "discovery_route": "official_company_article", "entity_site": True,
                "candidate_execution_unit": unit,
                "candidate_execution_unit_mentions": [mention] if mention else [],
            })
        return document, item

    def _record_company_search(self, label, records):
        self._record_observation(label, "search_records", items=tuple(item for _, item in records))

    def _record_observation(self, label, tool, *, items=(), documents=()):
        self.ledger.record_observation(domain.ToolObservation(
            observation_id=f"TO-{label}-{tool}", run_id=self.run.run_id,
            opportunity_id=self.parent.opportunity_id, task_id=f"QT-{label}-{tool}", tool=tool,
            items=items, document_ids=tuple(document.document_id for document in documents),
            created_at=NOW))

    def _originals(self):
        return [
            self._company_article("north", "北岬中试基地", text="北岬中试基地开展粉体样品试验。"),
            self._company_article("south", "南湾材料检测中心", mention="南湾检测中心",
                                  text="南湾检测中心承担新材料的检测工作。"),
        ]

    def _children(self):
        return {child.execution_unit: child for child in self.ledger.list_opportunities(self.run.run_id)
                if child.parent_opportunity_id == self.parent.opportunity_id}

    def test_only_dated_originals_with_attributed_unit_create_children(self):
        originals = self._originals()
        rejected = [
            self._company_article("undated", "东港实验基地", text="东港实验基地完成设备调试。",
                                  publish_date=None),
            self._company_article("absent", "西陆实验基地", text="集团持续推动材料试验。"),
            self._company_article("abstract", "河谷材料实验室", text="河谷材料实验室改进检测流程。",
                                  access_level=domain.AccessLevel.ABSTRACT),
        ]
        contracts = [self.add_document(
            text=body, title=title, doc_type=domain.DocType.PROCUREMENT_NOTICE, source_id="S29",
            url=f"https://{self.GOV_HOST}/contracts/{index}")
            for index, (title, body) in enumerate((
                ("云坪中试基地的检测服务合同", "采购人：博屿材料有限公司云坪中试基地。"
                 f"参考资料由{self.entity.canonical_name}公开。"),
                ("匿名采购人设备验收合同", "买方未公开，石湾试验基地仅为项目地址。"),
            ))]
        self._record_company_search("candidates", originals + rejected)
        self._record_observation("rejected", "read_document",
                                 documents=[document for document, _ in rejected] + contracts)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        runner._discover_site_opportunities(self.run, self.parent, self.entity, now=NOW)
        self.assertEqual(self._children(), {})

        self._record_observation("originals", "read_document",
                                 documents=[document for document, _ in originals])
        runner._discover_site_opportunities(self.run, self.parent, self.entity, now=NOW)
        children = self._children()
        self.assertEqual(set(children), {"北岬中试基地", "南湾材料检测中心"})
        self.assertEqual({child.origin_document_id for child in children.values()},
                         {document.document_id for document, _ in originals})
        self.assertEqual(children["南湾材料检测中心"].unit_aliases, ("南湾检测中心",))
        for unit, child in children.items():
            self.assertEqual(child.site, unit)
            self.assertEqual(child.entity_id, self.entity.entity_id)
            self.assertEqual(child.opportunity_type, "site_research")
        runner._discover_site_opportunities(self.run, self.parent, self.entity, now=NOW)
        self.assertEqual(self._children(), children)
        self.assertEqual(len(self.ledger.list_opportunities(self.run.run_id)), 3)

    def test_recovers_the_project_name_from_the_original_heading(self):
        project = "低碳耐蚀粉体连续制备中试平台"
        heading = f"团队召开{project}项目协调会"
        document, item = self._company_article(
            "truncated", "东岬试验基地", text=f"{heading}\n东岬试验基地已启动工程建设。")
        item.title = heading[:-2] + "..."
        self._record_company_search("truncated", [(document, item)])
        self._record_observation("truncated", "read_document", documents=[document])
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        runner._discover_site_opportunities(self.run, self.parent, self.entity, now=NOW)
        self.assertEqual(self._children()["东岬试验基地"].title, project)

    def _run_with_originals(self, **options):
        records = self._originals()
        documents = {document.url: document for document, _ in records}
        self._record_company_search("batch", records)
        self._record_observation("batch", "read_document", documents=list(documents.values()))
        self.assertEqual(self._children(), {})

        class FinishPlanner(HeuristicPlanner):
            def propose_actions(self, ctx):
                return [domain.ActionProposal(action=domain.ActionName.FINISH)]

            def propose_claims(self, ctx):
                return []

        ledger = self.ledger

        class OriginalRegistry:
            def execute(self, task, opportunity, entity, *, now):
                document = documents[task.params["url"]]
                return ExecutionResult(
                    observation=domain.ToolObservation(
                        observation_id=f"TO-{task.task_id}", run_id=task.run_id,
                        opportunity_id=opportunity.opportunity_id, task_id=task.task_id,
                        tool=task.tool, document_ids=(document.document_id,), created_at=now),
                    documents=(document,),
                    texts={document.document_id: ledger.get_document_text(document.document_id)},
                )

        runner = ResearchRunner(config=self.config, store=self.ledger, registry=OriginalRegistry(),
                                planner=FinishPlanner(self.config), clock=lambda: NOW, max_rounds=1)
        return runner.run_batch(self.run.run_id, **options)

    def test_default_batch_executes_each_new_child_and_reads_its_own_original(self):
        batch = self._run_with_originals()
        children = self._children()
        self.assertEqual(len(children), 2)
        self.assertEqual({result.opportunity_id for result in batch.opportunities},
                         {self.parent.opportunity_id, *(child.opportunity_id for child in children.values())})
        for child in children.values():
            child_id = child.opportunity_id
            observations = self.ledger.list_observations(self.run.run_id, child_id)
            self.assertEqual([(obs.tool, obs.document_ids) for obs in observations],
                             [("read_document", (child.origin_document_id,))])
            self.assertIn(child_id, batch.scores)

    def test_batch_limit_retains_new_child_without_executing_it(self):
        batch = self._run_with_originals(max_opportunities=2)
        children = self._children()
        self.assertEqual(len(children), 2)
        self.assertEqual(len(batch.opportunities), 2)
        started = {result.opportunity_id for result in batch.opportunities}
        self.assertIn(self.parent.opportunity_id, started)
        pending = [child for child in children.values() if child.opportunity_id not in started]
        self.assertEqual(len(pending), 1)
        self.assertIs(pending[0].research_status, domain.ResearchStatus.QUEUED)
        self.assertIsNone(self.ledger.get_score(pending[0].opportunity_id, self.run.run_id))
        self.assertEqual(self.ledger.list_observations(self.run.run_id, pending[0].opportunity_id), [])


class FollowupQueryTests(AcceptanceBase):
    def test_empty_author_search_retries_before_broad_searches_and_reuses_doi_original(self):
        from unittest.mock import patch

        entity, opportunity = self.add_entity(name="冯国瑞", unit="太原理工大学")
        doi = "10.3390/app16104749"
        publisher_url = "https://www.mdpi.com/2076-3417/16/10/4749"
        text = "实验方法：用万能试验机开展不同批次水泥基试样的抗压测试。"
        paper = self.add_document(text=text, title="水泥基试样力学试验", url=publisher_url,
                                  source_id="S39", publish_date="2026-05-01")
        paper.identifiers["doi"] = doi
        calls = []
        ledger = self.ledger

        class NarrowPlanner(HeuristicPlanner):
            def propose_actions(self, ctx):
                card_id = "Q02" if ctx.round_index == 0 else "Q30"
                return [self.search_for_card(self.config.cards[card_id], ctx)]

            def propose_claims(self, ctx):
                return []

        class ReplayRegistry:
            def execute(self, task, opportunity, entity, *, now):
                calls.append(task)
                ledger.add_budget(task.run_id, opportunity.opportunity_id, "requests", 1)
                filters = task.params.get("filters", {})
                items, documents = (), ()
                status = domain.ObsStatus.EMPTY
                if filters.get("doi") == doi:
                    items = (domain.ObservationItem("P-PUBLISHER", paper.title, f"https://api.crossref.org/works/{doi}",
                             source_id="S39", publish_date="2026-05-01", doc_type=domain.DocType.PAPER,
                             identifiers={"doi": doi}),)
                elif task.params.get("author_retry"):
                    items = (domain.ObservationItem("P-INDEX", paper.title, "https://api.openalex.org/works/W0001",
                             source_id="S03", publish_date="2026-05-01", doc_type=domain.DocType.PAPER,
                             identifiers={"doi": doi, "author_affiliation_status": "matched"}),)
                elif task.card_id == "Q02":
                    status = domain.ObsStatus.UNKNOWN_EMPTY
                elif task.params.get("document_ref") == doi:
                    documents = (paper,)
                observation = domain.ToolObservation(
                    f"TO-{task.task_id}", task.run_id, opportunity.opportunity_id, task.task_id, task.tool,
                    status=domain.ObsStatus.OK if items or documents else status,
                    items=items, actual_params=task.params, request_count=1,
                    document_ids=tuple(d.document_id for d in documents), created_at=now,
                )
                return ExecutionResult(observation, documents, {paper.document_id: text} if documents else {})

        config = legacy_q_config(self.config)
        runner = ResearchRunner(config=config, store=ledger, registry=ReplayRegistry(),
                                planner=NarrowPlanner(config), clock=lambda: NOW, max_workers=1)
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name", return_value="Guorui Feng"):
            runner.run_opportunity(opportunity.opportunity_id)
        initial, retry = (task for task in calls if task.card_id == "Q02")
        self.assertEqual(retry.params["retry_of"], initial.task_id)
        self.assertEqual(retry.params["filters"]["author_name"], "Guorui Feng")
        self.assertEqual(retry.params["filters"]["institution"], "太原理工大学")
        self.assertLess(calls.index(retry), next(i for i, task in enumerate(calls) if task.card_id == "Q30"))
        self.assertEqual(sum(task.params.get("document_ref") == doi for task in calls), 1)
        self.assertNotIn("Guorui Feng", ledger.get_entity(entity.entity_id, self.run.run_id).aliases)

    def test_another_university_original_can_trigger_the_funding_publisher(self):
        entity, opportunity = self.add_entity(name="陈某", unit="其他材料大学")
        project = "用于透明薄膜的新型机械性能测试"
        original = self.add_document(
            text=f"其他材料大学科研课题，2025 陈某 北京市科技计划项目 {project}",
            title="其他材料大学科研课题", source_id="S29",
            url="https://materials-fixture.edu.cn/project/index.html",
            doc_type=domain.DocType.NEWS, access_level=domain.AccessLevel.ARTICLE_TEXT)
        original.identifiers["project_rows"] = [
            {"title": "不相关的合金配方制备和测试", "leader": "周某", "year": "2025"},
            {"title": project, "leader": "陈某", "program": "北京市科技计划项目", "year": "2025"},
        ]
        result = ExecutionResult(observation=domain.ToolObservation(
            "TO-PROJECT", self.run.run_id, opportunity.opportunity_id, "QT-PROJECT", "read_document"),
            documents=(original,), texts={original.document_id: self.ledger.get_document_text(original.document_id)})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        tasks = runner._followup_search_tasks([result], self.run, opportunity, entity, now=NOW)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].sources, ("S38", "S29"))
        self.assertEqual(tasks[0].params["filters"]["project_title"], project)
        self.assertEqual(tasks[0].params["filters"]["origin_document_id"], original.document_id)

    def test_bocha_snippet_with_project_id_creates_exact_query(self):
        from types import SimpleNamespace
        from mca_harness.runtime.runner import ResearchRunner
        entity, opportunity = self.add_entity(name="张三", unit="中南大学")
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=object())
        observation = SimpleNamespace(items=[SimpleNamespace(
            source_id="S29", title="2025年湖南省重点研发计划立项",
            snippet="项目编号 2025JK2013 负责人 张三 承担单位 中南大学。"
                    "项目编号 2025JK2014 负责人 李四。张三咨询电话 12345678。"
                    "张三和李四的项目编号为 91016021 和 11072003。")])
        execution = SimpleNamespace(observation=observation)
        tasks = runner._followup_search_tasks([execution], self.run, opportunity,
                                              entity, now=NOW)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].card_id, "Q05")
        self.assertIn("2025JK2013", tasks[0].params["query"])
        self.assertEqual(tasks[0].sources, ("S29",))
        self.assertEqual(runner._followup_search_tasks([execution], self.run, opportunity,
                                                      entity, now=NOW), [])


class ConcurrentReadingTests(AcceptanceBase):
    def test_parallel_reading_timeline_keeps_summary_with_its_original(self):
        from io import StringIO
        from threading import Barrier, Event as ThreadEvent
        from unittest.mock import patch

        from mca_harness.events import EventBus, EventType
        from mca_harness.printer import StdoutPrinter
        from mca_harness.runtime.react import ArticleReading

        entity, opportunity = self.add_entity()
        bus, stream = EventBus(), StringIO()
        self.ledger.set_event_bus(bus)
        executions = []
        summaries = {"QT-CONC-0": "发现公告列出试验单位", "QT-CONC-1": "发现附件列出设备参数"}
        for index, title in enumerate(("测试公告", "设备附件")):
            text = f"{title}：虚构验收资料，仅用于验证事件关联。"
            doc = self.add_document(title=title, text=text)
            task = domain.QueryTask(f"QT-CONC-{index}", self.run.run_id, opportunity.opportunity_id,
                                    "READ", f"核对{title}", "read_document", idempotency_key=title)
            self.ledger.add_task(task)
            obs = domain.ToolObservation(f"TO-CONC-{index}", self.run.run_id, opportunity.opportunity_id,
                                         task.task_id, task.tool, document_ids=(doc.document_id,))
            executions.append(ExecutionResult(obs, (doc,), {doc.document_id: text}))

        both_reading, fast_finished = Barrier(2), ThreadEvent()

        def observe(event):
            if event.event_type is EventType.MODEL_CALL_FINISHED and event.task_id == "QT-CONC-1":
                fast_finished.set()

        class ParallelPlanner:
            name = "fixture-model"

            def inspect_article(self, ctx, *, allow_additional_read):
                both_reading.wait(timeout=5)
                task_id = ctx.observation.task_id
                if task_id == "QT-CONC-0" and not fast_finished.wait(timeout=5):
                    raise AssertionError("the other reading did not finish")
                return ArticleReading(decision_summary=summaries[task_id])

        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=object(), planner=ParallelPlanner())
        bus.subscribe(observe)
        with StdoutPrinter(bus, stream=stream), patch.dict("os.environ", {"MCA_LLM_READING_CONCURRENCY": "2"}):
            decisions = runner._claims_for_executions(self.run, opportunity, entity, executions, now=NOW)
            self.assertEqual(decisions, [[], []])
            for execution, batch in zip(executions, decisions):
                runner._persist_execution(execution, batch, self.run, opportunity, 0, now=NOW)

        events = self.ledger.list_events(self.run.run_id)
        starts = [event for event in events if event["event_type"] == "model_call_started"]
        finishes = [event for event in events if event["event_type"] == "model_call_finished"]
        self.assertCountEqual([event["task_id"] for event in starts], summaries.keys())
        self.assertEqual([event["task_id"] for event in finishes], ["QT-CONC-1", "QT-CONC-0"])
        self.assertEqual([obs.task_id for obs in self.ledger.list_observations(self.run.run_id,
                                                                            opportunity.opportunity_id)],
                         ["QT-CONC-0", "QT-CONC-1"])
        for execution in executions:
            obs, (doc,) = execution.observation, execution.documents
            event = next(event for event in finishes if event["task_id"] == obs.task_id)
            self.assertEqual(event["payload"]["observation_id"], obs.observation_id)
            self.assertEqual(event["payload"]["document_refs"], [f"{doc.document_id} {doc.title}"])
            self.assertEqual(event["payload"]["decision_summary"], summaries[obs.task_id])
            self.assertIn(f"{doc.document_id} {doc.title}\n  发现    {summaries[obs.task_id]}", stream.getvalue())

    def test_reading_finishes_or_cancels_with_the_original_task_scope(self):
        from io import StringIO

        from mca_harness.events import EventBus
        from mca_harness.printer import StdoutPrinter
        from mca_harness.runtime.async_runtime import ModelBudgetExceeded, RunCancelled

        entity, opportunity = self.add_entity()
        doc = self.add_document(title="测试公告", text="报告待复核。")
        obs = domain.ToolObservation("TO-READ", self.run.run_id, opportunity.opportunity_id,
                                     "QT-READ", "read_document", document_ids=(doc.document_id,))
        context = build_reading_context(run=self.run, opportunity=opportunity, entity=entity,
            observation=obs, documents={doc.document_id: doc}, texts={doc.document_id: "报告待复核。"},
            claims=[], question="核对测试方")
        bus = EventBus()
        self.ledger.set_event_bus(bus)
        for error, events, terminal_text in (
            (ModelBudgetExceeded(2, 2), ["model_call_finished", "llm_fallback"], "改用规则提取"),
            (TimeoutError("连接超时，请求详情不进终端"), ["model_call_finished"], "调用异常"),
            (RunCancelled("验收取消"), ["model_call_cancelled"], "验收取消"),
        ):
            with self.subTest(error=type(error).__name__):
                def fail(_context):
                    raise error

                planner = SimpleNamespace(name="fixture-model", propose_claims=fail,
                                          fallback=SimpleNamespace(propose_claims=lambda _: []))
                runner = ResearchRunner(config=self.config, store=self.ledger,
                                        registry=object(), planner=planner)
                seen, stream = [], StringIO()
                unsubscribe = bus.subscribe(seen.append)
                try:
                    with StdoutPrinter(bus, stream=stream):
                        if isinstance(error, RunCancelled):
                            with self.assertRaises(RunCancelled):
                                runner._read_original(context, allow_additional=False, now=NOW)
                        else:
                            self.assertEqual(runner._read_original(context, allow_additional=False, now=NOW), ([], {}))
                finally:
                    unsubscribe()
                self.assertEqual([event.event_type.value for event in seen], ["model_call_started", *events])
                self.assertTrue(all((event.task_id, event.payload["observation_id"]) ==
                                    (obs.task_id, obs.observation_id) for event in seen))
                self.assertIn(terminal_text, stream.getvalue())
                self.assertNotIn("请求详情不进终端", stream.getvalue())


class RetainedEvidenceReviewTests(AcceptanceBase):
    def setUp(self):
        super().setUp()
        self.default_config = self.config
        raw = {**self.config.thresholds.raw,
               "budgets": {**self.config.thresholds.budgets, "focus_saved_q_reviews": False}}
        self.config = replace(self.config, thresholds=replace(self.config.thresholds, raw=raw))

    def _record_retained_original(self, opportunity, document):
        task = domain.QueryTask(f"T-retained-{document.document_id}", self.run.run_id, opportunity.opportunity_id,
                                "READ", "读原件", "read_document", idempotency_key=f"retained-{document.document_id}")
        self.ledger.add_task(task)
        self.ledger.record_observation(domain.ToolObservation(
            f"OBS-retained-{document.document_id}", self.run.run_id, opportunity.opportunity_id, task.task_id,
            task.tool, document_ids=(document.document_id,), request_count=0))

    def _retained_review_runner(self, opportunity, respond):
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        self.addCleanup(planner.close)

        def model(_, payload):
            planner._model_call_hook()
            return respond(json.loads(payload))

        planner._chat = model
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=_RaisingRegistry(),
                                planner=planner, clock=lambda: NOW)
        runner._install_model_budget_hook(self.run.run_id, opportunity.opportunity_id)
        return runner

    def test_review_can_recover_missing_scored_fact_and_reject_a_cross_document_quote(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY, name="示例新材有限公司",
                                               unit="示例新材有限公司")
        recorded = "示例新材有限公司的来料试样由人工上料，扫码后系统自动将样品编号写入检测文件。"
        scope = "示例新材有限公司按质检工单接收来料试样，品控室负责复核检测报告。"
        unrelated = "同批来料等待数日才开始检测，班组已多次要求扩容。"
        docs = [self.add_document(text=text, title=title, doc_type=domain.DocType.NEWS,
                                  source_id="S29", url=f"https://issuer.example.org/{index}")
                for index, (title, text) in enumerate((("现场记录", recorded), ("质量流程", scope), ("其他基地", unrelated)))]
        for i, doc in enumerate(docs[:2]):
            task = domain.QueryTask(f"T-review-{i}", self.run.run_id, opportunity.opportunity_id, "READ",
                                    "读原件", "read_document", idempotency_key=f"saved-review-{i}")
            self.ledger.add_task(task)
            observation = domain.ToolObservation(f"OBS-review-{i}", self.run.run_id, opportunity.opportunity_id,
                                                 task.task_id, task.tool, document_ids=(doc.document_id,), request_count=0)
            self.ledger.record_observation(observation)
        other = docs[-1]
        self.ledger.add_claim(domain.Claim(
            "C-too-strong", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
            "AUT-IN-USE", domain.Dimension.AUTOMATION, "检测环节已经全自动执行。", recorded,
            "正文", docs[0].document_id, applicable_unit=opportunity.execution_unit,
            status=domain.ClaimStatus.REJECTED, reason_code=domain.RC.R_ANCHOR_UNSUPPORTED))
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        self.addCleanup(planner.close)
        review_contexts = []

        def model(system, user):
            planner._model_call_hook()
            payload = json.loads(user)
            if "candidates" in payload:
                return {"reviews": [{"candidate_id": row["candidate_id"], "verdict": "supported",
                                     "reason": "原文载明扫码后的实际动作。"} for row in payload["candidates"]]}
            review_contexts.append(payload)
            originals = {row["document_id"] for row in payload["documents"]}
            self.assertEqual(originals, {doc.document_id for doc in docs[:2]})
            self.assertEqual([row["code"] for row in payload["verification_feedback"]],
                             [domain.RC.R_ANCHOR_UNSUPPORTED])
            return {
                "claims": [
                    {"judgment_key": "AUT-PARTIAL", "document_id": docs[0].document_id,
                     "fact": "扫码后自动关联样品编号与检测文件。", "quote": recorded},
                    {"judgment_key": "AUT-PARTIAL", "document_id": docs[0].document_id,
                     "fact": "自动复核检测报告。", "quote": scope},
                    {"judgment_key": "PAIN-MEASURED", "document_id": other.document_id,
                     "fact": "来料等待数日。", "quote": unrelated},
                ],
                "decision_summary": "两份材料指向来料试样流程，先核检验文件是否进入统一质控记录。",
            }

        planner._chat = model
        registry = _RaisingRegistry()
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry, planner=planner, clock=lambda: NOW)
        runner._install_model_budget_hook(self.run.run_id, opportunity.opportunity_id)
        current_docs = {doc.document_id: doc for doc in docs}
        old = runner._evaluate(opportunity, [], current_docs, cutoff=self.run.cutoff_date)
        added = runner._review_saved_evidence(self.run, opportunity, entity, old, now=NOW)
        claims = self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id, status="accepted")
        new = runner._evaluate(opportunity, claims, current_docs, cutoff=self.run.cutoff_date)
        self.assertEqual(added, 1)
        self.assertIsNone(old.dimensions["automation"].anchor)
        self.assertIsNotNone(new.dimensions["automation"].anchor)
        self.assertGreater(new.coverage, old.coverage)
        self.assertEqual((len(claims), claims[0].quote, registry.calls), (1, recorded, 0))
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, new, now=NOW), 0)
        self.assertEqual(len(review_contexts), 1)
        review = runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertIn("检验文件", review["summary"])
        self.assertEqual(runner.enforcer.budget(self.run.run_id, opportunity.opportunity_id).requests_used, 0)

    def test_review_recovers_a_supported_fact_from_a_rejected_abstract(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        method = "Radio-frequency sputtering was used to grow zinc oxide films for optical characterization."
        affiliation = "署名：Lin Hua | 作者单位：东川大学"
        abstract = self.add_document(title="氧化锌薄膜光学表征", text=f"{affiliation}\n摘要：{method}",
                                     access_level=domain.AccessLevel.ABSTRACT, url="https://paper.example.org/zno")
        originals = [self.add_document(text=f"东川大学平台第 {i} 份公开简介。", doc_type=domain.DocType.NEWS,
                                       url=f"https://campus.example.org/{i}") for i in range(4)]
        documents = {doc.document_id: doc for doc in (abstract, *originals)}
        for i, doc in enumerate(documents.values()):
            task = domain.QueryTask(f"T-abstract-{i}", self.run.run_id, opportunity.opportunity_id, "READ",
                                    "回读原件", "read_document", idempotency_key=f"abstract-review-{i}")
            self.ledger.add_task(task)
            self.ledger.record_observation(domain.ToolObservation(
                f"OBS-abstract-{i}", self.run.run_id, opportunity.opportunity_id, task.task_id, task.tool,
                document_ids=(doc.document_id,), request_count=0))
        self.ledger.add_claim(domain.Claim(
            "C-unproved", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
            "DIR-MATERIAL-TASK", domain.Dimension.DIRECTION, "林华独立完成了薄膜制备与表征。", method,
            "摘要", abstract.document_id, applicable_unit=opportunity.execution_unit,
            status=domain.ClaimStatus.REJECTED, reason_code=domain.RC.R_ANCHOR_UNSUPPORTED))

        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        self.addCleanup(planner.close)

        def model(system, user):
            planner._model_call_hook()
            payload = json.loads(user)
            if "candidates" in payload:
                return {"reviews": [{"candidate_id": payload["candidates"][0]["candidate_id"],
                                     "verdict": "supported", "reason": "同一论文明确报告了材料和方法。"}]}
            self.assertEqual(len(payload["documents"]), 4)
            row = next(doc for doc in payload["documents"] if doc["document_id"] == abstract.document_id)
            self.assertIn(method, row["text"])
            self.assertEqual(payload["verification_feedback"][0]["code"], domain.RC.R_ANCHOR_UNSUPPORTED)
            return {"claims": [{"judgment_key": "DIR-PARTIAL", "document_id": abstract.document_id,
                                "fact": "该合作论文研究氧化锌薄膜的溅射制备与光学表征。", "quote": method,
                                "additional_citations": [{"quote": affiliation}]}]}

        planner._chat = model
        registry = _RaisingRegistry()
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry, planner=planner, clock=lambda: NOW)
        runner._install_model_budget_hook(self.run.run_id, opportunity.opportunity_id)
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW), 1)
        after, _, _ = self.evaluate(entity, opportunity)
        claim, = self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id, status="accepted")
        self.assertEqual((claim.document_id, claim.validated_anchor, claim.quote), (abstract.document_id, 2, method))
        self.assertIsNone(before.dimensions["direction"].anchor)
        self.assertEqual(after.dimensions["direction"].anchor, 2)
        self.assertEqual(registry.calls, 0)

    def test_saved_review_rejects_unsupported_experiments_without_accepting_them_as_background(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        denial = "No physical experiments were performed in this work."
        simulation = "Density functional theory was used to calculate the electronic structure."
        affiliation = "署名：Lin Hua | 作者单位：东川大学"
        paper = self.add_document(text=f"{affiliation}\n{denial}\n{simulation}")
        news = self.add_document(text="东川大学公开材料研究平台简介。", doc_type=domain.DocType.NEWS,
                                 url="https://campus.example.org/platform")
        for document in (paper, news):
            self._record_retained_original(opportunity, document)
        candidates = {
            "C1": ("该论文完成了样品的实际制备。", denial, "contradicted"),
            "C2": ("该论文实测了薄膜的电导率。", simulation, "not_stated"),
            "C3": ("该论文列有林华的署名和单位。", affiliation, "background_only"),
        }

        def respond(payload):
            if "candidates" in payload:
                return {"reviews": [{"candidate_id": row["candidate_id"],
                                     "verdict": candidates[row["candidate_id"]][2]}
                                    for row in payload["candidates"]]}
            return {"claims": [{"judgment_key": "DIR-MATERIAL-TASK", "document_id": paper.document_id,
                                "fact": fact, "quote": quote} for fact, quote, _ in candidates.values()]}

        runner = self._retained_review_runner(opportunity, respond)
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, score, now=NOW), 1)
        _, claims, _ = self.evaluate(entity, opportunity)
        by_quote = {claim.quote: claim for claim in claims}
        for quote in (denial, simulation):
            self.assertEqual(by_quote[quote].reason_code, domain.RC.R_ANCHOR_UNSUPPORTED)
            self.assertIs(by_quote[quote].status, domain.ClaimStatus.REJECTED)
        self.assertIs(by_quote[affiliation].status, domain.ClaimStatus.ACCEPTED)
        self.assertIs(by_quote[affiliation].support, domain.Support.BACKGROUND)
        self.assertIsNone(by_quote[affiliation].validated_anchor)
        self.assertEqual(runner.registry.calls, 0)

    def test_saved_review_routes_valid_evidence_to_the_verifier_near_the_model_limit(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        method = "Samples were prepared by chill casting and inspected under an electron microscope."
        paper = self.add_document(text=f"署名：Lin Hua | 作者单位：东川大学\n摘要：{method}")
        news = self.add_document(text="东川大学公开材料研究平台简介。", doc_type=domain.DocType.NEWS,
                                 url="https://campus.example.org/platform")
        for document in (paper, news):
            self._record_retained_original(opportunity, document)
        model_calls = []

        def respond(payload):
            model_calls.append("semantic" if "candidates" in payload else "reading")
            return {"claims": [{"judgment_key": "DIR-MATERIAL-TASK", "document_id": paper.document_id,
                                "fact": "该论文报告了冷模铸造制样与显微观察。", "quote": method}]}

        runner = self._retained_review_runner(opportunity, respond)
        limit = runner.enforcer.model_calls_per_opportunity
        self.ledger.add_budget(self.run.run_id, opportunity.opportunity_id, "model_calls", limit - 3)
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW), 1)
        after, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(model_calls, ["reading"])
        self.assertEqual(after.dimensions["direction"].anchor, 3)
        budget = runner.enforcer.budget(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual((budget.model_calls_used, budget.requests_used, runner.registry.calls), (limit - 2, 0, 0))

    def test_single_abstract_review_leaves_a_later_packet_of_originals_available(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        quote = "This computational study did not make physical specimens."
        abstract = self.add_document(text=quote, access_level=domain.AccessLevel.ABSTRACT)
        self._record_retained_original(opportunity, abstract)
        self.ledger.add_claim(domain.Claim(
            "C-unsupported", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
            "DIR-MATERIAL-TASK", domain.Dimension.DIRECTION, "该论文制备了实物试样。", quote, "摘要",
            abstract.document_id, applicable_unit=opportunity.execution_unit, status=domain.ClaimStatus.REJECTED,
            reason_code=domain.RC.R_ANCHOR_UNSUPPORTED))
        packets = []

        def respond(payload):
            packets.append({row["document_id"] for row in payload["documents"]})
            return {"claims": [], "decision_summary": f"已核对 {len(packets[-1])} 份材料。"}

        runner = self._retained_review_runner(opportunity, respond)
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, score, now=NOW), 0)
        self.assertEqual(packets, [{abstract.document_id}])

        # The limit survives a new runner against the same ledger.
        resumed = self._retained_review_runner(opportunity, respond)
        originals = [self.add_document(text=f"东川大学第 {i} 份平台原件。", doc_type=domain.DocType.NEWS,
                                       url=f"https://campus.example.org/platform/{i}") for i in range(2)]
        self._record_retained_original(opportunity, originals[0])
        self.assertEqual(resumed._review_saved_evidence(self.run, opportunity, entity, score, now=NOW), 0)
        self.assertEqual(len(packets), 1)
        self._record_retained_original(opportunity, originals[1])
        for _ in range(2):
            self.assertEqual(resumed._review_saved_evidence(self.run, opportunity, entity, score, now=NOW), 0)
        self.assertEqual(packets, [{abstract.document_id}, {doc.document_id for doc in originals}])
        review = resumed._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(review["summary"], "已核对 2 份材料。")
        budget = resumed.enforcer.budget(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual((budget.model_calls_used, budget.requests_used, resumed.registry.calls), (2, 0, 0))

    def test_retained_review_reopens_for_novel_original_after_a_multi_document_packet(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        first = [self.add_document(text=f"东川大学第 {i} 份平台原件。", doc_type=domain.DocType.NEWS,
                                   url=f"https://campus.example.org/platform/{i}") for i in range(2)]
        packets = []

        def respond(payload):
            packets.append({row["document_id"] for row in payload["documents"]})
            self.assertIn("本轮待核问题", payload["question"])
            return {"claims": []}

        runner = self._retained_review_runner(opportunity, respond)
        score, _, _ = self.evaluate(entity, opportunity)
        for doc in first:
            self._record_retained_original(opportunity, doc)
        runner._review_saved_evidence(self.run, opportunity, entity, score, now=NOW)
        self.assertEqual(packets, [{doc.document_id for doc in first}])

        copy = replace(first[0], document_id="D-duplicate-platform", url="https://campus.example.org/duplicate")
        self.ledger.upsert_document(copy, "东川大学第 0 份平台原件。")
        self._record_retained_original(opportunity, copy)
        resumed = self._retained_review_runner(opportunity, respond)
        resumed._review_saved_evidence(self.run, opportunity, entity, score, now=NOW)
        self.assertEqual(len(packets), 1)

        later = self.add_document(text="东川大学公开登记了材料样品的实际表征工作。", doc_type=domain.DocType.NEWS,
                                  url="https://campus.example.org/lab-record")
        self._record_retained_original(opportunity, later)
        resumed._review_saved_evidence(self.run, opportunity, entity, score, now=NOW)
        resumed._review_saved_evidence(self.run, opportunity, entity, score, now=NOW)
        self.assertEqual(len(packets), 2)
        self.assertIn(later.document_id, packets[-1])
        event = resumed._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(event["new_document_ids"], [later.document_id])
        budget = resumed.enforcer.budget(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual((budget.model_calls_used, budget.requests_used, resumed.registry.calls), (2, 0, 0))

    def test_q_review_reads_the_method_and_uses_independent_study_attribution(self):
        from mca_harness.runtime.q_coverage import coverage_receipt

        self.config = self.default_config
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        doi = "10.1234/thermal"
        method = "Temperature-programmed desorption of the porous film was conducted on a calibrated analyzer."
        filler = "\n".join(f"参考目录第 {index} 项，介绍早期候选方案与论文背景。" for index in range(250))
        body = f"【正文节：Introduction】\n{filler}\n【正文节：Measurements】\n{method}"
        saved = self.add_document(text=body, source_id="S39", url="https://example.org/thermal")
        paper = replace(saved, identifiers={"doi": doi})
        self.ledger.upsert_document(paper, body)
        index = domain.ObservationItem(
            "I-thermal", "Thermal Methods", f"https://doi.org/{doi}", source_id="S03",
            doc_type=domain.DocType.PAPER,
            identifiers={"doi": doi, "author_affiliation_status": "matched",
                         "matched_author_name": "Lin Hua", "matched_institution": "东川大学"},
        )
        self.ledger.record_observation(domain.ToolObservation(
            "OBS-thermal-index", self.run.run_id, opportunity.opportunity_id, "QT-thermal-index",
            "search_papers", items=(index,),
        ))
        self._record_retained_original(opportunity, paper)
        packets = []

        def respond(payload):
            if "candidates" in payload:
                return {"reviews": [{"candidate_id": row["candidate_id"], "verdict": "supported"}
                                    for row in payload["candidates"]]}
            packets.append(payload)
            self.assertIn(paper.document_id, payload["attributed_paper_documents"])
            self.assertIn("AUT-MENTION", payload["allowed_judgments"])
            self.assertIn(method, json.dumps(payload, ensure_ascii=False))
            return {"claims": [{
                "judgment_key": "AUT-MENTION", "document_id": paper.document_id,
                "fact": "该论文在测量环节使用了程序升温脱附。", "quote": method,
                "additional_citations": [{"quote": "声称出现但正文不存在的署名行"}],
            }, {
                "judgment_key": "WIL-PROC-OPEN", "document_id": paper.document_id,
                "fact": "采购已开放。", "quote": method,
            }], "decision_summary": "论文采用了程序化表征，平台归属待核。",
                "need_leads": [{"document_id": paper.document_id, "quote": method,
                                "value": "Temperature-programmed desorption", "q_card": "Q05",
                                "signal": "可核是否有继续开展薄膜表征的项目。",
                                "verify_next": "同团队后续项目的名称、状态和执行期"}, {
                                    "document_id": paper.document_id, "quote": method,
                                    "value": "porous film", "q_card": "Q02",
                                    "signal": "据方法确认了研究主题。",
                                    "verify_next": "核同团队的后续薄膜研究论文",
                                }]}

        runner = self._retained_review_runner(opportunity, respond)
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW), 1)
        score, claims, _ = self.evaluate(entity, opportunity)
        self.assertEqual(score.dimensions["automation"].anchor, 1)
        self.assertEqual(opportunity.window_status, domain.WindowStatus.UNKNOWN)
        claim, = claims
        self.assertEqual((claim.quote, claim.review_card_id),
                         (method, packets[0]["q_card"]["id"]))
        self.assertEqual(claim.additional_citations, ())
        receipt = coverage_receipt(self.config, opportunity, entity, claims=claims,
            tasks=self.ledger.list_tasks(opportunity.opportunity_id, self.run.run_id),
            observations=self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id))
        card = next(row for row in receipt["cards"] if row["card_id"] == claim.review_card_id)
        self.assertEqual((receipt["attempted"], card["status"], card["support_dimensions"]),
                         (0, "verified", ["automation"]))
        self.assertEqual(runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
                         ["need_leads"][0]["quote"], method)
        self.ledger.save_gaps([domain.Gap(
            "G-project", self.run.run_id, opportunity.opportunity_id, "G_FIXTURE",
            "核同一主题的在研项目", domain.Dimension.PURCHASING_POWER, suggested_cards=("Q05",),
        ), domain.Gap(
            "G-direction", self.run.run_id, opportunity.opportunity_id, "G_FIXTURE",
            "核后续实物研究", domain.Dimension.DIRECTION, suggested_cards=("Q03",),
        )])
        observations = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)
        plans = {row[0]: row for row in runner._evidence_followup_specs(
            self.run, opportunity, entity, observations
        ) if row[4]["kind"] == "paper_gap_lead"}
        self.assertEqual((plans["Q05"][1], plans["Q05"][4]["quotes"]), ("S29", [method]))
        paper_plan = plans["Q02"]
        self.assertEqual((paper_plan[1], paper_plan[3], paper_plan[4]["stage"]),
                         ("S03", "porous film", "research_continuation"))
        self.assertEqual(paper_plan[5]["filters"]["institution"], entity.primary_unit)
        self.assertEqual(paper_plan[5]["filters"]["from_publication_date"], "2025-01-02")
        self.assertEqual(runner.registry.calls, 0)

    def test_q_review_restores_a_usable_saved_weak_candidate(self):
        self.config = self.default_config
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        author = "署名机构：林华 | 东川大学"
        text = "The electrolyte was circulated at a flow rate controlled by a peristaltic pump."
        doc = self.add_document(text=f"{author}\n{text}", source_id="S39")
        self._record_retained_original(opportunity, doc)
        self.ledger.add_claim(domain.Claim(
            "C-archived", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
            "AUT-MENTION", domain.Dimension.AUTOMATION, "论文报告蠕动泵控制了电解液流量。",
            text, "方法", doc.document_id, source_id="S39", applicable_unit=opportunity.execution_unit,
            fact_class="automation.mention", status=domain.ClaimStatus.GAP,
            reason_code=domain.RC.R_REVIEW_REQUIRED,
            additional_citations=(domain.CitationExcerpt(author, "署名"),),
        ))
        runner = self._retained_review_runner(opportunity, lambda _: {"claims": [], "need_leads": []})
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW), 1)
        after, claims, _ = self.evaluate(entity, opportunity)
        restored, = claims
        self.assertEqual((restored.claim_id, restored.status), ("C-archived", domain.ClaimStatus.ACCEPTED))
        self.assertEqual(restored.quote, text)
        self.assertEqual(after.dimensions["automation"].anchor, 1)
        self.assertTrue(restored.review_card_id)
        review = runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(review["recovered_claim_prior_reasons"], {"C-archived": domain.RC.R_REVIEW_REQUIRED})

    def test_q_review_reuses_the_original_for_an_unchecked_weaker_judgment(self):
        from mca_harness.runtime.reading_passages import document_passages

        self.config = self.default_config
        company = "示例新材有限公司"
        entity, opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name=company, unit=company
        )
        quote = f"{company}报告期内上线实验室自动化管理平台。"
        filler = "\n".join(f"第 {i} 项介绍软件与数字化规划。" for i in range(280))
        text = f"{company} 2025年年度报告\n{filler}\n【正文节：本期研发进展】\n{quote}"
        original = self.add_document(
            text=text, title=f"{company}年度报告", source_id="S11",
            doc_type=domain.DocType.ANNUAL_REPORT,
            url="https://static.cninfo.com.cn/finalpage/2026-04-21/fixture.pdf",
        )
        self._record_retained_original(opportunity, original)
        span = next(span for span in document_passages(original.document_id, text, {}, 4000)
                    if quote in text[span.start:span.end])
        self.ledger.log_event(self.run.run_id, "gap_check", EventType.EVIDENCE_REVIEW, {
            "review_card_id": "Q04",
            "review_keys": [
                "PAIN-RULE-ONLY", "PAIN-PARTIAL-METRIC", "PAIN-BOTTLENECK", "AUT-IN-USE",
            ],
            "document_ids": [original.document_id],
            "inspected_passages": [span.passage_id],
            "accepted": 0,
        }, opportunity_id=opportunity.opportunity_id, now=NOW)

        def respond(payload):
            if "candidates" in payload:
                return {"reviews": [{"candidate_id": row["candidate_id"], "verdict": "supported"}
                                    for row in payload["candidates"]]}
            self.assertEqual(payload["q_card"]["id"], "Q11")
            self.assertIn("AUT-MENTION", payload["allowed_judgments"])
            self.assertNotIn("AUT-IN-USE", payload["allowed_judgments"])
            self.assertIn(quote, json.dumps(payload, ensure_ascii=False))
            return {"claims": [{"judgment_key": "AUT-MENTION", "document_id": original.document_id,
                                "fact": quote, "quote": quote}]}

        runner = self._retained_review_runner(opportunity, respond)
        before, _, _ = self.evaluate(entity, opportunity)
        added = runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW)
        self.assertEqual(added, 1)
        after, claims, _ = self.evaluate(entity, opportunity)
        claim, = claims
        self.assertEqual(
            (claim.review_card_id, claim.quote, claim.validated_anchor), ("Q11", quote, 1)
        )
        self.assertEqual(after.dimensions["automation"].anchor, 1)
        self.assertEqual(
            runner._review_saved_evidence(self.run, opportunity, entity, after, now=NOW), 0
        )
        self.assertEqual(runner.registry.calls, 0)

    def test_workflow_review_submits_two_visible_original_steps_for_semantic_verification(self):
        self._verify_grouped_workflow(focused_retry=False)

    def test_empty_workflow_review_revisits_one_attributed_original(self):
        self._verify_grouped_workflow(focused_retry=True)

    def _verify_grouped_workflow(self, *, focused_retry: bool) -> None:
        self.config = self.default_config
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        acquire = "The camera recorded the reflected intensity of the samples."
        process = "A regularization algorithm reconstructed spectra from the recorded intensity."
        text = f"署名机构：林华 | 东川大学\n{acquire}\n一段光路的介绍。\n{process}"
        paper = self.add_document(text=text, source_id="S39", access_level=domain.AccessLevel.ABSTRACT)
        doi = "10.1234/workflow"
        paper = replace(paper, identifiers={"doi": doi})
        self.ledger.upsert_document(paper, text)
        self._record_retained_original(opportunity, paper)
        index = domain.ObservationItem(
            "I-workflow", "Workflow Methods", f"https://doi.org/{doi}", source_id="S03",
            doc_type=domain.DocType.PAPER, identifiers={"doi": doi, "author_affiliation_status": "matched",
                "matched_author_name": "Lin Hua", "matched_institution": "东川大学"},
        )
        self.ledger.record_observation(domain.ToolObservation(
            "OBS-workflow-index", self.run.run_id, opportunity.opportunity_id, "QT-workflow-index",
            "search_papers", items=(index,),
        ))
        self.ledger.add_claim(domain.Claim(
            "C-study", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
            "DIR-MENTION", domain.Dimension.DIRECTION, "文献已有方向记录。", acquire,
            "摘要", paper.document_id, status=domain.ClaimStatus.ACCEPTED,
            validated_anchor=1, fact_class="direction.mention",
        ))

        def respond(payload):
            if "workflow_source" in payload:
                self.assertTrue(focused_retry)
                self.assertEqual(payload["document_id"], paper.document_id)
                self.assertIn(acquire, json.dumps(payload, ensure_ascii=False))
                self.assertIn("AUT-MENTION", payload["allowed_judgments"])
            if "candidates" in payload:
                candidate = next(row for row in payload["candidates"] if row["judgment_key"] == "AUT-MENTION")
                self.assertEqual([row["quote"] for row in candidate["citations"]], [acquire, process])
                return {"reviews": [{"candidate_id": row["candidate_id"], "verdict":
                                     "not_stated" if row["judgment_key"] == "PAIN-RULE-ONLY" else "supported"}
                                    for row in payload["candidates"]]}
            self.assertIn("AUT-MENTION", payload["allowed_judgments"])
            if focused_retry and "workflow_source" not in payload:
                return {"claims": []}
            finding = {"document_id": paper.document_id,
                       "judgment_key": "AUT-MENTION" if focused_retry else "DIR-PARTIAL",
                       "fact": "该论文用相机记录实测光强，并以算法重建光谱。"}
            return {"claims": [], "workflow_findings": [
                {**finding, "steps": [{"stage": "数据采集", "quote": acquire},
                                       {"stage": "数据处理", "quote": process}]},
                {**finding, "steps": [{"stage": "数据采集", "quote": acquire},
                                       {"stage": "数据处理", "quote": process, "document_id": "D-wrong"}]},
            ]}

        runner = self._retained_review_runner(opportunity, respond)
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertGreaterEqual(runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW), 1)
        score, claims, _ = self.evaluate(entity, opportunity)
        self.assertEqual(score.dimensions["automation"].anchor, 1)
        self.assertIsNone(score.dimensions["pain"].anchor)
        accepted, = [claim for claim in claims if claim.judgment_key == "AUT-MENTION"]
        self.assertEqual([cite.quote for cite in accepted.citations], [acquire, process])
        receipt = runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual((receipt["workflow_groups"], receipt["claim_rejections"]["workflow_steps_not_grounded"]),
                         (1, 1))

    def test_role_followup_uses_one_reserved_slot_with_a_cited_pair_and_no_extra_card(self):
        self.config = self.default_config
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        unit = "东川大学极端材料研究平台"
        team = self.add_document(text=f"林华团队及{unit}的科研人员介绍。", title=f"林华团队-{unit}",
                                 doc_type=domain.DocType.NEWS, source_id="S29",
                                 url="https://team.sample.edu.cn/linhua.htm")
        quote = f"运营协作方配合{unit}完成试验设施改造。"
        action = self.add_document(text=quote, title="平台运营服务项目", doc_type=domain.DocType.PROCUREMENT_NOTICE,
                                   source_id="S10", url="https://mse.sample.edu.cn/item.htm")
        for doc in (team, action):
            self._record_retained_original(opportunity, doc)
        self.ledger.add_claim(domain.Claim(
            "C-role", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
            "WIL-TASK", domain.Dimension.WILLINGNESS, "该平台拟改造。", quote,
            "正文", action.document_id, status=domain.ClaimStatus.GAP,
            reason_code=domain.RC.R_REVIEW_REQUIRED,
        ))
        self.ledger.save_gaps([domain.Gap(
            "G-role", self.run.run_id, opportunity.opportunity_id, "G_FIXTURE", "核实际改造职责",
            domain.Dimension.WILLINGNESS, suggested_cards=("Q05",),
        )])
        runner = self._retained_review_runner(opportunity, lambda payload: {
            "claims": [], "role_check": f"查{payload['role_gap']['unit']}任命与具名改造分工。",
        })
        final_round = runner.max_rounds - 1
        for index in range(runner.enforcer.card_attempts_max):
            self.ledger.add_task(domain.QueryTask(
                f"QT-normal-{index}", self.run.run_id, opportunity.opportunity_id, "Q05",
                "普通补查", "search_records", ("S29",), status=domain.TaskStatus.DONE, attempts=1,
                idempotency_key=f"normal-{index}", params={"query": f"查询 {index}",
                "evidence_followup": {"round_index": final_round, "kind": "ordinary"}},
            ))
        before, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW), 0)
        original_budget = runner.enforcer.requests_per_opportunity
        with patch.object(runner, "_execute_tasks", return_value=[]) as dispatch:
            runner.enforcer.requests_per_opportunity = 1
            runner._run_evidence_followups(self.run, opportunity, entity, final_round, now=NOW, errors=[],
                                          review_slot=True)
            dispatch.assert_not_called()
            runner.enforcer.requests_per_opportunity = original_budget
            runner._run_evidence_followups(self.run, opportunity, entity, final_round, now=NOW, errors=[],
                                          review_slot=True)
            task, = dispatch.call_args.args[0]
            proof = task.params["evidence_followup"]
            self.assertEqual((task.card_id, proof["origin_document_id"], proof["related_document_id"]),
                             ("Q05", action.document_id, team.document_id))
            self.assertIn(f'"{unit}" "林华"', task.params["query"])
            self.assertIn("任命", task.target_gap)
            self.assertTrue(proof["review_slot"])
            self.assertEqual(proof["decision_source"], "model")
            runner._run_evidence_followups(self.run, opportunity, entity, final_round + 1, now=NOW, errors=[],
                                          review_slot=True)
            dispatch.assert_called_once()
        after, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(after.coverage, before.coverage)
        self.assertEqual(runner.registry.calls, 0)

    def test_q_review_uses_the_industry_cards_without_paper_metadata(self):
        self.config = self.default_config
        company = "示例新材有限公司"
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY, name=company, unit=company)
        text = f"{company}的来料试样扫码后，系统自动将样品编号写入检测文件。"
        doc = self.add_document(text=text, doc_type=domain.DocType.NEWS, source_id="S11")
        self._record_retained_original(opportunity, doc)

        def respond(payload):
            if "candidates" in payload:
                return {"reviews": [
                    {"candidate_id": row["candidate_id"], "verdict": "supported"}
                    for row in payload["candidates"]
                ]}
            self.assertEqual(payload["q_card"]["id"], "Q11")
            return {"claims": [{
                "judgment_key": "AUT-PARTIAL", "document_id": doc.document_id,
                "fact": "品控系统扫码后将试样编号自动写入检测文件。", "quote": text,
            }]}

        runner = self._retained_review_runner(opportunity, respond)
        before, _, _ = self.evaluate(entity, opportunity)
        added = runner._review_saved_evidence(self.run, opportunity, entity, before, now=NOW)
        self.assertEqual(added, 1, runner._saved_evidence_review(self.run.run_id, opportunity.opportunity_id))
        after, claims, _ = self.evaluate(entity, opportunity)
        self.assertEqual(after.dimensions["automation"].anchor, 2)
        self.assertEqual(claims[0].review_card_id, "Q11")
        self.assertEqual(runner.registry.calls, 0)


class IssuerReportReadingTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        issuer = "示例材料科技有限公司"
        self.entity, self.opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name=issuer, unit=issuer,
        )
        header = "2025 年 1-12 月\n单位: 元 币种: 人民币\n项目 2025年度 2024年度\n"
        self.pain_quote = "公司质检实验室仍需逐件手工录入检测结果，重复录入占用大量人工时间。"
        pages = (
            f"{issuer} 2025年年度报告\n公司代码: 600000\n"
            "公司聚焦实验室自动化及数据集构建，实现两套高通量自动化平台上线。\n",
            f"合并利润表\n{header}营业收入 1,200,000,000 1,000,000,000\n",
            f"母公司利润表\n{header}研发费用 35,000,000 30,000,000\n",
            ("其他年度报告附注。" * 90 + "\n"),
            self.pain_quote + "\n",
        )
        text = "".join(pages)
        ranges = []
        start = 0
        for page in pages:
            ranges.append((start, start + len(page)))
            start += len(page)
        document = self.add_document(
            text=text, publisher=issuer, source_id="S11", doc_type=domain.DocType.ANNUAL_REPORT,
            url="https://static.cninfo.com.cn/finalpage/2026-04-21/fixture.pdf",
            publish_date="2026-04-21",
        )
        self.document = replace(document, identifiers={"pdf_page_ranges": ranges})
        task = domain.QueryTask(
            "QT-issuer-report", self.run.run_id, self.opportunity.opportunity_id, "Q09",
            "核对发行人年报", "read_document", ("S11",), created_at=NOW,
        )
        self.ledger.add_task(task)
        observation = domain.ToolObservation(
            "TO-issuer-report", self.run.run_id, self.opportunity.opportunity_id, task.task_id,
            task.tool, status=domain.ObsStatus.OK, document_ids=(document.document_id,), created_at=NOW,
        )
        self.execution = ExecutionResult(observation, (self.document,), {document.document_id: text})
        self.planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        self.addCleanup(self.planner.close)
        self.planner.context_budget = replace(self.planner.context_budget, max_document_chars=320)
        self.runner = ResearchRunner(config=self.config, store=self.ledger, registry=_RaisingRegistry(),
                                     planner=self.planner, clock=lambda: NOW)

    def test_rule_facts_precede_reading_and_resolved_fields_need_no_supplement(self) -> None:
        payloads: list[dict] = []

        def respond(_system: str, encoded: str) -> dict:
            payload = json.loads(encoded)
            payloads.append(payload)
            return {"claims": [], "missing_fields": [], "read_passages": [
                payload["unread_passages"][0]["passage_id"],
            ]}

        self.planner._chat_claims = respond
        result = self.runner._settle_executions(self.run, self.opportunity, self.entity,
                                                 [self.execution], 0, now=NOW)
        self.assertEqual(len(payloads), 1)
        expected = {"AUT-MENTION", "DIR-IDENTITY", "PUR-GROUP-REVENUE", "PUR-WEAK"}
        self.assertEqual({fact["judgment_key"] for fact in payloads[0]["rule_verified_facts"]}, expected)
        self.assertEqual({claim.judgment_key for claim in result[0]}, expected)
        self.assertEqual(self.execution.observation.article_reading["additional_reads"], 0)
        self.assertEqual(len(self.ledger.list_claims(self.opportunity.opportunity_id)), len(expected))

    def test_unresolved_field_can_read_a_new_dimension_from_same_report(self) -> None:
        payloads: list[dict] = []
        doc_id = self.document.document_id

        def respond(_system: str, encoded: str) -> dict:
            payload = json.loads(encoded)
            payloads.append(payload)
            excerpts = payload["documents"][0]
            visible = [excerpts["text"], *(part["text"] for part in excerpts.get("passages", ()))]
            if any(self.pain_quote in part for part in visible):
                return {"claims": [{"judgment_key": "PAIN-RULE-ONLY", "dimension": "pain",
                                    "fact": self.pain_quote, "quote": self.pain_quote,
                                    "document_id": doc_id, "proposed_anchor": 1}]}
            page = next(ref for ref in payload["unread_passages"] if ref.get("pdf_page") == 5)
            return {"claims": [], "read_passages": [page["passage_id"]], "missing_fields": [
                {"document_id": doc_id, "field": "actual_activity", "reason": "尚需核对质检重复操作"},
            ]}

        self.planner._chat_claims = respond
        accepted, = self.runner._settle_executions(self.run, self.opportunity, self.entity,
                                                   [self.execution], 0, now=NOW)
        self.assertEqual(len(payloads), 2)
        self.assertIn("PAIN-RULE-ONLY", {claim.judgment_key for claim in accepted})

    def test_resume_keeps_verified_rule_facts_when_the_model_has_no_proposal(self) -> None:
        self.planner._chat_claims = lambda _system, _payload: {"claims": []}
        self.runner._persist_execution(self.execution, (), self.run, self.opportunity,
                                       0, now=NOW, defer_verification=True)
        inserted = self.runner._recover_pending_observations(self.run, self.opportunity, self.entity,
                                                               now=NOW)
        self.assertEqual(inserted, 4)
        self.assertEqual(self.runner._recover_pending_observations(
            self.run, self.opportunity, self.entity, now=NOW), 0)
        self.assertEqual(len(self.ledger.list_claims(self.opportunity.opportunity_id)), 4)


class ArticleReadingHandoffTests(AcceptanceBase):
    def test_experiment_review_accepts_new_wording_and_preserves_scope_and_source_checks(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        fabrication = ("A spinning copper wheel quenched the molten alloy into thin ribbons; "
                       "electron microscopy revealed a featureless cross-section.")
        existing_pattern = "Samples were prepared by chill casting and inspected under an electron microscope."
        paper = f"署名：Lin Hua | 作者单位：东川大学\n摘要：{fabrication}\n{existing_pattern}"
        document = self.add_document(title="甩带合金显微组织", text=paper, access_level=domain.AccessLevel.ABSTRACT)
        observation = domain.ToolObservation("TO-EXPERIMENT", self.run.run_id, opportunity.opportunity_id,
                                             "T-EXPERIMENT", "read_document", document_ids=(document.document_id,))
        execution = ExecutionResult(observation, (document,), {document.document_id: paper})
        proposal = domain.ClaimProposal("DIR-MATERIAL-TASK", domain.Dimension.DIRECTION,
                                        "该论文记录了熔体快速冷却成带及显微组织观察。", fabrication, "摘要一",
                                        document.document_id, applicable_unit=opportunity.execution_unit)
        proposals = [
            proposal,
            replace(proposal, fact="林华独立完成试样制备和检测。", quote=existing_pattern, locator="摘要二"),
            replace(proposal, fact="该论文用铜轮甩带制备合金。"),
            replace(proposal, judgment_key="DIR-BATCH-HINT", fact="该研究还完成了批量制样。"),
            replace(proposal, quote="该文没有刊出的另一处引文。"),
            replace(proposal, applicable_unit="其他机构"),
        ]
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        self.addCleanup(planner.close)

        def model(_, user):
            planner._model_call_hook()
            payload = json.loads(user)
            rows = {row["candidate_id"]: row for row in payload["candidates"]}
            if "retry_request" in payload:
                self.assertEqual(set(rows), {"C3"})
                self.assertEqual(rows["C3"]["citations"][0]["quote"], fabrication)
                return {"reviews": [
                    {"candidate_id": "C3", "verdict": "not_stated", "reason": "该记录未核实此档任务。"},
                ]}
            self.assertEqual(set(rows), {"C1", "C2", "C3", "C4", "C6"})
            self.assertTrue(all(row["check_experiment"] for row in rows.values()))
            self.assertEqual(rows["C1"]["citations"][0]["quote"], fabrication)
            return {"reviews": [
                {"candidate_id": "C1", "verdict": "supported", "experiment_citation": 1},
                {"candidate_id": "C2", "verdict": "partly_supported", "reason": "引文未指明林华具体负责的步骤。"},
                {"candidate_id": "C3", "verdict": "supported", "experiment_citation": 7},
                {"candidate_id": "C4", "verdict": "supported", "experiment_citation": 1},
                {"candidate_id": "C6", "verdict": "supported", "experiment_citation": 1},
            ]}

        planner._chat = model
        registry = _RaisingRegistry()
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry, planner=planner, clock=lambda: NOW)
        runner._install_model_budget_hook(self.run.run_id, opportunity.opportunity_id)
        runner._read_original = lambda *args, **kwargs: (proposals, {})
        decisions, = runner._claims_for_executions(self.run, opportunity, entity, [execution], now=NOW)
        self.assertEqual([decision.reason_code for decision in decisions], [
            domain.RC.OK_ACCEPTED, domain.RC.R_ANCHOR_UNSUPPORTED, domain.RC.R_ANCHOR_UNSUPPORTED,
            domain.RC.R_ACCESS_LEVEL_INSUFFICIENT, domain.RC.R_QUOTE_NOT_FOUND, domain.RC.R_UNIT_MISMATCH,
        ])
        self.assertEqual(decisions[0].claim.validated_anchor, 3)
        self.assertIn("EXPERIMENT_SEMANTIC_SUPPORTED", decisions[0].claim.reasons)
        self.assertIn("未指明林华", " ".join(decisions[1].claim.reasons))
        self.assertEqual(runner.enforcer.budget(self.run.run_id, opportunity.opportunity_id).model_calls_used, 2)
        self.assertEqual(registry.calls, 0)

    def test_short_academic_webpage_drives_a_same_campus_original_read(self):
        from mca_harness.tools import build_registry
        from mca_harness.tools.connectors.base import HttpResponse

        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        url = "https://lab.sample.edu.cn/thin-film/testing.htm"
        link_quote = f"薄膜制备与表征实验室 {url}"
        text = f"教师姓名：林华\n所在单位：材料学院\n职称：教授\n{link_quote}\n版权所有：东川大学"
        document = self.add_document(text=text, title="林华教师主页", publisher="东川大学", source_id="S29",
                                     url="https://people.sample.edu.cn/lin/", doc_type=domain.DocType.NEWS,
                                     publish_date=None)
        read = domain.QueryTask("QT-PROFILE", self.run.run_id, opportunity.opportunity_id,
                                "READ", "回读材料任务与平台线索", "read_document", ("S29",),
                                params={"url": document.url}, idempotency_key="profile-read", created_at=NOW)
        self.ledger.add_task(read)
        observation = domain.ToolObservation("TO-PROFILE", self.run.run_id, opportunity.opportunity_id, read.task_id,
                                             "read_document", document_ids=(document.document_id,), created_at=NOW)
        execution = ExecutionResult(observation, (document,), {document.document_id: text})
        reads = []

        def transport(request):
            self.assertEqual(request.url, url)
            reads.append(request.url)
            html = "<article><p>东川大学林华团队公开薄膜制备与表征实验室的实验记录与仪器明细。</p></article>"
            return HttpResponse(200, html.encode(), {"Content-Type": "text/html; charset=utf-8"}, request.url)

        planner = ReActPlanner(self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"))
        self.addCleanup(planner.close)

        def respond(system, encoded):
            row = json.loads(encoded).get("documents", [{}])[0]
            if row.get("url") != document.url:
                return {"claims": []}
            self.assertIn("website_link", system)
            self.assertIn(link_quote, row["text"])
            return {"claims": [], "leads": [
                {"document_id": document.document_id, "kind": "website_link", "value": url, "quote": link_quote},
                {"document_id": document.document_id, "kind": "website_link", "value": url + "/invented", "quote": link_quote},
            ]}

        planner._chat_claims = respond
        registry = build_registry(self.config, self.config.policy, self.ledger, transport=transport, mcp_enabled=False)
        self.addCleanup(registry.close)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry, planner=planner)
        decisions, = runner._claims_for_executions(self.run, opportunity, entity, [execution], now=NOW)
        self.assertEqual(decisions, [])
        self.assertEqual([lead["value"] for lead in observation.article_reading["leads"]], [url])
        runner._persist_execution(execution, decisions, self.run, opportunity, 0, now=NOW)
        self.assertTrue(runner._run_evidence_followups(self.run, opportunity, entity, 1, now=NOW, errors=[]))
        self.assertEqual(reads, [url])
        followup, = [t for t in self.ledger.list_tasks(opportunity.opportunity_id, self.run.run_id)
                     if t.params.get("faculty_link_origin_id")]
        self.assertEqual(followup.params["faculty_link_origin_id"], document.document_id)

    def test_exact_grant_result_needs_independent_attribution_for_budget(self):
        entity, opportunity = self.add_entity(name="陈某", unit="测试大学")
        excerpt = "项目编号：2025JK2123。本项目核定设备专项预算人民币30万元。"
        document = self.add_document(text=excerpt, title="项目经费下达公告", source_id="S29",
                                     doc_type=domain.DocType.PROJECT_RECORD,
                                     url="https://www.gov.cn/test/award.htm")
        document.identifiers["grant_followup_reference"] = "2025JK2123"
        proposal = domain.ClaimProposal(
            judgment_key="PUR-SPECIAL", dimension=domain.Dimension.PURCHASING_POWER,
            fact="该课题组获核定设备专项预算30万元", quote=excerpt, locator="经费核定",
            applicable_unit=entity.primary_unit, document_id=document.document_id, source_id="S29",
        )
        decision, = self.verify(entity, opportunity, [proposal], {document.document_id: document},
                                {document.document_id: excerpt})
        self.assertIs(decision.status, domain.ClaimStatus.GAP)
        self.assertTrue(any("仍须明确本人或课题组" in reason for reason in decision.reasons))

    def test_parent_question_and_original_leads_reach_planning_and_exact_project_search(self):
        entity, opportunity = self.add_entity()
        method = "Compressive strength was tested with a universal testing machine."
        text = f"补充材料见 Table S2。\nFunding: This work was supported by Grant No. 2025JK2123.\n{method}"
        document = self.add_document(text=text, source_id="S39", title="测试样品处理")
        document = replace(document, identifiers={"doi": "10.1111/example"})
        search = domain.QueryTask("QT-PAPER-SEARCH", self.run.run_id, opportunity.opportunity_id,
                                  "Q02", "核对试样测试归属", "search_papers",
                                  idempotency_key="article-test-search", created_at=NOW, updated_at=NOW)
        read = domain.QueryTask("QT-PAPER-READ", self.run.run_id, opportunity.opportunity_id,
                                "READ", "读原件", "read_document",
                                params={"article_search_task_id": search.task_id},
                                idempotency_key="article-test-read", created_at=NOW, updated_at=NOW)
        for task in (search, read):
            self.ledger.add_task(task)
        observation = domain.ToolObservation(
            "TO-PAPER", self.run.run_id, opportunity.opportunity_id, read.task_id, "read_document",
            document_ids=(document.document_id,), created_at=NOW)
        execution = ExecutionResult(observation=observation, documents=(document,),
                                    texts={document.document_id: text})
        planner = ReActPlanner(self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"))

        def respond(_, encoded):
            self.assertIn("核对试样测试归属", json.loads(encoded)["question"])
            return {"claims": [], "decision_summary": "从资助声明留取项目编号", "missing_fields": [
                {"document_id": document.document_id, "field": "role", "reason": "未说明制样人",
                 "verify_next": "按论文 DOI 查作者贡献声明和制样执行人"},
                {"document_id": "D-UNKNOWN", "field": "role", "reason": "不属于本轮原件"},
            ], "leads": [
                {"document_id": document.document_id, "kind": "supplement",
                 "value": "Table S2", "quote": text.splitlines()[0]},
                {"document_id": document.document_id, "kind": "project_number",
                 "value": "2025JK2123", "quote": text.splitlines()[1]},
                {"document_id": document.document_id, "kind": "instrument_name",
                 "value": "universal testing machine", "quote": method},
            ]}

        planner._chat_claims = respond
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object(), planner=planner)
        claims, = runner._claims_for_executions(self.run, opportunity, entity, [execution], now=NOW)
        self.assertEqual(claims, [])
        reading_event = next(event["payload"] for event in self.ledger.list_events(self.run.run_id)
                             if event["event_type"] == "model_call_finished")
        self.assertEqual(reading_event["decision_summary"], "从资助声明留取项目编号")
        self.assertTrue(reading_event["section_refs"])
        expected_leads = {"2025JK2123", "Table S2", "universal testing machine"}
        self.assertEqual(set(reading_event["lead_labels"]), expected_leads)
        runner._persist_execution(execution, claims, self.run, opportunity, 0, now=NOW)
        observations = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)
        planning = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check",
            round_index=1, gaps=[], claims=[], documents=[document], observations=observations,
            tasks=[search, read], config=self.config, cards_remaining=3, rounds_remaining=1,
            requests_remaining=20, requests_used=0)
        payload = pack_planning_context(planning)
        self.assertEqual({lead["value"] for lead in payload["article_leads"]}, expected_leads)
        role, = payload["unresolved_document_fields"]
        self.assertEqual(role, {"document_id": document.document_id, "source_id": "S39",
                               "title": document.title, "access_level": "full_text", "field": "role",
                               "reason": "未说明制样人", "doi": "10.1111/example",
                               "verify_next": "按论文 DOI 查作者贡献声明和制样执行人"})
        self.assertEqual(list(runner._evidence_followup_specs(self.run, opportunity, entity, observations)), [])
        self.ledger.add_claim(domain.Claim(
            claim_id="C-PAPER-ID", run_id=self.run.run_id, entity_id=entity.entity_id,
            opportunity_id=opportunity.opportunity_id, document_id=document.document_id,
            judgment_key="DIR-IDENTITY", dimension=domain.Dimension.DIRECTION,
            fact="已核对论文作者与单位", quote="测试对象 测试大学", locator="作者单位",
            status=domain.ClaimStatus.ACCEPTED))
        grant, instrument = runner._evidence_followup_specs(self.run, opportunity, entity, observations)
        self.assertEqual(grant[:2], ("Q05", "S29"))
        self.assertIn('"2025JK2123"', grant[3])
        self.assertEqual(grant[4]["origin_document_id"], document.document_id)
        self.assertEqual(instrument[:2], ("Q04", "S40"))
        self.assertIn('"universal testing machine"', instrument[3])
        self.assertEqual(instrument[4]["quotes"], [method])
        self.assertTrue(instrument[4]["locator"])


class InstitutionEvidenceFollowupTests(AcceptanceBase):
    def test_final_round_resumes_exact_search_and_read_without_repeating_requests(self):
        from unittest.mock import patch

        from mca_harness.tools.base import make_result, source_status
        from mca_harness.tools.reader import DocumentReaderConnector
        from mca_harness.tools.registry import ToolRegistry
        from tests.test_tools import FakeTransport, ScriptedConnector, html_http

        _, opportunity = self.add_entity(name="冯国瑞", unit="太原理工大学")
        publisher = "https://cgzb.tyut.edu.cn/info/1116/"
        origin_url, award_url, other_url = (publisher + path for path in ("origin.htm", "award.htm", "other.htm"))
        title = "伺服电机振动测试系统"
        reference = "1499002026AGK04108"

        def page(announcement, fields):
            return html_http(f'<html><head><title>{announcement}</title>'
                             '<meta property="article:published_time" content="2026-11-24"></head>'
                             f'<body><article><h1>{announcement}</h1><p>太原理工大学招标采购中心</p>{fields}</article></body></html>')

        transport = FakeTransport([
            (origin_url, page(f"{title}变更公告", f"<p>原公告的采购项目编号:{reference}</p>"
                             "<p>1.采购人信息</p><p>名 称:太原理工大学</p>"
                             "<p>2.采购代理机构信息</p><p>名 称:某某项目管理有限公司</p>"
                             "<p>更正事项:采购文件。规格要求配备动三轴主机。</p>")),
            (award_url, page(f"{title}成交公告", f"<p>采购项目编号:{reference}</p>"
                            "<p>采购人名称:太原理工大学</p><p>成交结果已公布。</p>")),
        ])
        mismatch = domain.ObservationItem(
            item_id="unrelated", source_id="S29", title="太原理工大学多轴超快激光微结构制造系统废标公告",
            url=other_url, snippet="二、采购项目名称:多轴超快激光微结构制造系统三、采购项目编号:1499002026AGK03617四、采购组织类型:分散采购")
        match = domain.ObservationItem(
            item_id="same-project", source_id="S29", title=f"{title}成交公告", url=award_url,
            snippet=f"太原理工大学采购项目编号:{reference}")
        search = ScriptedConnector(name="search_records", source_ids=("S29",), connector_type="bocha", outcomes=[
            make_result("search_records", domain.ObsStatus.OK, items=[mismatch, match], request_count=1,
                        per_source={"S29": source_status("S29", domain.ObsStatus.OK, count=2)}),
            make_result("search_records", domain.ObsStatus.EMPTY, request_count=1,
                        per_source={"S29": source_status("S29", domain.ObsStatus.EMPTY)}),
        ])
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {
            "bocha": search, "reader": DocumentReaderConnector(policy=self.config.policy, transport=transport),
        })

        class NoExtraSearches(HeuristicPlanner):
            def propose_actions(self, ctx):
                return []

            def propose_claims(self, ctx):
                return [domain.ClaimProposal(
                    judgment_key="AUT-MENTION", dimension=domain.Dimension.AUTOMATION,
                    fact="太原理工大学的动三轴主机属于冯国瑞的实验设备。",
                    quote="规格要求配备动三轴主机。", locator="更正事项", applicable_unit="太原理工大学",
                    document_id=document.document_id, source_id="S29", fact_class="automation.mention",
                ) for document in ctx.documents.values() if document.url == origin_url]

        def new_runner():
            return ResearchRunner(config=legacy_q_config(self.config), store=self.ledger, registry=registry,
                                  planner=NoExtraSearches(self.config), clock=lambda: NOW, max_rounds=1)

        self.ledger.add_task(domain.QueryTask(
            "QT-ORIGIN", self.run.run_id, opportunity.opportunity_id, "READ", "回读大学采购更正公告", "read_document",
            sources=("S29",), params={"url": origin_url, "source_id": "S29", "candidate_scope": "institution_lead"},
            idempotency_key="original-procurement-notice", created_at=NOW, updated_at=NOW))
        runner = new_runner()
        auto_read = runner._auto_read_tasks

        def interrupt_after_search(*args, **kwargs):
            if kwargs.get("followup_search"):
                raise RuntimeError("simulated interruption after the search was persisted")
            return auto_read(*args, **kwargs)

        with patch.object(runner, "_auto_read_tasks", side_effect=interrupt_after_search):
            with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(len(search.search_calls), 1)
        self.assertEqual([call.url for call in transport.calls], [origin_url])

        result = new_runner().run_opportunity(opportunity.opportunity_id, resume=True)
        self.assertEqual(result.stop_reason, domain.RC.S_MAX_ROUNDS)
        self.assertEqual([call.url for call in transport.calls], [origin_url, award_url])
        self.assertEqual(len(search.search_calls), 2)
        self.assertTrue(all(f'"{reference}"' in request.query for request in search.search_calls))
        self.assertIn("成交", search.search_calls[0].query)
        self.assertIn("验收", search.search_calls[1].query)
        observations = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)
        filtered = [entry for obs in observations for entry in obs.actual_params.get("relevance_rejected", ())]
        self.assertIn("procurement_project_ref_mismatch", {entry["reason"] for entry in filtered})
        self.assertEqual(self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)["requests"], 4)
        documents = {document.url: document for document in self.ledger.list_documents(self.run.run_id)}
        self.assertEqual(set(documents), {origin_url, award_url})
        award = documents[award_url]
        self.assertIs(award.doc_type, domain.DocType.PROCUREMENT_NOTICE)
        self.assertEqual(award.identifiers["candidate_scope"], "institution_lead")
        self.assertEqual(award.identifiers["institution_procurement"]["project_ref"], reference)
        self.assertEqual(award.identifiers["institution_procurement"]["origin_document_id"], documents[origin_url].document_id)
        claim, = self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id)
        self.assertIs(claim.status, domain.ClaimStatus.GAP)
        self.assertEqual(claim.reason_code, domain.RC.R_REVIEW_REQUIRED)

        new_runner().run_batch(self.run.run_id, resume=True)
        self.assertEqual([call.url for call in transport.calls], [origin_url, award_url])
        self.assertEqual(len(search.search_calls), 2)
