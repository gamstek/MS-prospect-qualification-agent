"""Offline business parity and crash recovery for the academic graph."""

from __future__ import annotations

import json
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mca_harness import app, domain, store, util
from mca_harness.decision import scoring
from mca_harness.errors import ConfigError, McaError
from mca_harness.events import EventType
from mca_harness.reporting import q_radar
from mca_harness.runtime.context import PlanningContext
from mca_harness.runtime.planner import HeuristicPlanner, LlmConfig, LlmPlanner, Planner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.async_http import AsyncHttpClient, AsyncHttpResponse
from mca_harness.tools.base import make_result, source_status
from mca_harness.tools.registry import ToolRegistry
from tests import test_acceptance, test_agentic
from tests.report_stub import offline_report_writer
from tests.test_tools import ScriptedConnector

try:
    import langgraph.checkpoint.sqlite  # noqa: F401
    import langgraph.graph  # noqa: F401
except ImportError:
    LANGGRAPH_INSTALLED = False
else:
    LANGGRAPH_INSTALLED = True


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
NOW = "2026-11-25T00:00:00Z"
RUN_ID = "R-LANGGRAPH-REPLAY"


@skipUnless(LANGGRAPH_INSTALLED, "install the LangGraph extra")
class GraphFixtureReplayTests(TestCase):
    def _replay(self, root: Path, engine: str) -> dict[str, Any]:
        info = app.create_run(
            inputs=[FIXTURES / "demo_live_academic.csv", FIXTURES / "demo_industry.csv"],
            track="auto",
            cutoff=NOW[:10],
            run_id=RUN_ID,
            out_dir=root,
        )
        path = Path(info["run_dir"])
        batch = app.run_batch(
            path, academic_engine=engine, offline=True, use_mcp=False, use_react=False,
            stream_model=False, read_ranking="baseline",
        )
        self.assertEqual((path / "langgraph.sqlite").is_file(), engine == "langgraph")
        self.assertFalse(batch["failed_opportunities"])
        with store.open_store(path / "ledger.sqlite") as ledger:
            scopes = {}
            for opportunity in ledger.list_opportunities(RUN_ID):
                key = opportunity.opportunity_id
                coverage = ledger.list_events(
                    RUN_ID, opportunity_id=key, event_type=EventType.Q_CARD_COVERAGE.value
                )
                self.assertEqual(len(coverage), 1)
                gaps = ledger.list_gaps(key, run_id=RUN_ID, status="open")
                calls = ledger.list_events(
                    RUN_ID, opportunity_id=key, event_type=EventType.TOOL_CALL_STARTED.value
                )
                scopes[key] = {
                    "budget": ledger.budget_used(RUN_ID, key),
                    "coverage": coverage[0]["payload"],
                    "gaps": [gap.to_dict() for gap in gaps],
                    "tasks": [task.to_dict() for task in ledger.list_tasks(key, RUN_ID)],
                    "calls": [event["payload"] for event in calls],
                    "accepted": [
                        claim.to_dict()
                        for claim in ledger.list_claims(key, RUN_ID, status="accepted")
                    ],
                }
            originals = {
                doc.url: (doc.content_fingerprint, ledger.get_document_text(doc.document_id))
                for doc in ledger.list_documents(RUN_ID)
            }
        with offline_report_writer(), patch.object(
            q_radar, "write_q_card_radar", wraps=q_radar.write_q_card_radar
        ) as draw:
            files = app.generate_reports(path)["files"]
        axes = [call.args[1:] for call in draw.call_args_list]
        self.assertEqual(len(axes), 2)
        self.assertTrue(all(len(counts) == 7 and len(totals) == 7 for counts, totals in axes))
        self.assertTrue(any(counts[domain.Dimension.DIRECTION] for counts, _ in axes))
        self.assertTrue(any(counts[domain.Dimension.PURCHASING_POWER] for counts, _ in axes))
        for index in range(1, len(axes) + 1):
            self.assertTrue(Path(files[f"q_radar_{index}"]).is_file())
        return {
            "scopes": scopes,
            "originals": originals,
            "scores": batch["scores"],
            "opportunities": batch["opportunities"],
            "axes": axes,
        }

    def test_real_archived_sources_keep_evidence_scores_and_radar_axes(self) -> None:
        with TemporaryDirectory() as directory, patch.object(util, "utc_now_iso", return_value=NOW):
            root = Path(directory)
            baseline = self._replay(root / "native", "native")
            self.assertGreaterEqual(len(baseline["originals"]), 4)
            self.assertEqual(self._replay(root / "graph", "langgraph"), baseline)

    def test_started_graph_batch_requires_resume_without_changing_the_ledger(self) -> None:
        with TemporaryDirectory() as directory, patch.object(util, "utc_now_iso", return_value=NOW):
            info = app.create_run(
                inputs=[FIXTURES / "demo_live_academic.csv"],
                track="academic",
                cutoff=NOW[:10],
                run_id=RUN_ID,
                out_dir=directory,
            )
            path = Path(info["run_dir"])
            app.run_batch(path, academic_engine="langgraph", offline=True, use_react=False)
            ledger_path = path / "ledger.sqlite"
            with store.open_store(ledger_path) as ledger:
                snapshot = ledger.latest_snapshot(RUN_ID)
                self.assertIsNotNone(snapshot)
                audit = ledger.list_events(RUN_ID)
            with self.assertRaisesRegex(ConfigError, "--resume"):
                app.run_batch(path, offline=True, use_react=False)
            with store.open_store(ledger_path) as ledger:
                self.assertEqual(ledger.latest_snapshot(RUN_ID), snapshot)
                self.assertEqual(ledger.list_events(RUN_ID), audit)


async def _finish_model_reply(
    _url: str, _payload: dict[str, Any], **_kwargs: Any,
) -> AsyncHttpResponse:
    choice = {"message": {"content": '{"actions":[{"action":"finish"}]}'}}
    body = json.dumps({"choices": [choice]}).encode("utf-8")
    return AsyncHttpResponse(200, body=body)


class _NoSearches(HeuristicPlanner):
    def propose_actions(self, ctx: PlanningContext) -> list[domain.ActionProposal]:
        return []


@skipUnless(LANGGRAPH_INSTALLED, "install the LangGraph extra")
class GraphRecoveryTests(test_acceptance.AcceptanceBase):
    def _stage_one_query(self) -> tuple[domain.Opportunity, ScriptedConnector]:
        _, opportunity = self.add_entity(name="A. Cooper", unit="University of Liverpool")
        task = domain.QueryTask(
            "QT-Q02-CRASH", self.run.run_id, opportunity.opportunity_id, "Q02",
            "核验论文方法", "search_papers", sources=("S03",),
            params={"query": "Cooper robotic synthesis"},
            idempotency_key="q02-crash-recovery", created_at=NOW, updated_at=NOW,
        )
        self.ledger.add_task(task)
        search = ScriptedConnector(connector_type="offline", outcomes=[
            make_result("search_papers", domain.ObsStatus.EMPTY, request_count=1,
                        per_source={"S03": source_status("S03", domain.ObsStatus.EMPTY)}),
        ])
        return opportunity, search

    def _runner(self, search: ScriptedConnector, *, model: bool = False) -> ResearchRunner:
        config = test_acceptance.legacy_q_config(self.config)
        registry = ToolRegistry(
            config, config.policy, self.ledger, {"offline": search}, offline_only=True
        )
        fallback = _NoSearches(config)
        planner: Planner = fallback
        if model:
            llm = LlmConfig(base_url="http://localhost", api_key="", model="fixture")
            model_planner = LlmPlanner(config, llm, fallback=fallback)
            self.addCleanup(model_planner.close)
            planner = model_planner
        return ResearchRunner(
            config=config, store=self.ledger, registry=registry, planner=planner,
            clock=lambda: NOW, max_rounds=1, max_workers=1, academic_engine="langgraph",
        )

    def _reopen(self, search: ScriptedConnector, *, model: bool = False) -> ResearchRunner:
        self.ledger.close()
        self.ledger = store.open_store(self.base / "ledger.sqlite")
        return self._runner(search, model=model)

    def _assert_one_committed_request(self, opportunity: domain.Opportunity) -> None:
        budget = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(budget["requests"], 1)
        observation, = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(observation.status, domain.ObsStatus.EMPTY)
        self.assertEqual(observation.request_count, 1)
        task = self.ledger.get_task(observation.task_id, self.run.run_id)
        self.assertEqual(task.status, domain.TaskStatus.DONE)
        self.assertEqual(task.attempts, 1)

    def test_restart_before_any_dispatch_executes_once(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search)
        with patch.object(runner, "_execute_tasks", side_effect=RuntimeError("before dispatch")):
            with self.assertRaisesRegex(RuntimeError, "before dispatch"):
                runner.run_opportunity(opportunity.opportunity_id)
        self.assertFalse(search.search_calls)

        result = self._reopen(search).run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(result.stop_reason, domain.RC.S_MAX_ROUNDS)
        self.assertEqual(len(search.search_calls), 1)
        self._assert_one_committed_request(opportunity)

    def test_cancelled_graph_resumes_queued_task_without_losing_the_round(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search)
        collect = runner._collect_round

        def cancel_before_dispatch(*args: Any, **kwargs: Any) -> Any:
            runner.cancel("fixture cancellation")
            return collect(*args, **kwargs)

        evaluate = scoring.evaluate_opportunity

        def complete_score(*args: Any, **kwargs: Any) -> domain.OpportunityScore:
            score = evaluate(*args, **kwargs)
            return replace(score, complete=True, academic_workflow=None)

        with (
            patch.object(runner, "_collect_round", new=cancel_before_dispatch),
            patch.object(scoring, "evaluate_opportunity", side_effect=complete_score),
        ):
            cancelled, = runner.run_batch(self.run.run_id).opportunities
        self.assertEqual(cancelled.stop_reason, domain.RC.S_CANCELLED)
        scored = self.ledger.get_score(opportunity.opportunity_id, self.run.run_id)
        self.assertIsNotNone(scored)
        self.assertTrue(scored.complete)
        self.assertEqual(cancelled.research_status, domain.ResearchStatus.PARTIAL.value)
        self.assertFalse(search.search_calls)

        resumed = self._reopen(search).run_batch(self.run.run_id, resume=True)
        result, = resumed.opportunities

        self.assertEqual(result.stop_reason, domain.RC.S_MAX_ROUNDS)
        self.assertEqual(result.rounds, 1)
        self.assertEqual(len(search.search_calls), 1)
        self._assert_one_committed_request(opportunity)

    def test_restart_between_ledger_commit_and_graph_checkpoint_reuses_observation(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)
        collect = runner._collect_round

        def stop_after_commit(*args: Any, **kwargs: Any) -> None:
            collect(*args, **kwargs)
            raise RuntimeError("after ledger commit")

        with patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model:
            with patch.object(runner, "_collect_round", side_effect=stop_after_commit):
                with self.assertRaisesRegex(RuntimeError, "after ledger commit"):
                    runner.run_opportunity(opportunity.opportunity_id)
            self._assert_one_committed_request(opportunity)

            resumed = self._reopen(search, model=True)
            result = resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(result.stop_reason, domain.RC.S_REVIEWABLE)
        self.assertEqual(len(search.search_calls), 1)
        self._assert_one_committed_request(opportunity)
        model.assert_awaited_once()
        budget = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(budget["model_calls"], 1)

    def test_restart_after_request_without_observation_stops_for_reconciliation(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search)
        with (
            patch.object(self.ledger, "stage_tool_result"),
            patch.object(runner, "_persist_execution", side_effect=RuntimeError("before ledger")),
        ):
            with self.assertRaisesRegex(RuntimeError, "before ledger"):
                runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(len(search.search_calls), 1)

        resumed = self._reopen(search)
        with self.assertRaisesRegex(McaError, "Unconfirmed tool request"):
            resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(len(search.search_calls), 1)
        self.assertFalse(self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id))
        budget = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(budget["requests"], 1)

    def test_restart_with_staged_tool_result_settles_without_resending(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search)
        with patch.object(runner, "_persist_execution", side_effect=RuntimeError("before verification")):
            with self.assertRaisesRegex(RuntimeError, "before verification"):
                runner.run_opportunity(opportunity.opportunity_id)

        self.assertEqual(len(search.search_calls), 1)
        self.assertFalse(self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id))
        self._reopen(search).run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(len(search.search_calls), 1)
        self._assert_one_committed_request(opportunity)

    def test_restart_after_unconfirmed_model_call_stops_for_reconciliation(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)
        record = self.ledger.log_event

        def crash_before_model_finish(
            run_id: str, stage: str, event_type: EventType, payload: dict[str, Any], **kwargs: Any,
        ) -> str:
            if event_type == EventType.MODEL_CALL_FINISHED:
                raise RuntimeError("before model completion audit")
            return record(run_id, stage, event_type, payload, **kwargs)

        with patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model:
            with patch.object(self.ledger, "log_event", side_effect=crash_before_model_finish):
                with self.assertRaisesRegex(RuntimeError, "before model completion audit"):
                    runner.run_opportunity(opportunity.opportunity_id)
            resumed = self._reopen(search, model=True)
            with self.assertRaisesRegex(McaError, "Unconfirmed model request"):
                resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        model.assert_awaited_once()
        self.assertFalse(search.search_calls)
        budget = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(budget["model_calls"], 1)

    def _crash_between_plan_receipt_and_graph_checkpoint(self, *, save_receipt: bool) -> Any:
        save = self.ledger.save_checkpoint

        def crash(checkpoint: domain.Checkpoint) -> None:
            if "graph_plan" not in checkpoint.state:
                save(checkpoint)
                return
            if save_receipt:
                save(checkpoint)
            raise RuntimeError("before graph plan checkpoint")

        return patch.object(self.ledger, "save_checkpoint", side_effect=crash)

    def test_finished_model_without_plan_receipt_requires_reconciliation(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)

        with patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model:
            with self._crash_between_plan_receipt_and_graph_checkpoint(save_receipt=False):
                with self.assertRaisesRegex(RuntimeError, "before graph plan checkpoint"):
                    runner.run_opportunity(opportunity.opportunity_id)
            resumed = self._reopen(search, model=True)
            with self.assertRaisesRegex(McaError, "Unconfirmed model plan"):
                resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        model.assert_awaited_once()
        self.assertFalse(search.search_calls)
        budget = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(budget["model_calls"], 1)

    def test_plan_receipt_recovers_missing_graph_checkpoint_without_replanning(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)

        with patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model:
            with self._crash_between_plan_receipt_and_graph_checkpoint(save_receipt=True):
                with self.assertRaisesRegex(RuntimeError, "before graph plan checkpoint"):
                    runner.run_opportunity(opportunity.opportunity_id)
            self.assertFalse(search.search_calls)
            resumed = self._reopen(search, model=True)
            result = resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(result.stop_reason, domain.RC.S_REVIEWABLE)
        model.assert_awaited_once()
        self.assertEqual(len(search.search_calls), 1)
        self._assert_one_committed_request(opportunity)

    def test_lost_sidecar_does_not_repeat_a_finished_model_plan(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)

        with patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model:
            with self._crash_between_plan_receipt_and_graph_checkpoint(save_receipt=False):
                with self.assertRaisesRegex(RuntimeError, "before graph plan checkpoint"):
                    runner.run_opportunity(opportunity.opportunity_id)
            (self.base / "langgraph.sqlite").unlink()
            resumed = self._reopen(search, model=True)

            with self.assertRaisesRegex(McaError, "Unconfirmed model plan"):
                resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        model.assert_awaited_once()
        self.assertFalse(search.search_calls)

    def test_legacy_lost_sidecar_reconciles_plan_from_audit(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)
        save = self.ledger.save_checkpoint

        def save_legacy_checkpoint(checkpoint: domain.Checkpoint) -> None:
            if "model_calls_before_plan" not in checkpoint.state:
                save(checkpoint)

        with (
            patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model,
            patch.object(self.ledger, "save_checkpoint", side_effect=save_legacy_checkpoint),
        ):
            with self._crash_between_plan_receipt_and_graph_checkpoint(save_receipt=False):
                with self.assertRaisesRegex(RuntimeError, "before graph plan checkpoint"):
                    runner.run_opportunity(opportunity.opportunity_id)
            (self.base / "langgraph.sqlite").unlink()
            resumed = self._reopen(search, model=True)

            with self.assertRaisesRegex(McaError, "Unconfirmed model plan"):
                resumed.run_opportunity(opportunity.opportunity_id, resume=True)

            with self.assertRaisesRegex(McaError, "Unconfirmed model plan"):
                resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        model.assert_awaited_once()
        self.assertFalse(search.search_calls)

    def test_cancelled_model_plan_allows_a_budgeted_restart(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)

        def cancel_charged_plan(*_args: Any, **_kwargs: Any) -> str:
            self.ledger.add_budget(self.run.run_id, opportunity.opportunity_id, "model_calls", 1)
            return domain.RC.S_CANCELLED

        with patch.object(runner, "_plan_round", new=cancel_charged_plan):
            result = runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(result.stop_reason, domain.RC.S_CANCELLED)

        with patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model:
            resumed = self._reopen(search, model=True)
            result = resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(result.stop_reason, domain.RC.S_REVIEWABLE)
        model.assert_awaited_once()
        self._assert_one_committed_request(opportunity)
        self.assertEqual(
            self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)["model_calls"], 2,
        )

    def test_cancelled_round_resumes_with_prior_stagnation_count(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search)
        runner.max_rounds = 2
        runner._stale_rounds = 2
        runner._save_round_boundary(self.run, opportunity, 1, "")

        with patch.object(runner, "_collect_round", return_value=domain.RC.S_CANCELLED):
            result = runner.run_opportunity(opportunity.opportunity_id, resume=True)
        self.assertEqual(result.stop_reason, domain.RC.S_CANCELLED)

        resumed = self._reopen(search)
        resumed.max_rounds = 2

        def read_stagnation(*_args: Any, **_kwargs: Any) -> str:
            self.assertEqual(resumed._stale_rounds, 2)
            return domain.RC.S_NO_NEW_FACT

        with patch.object(resumed, "_review_round", new=read_stagnation):
            result = resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(result.stop_reason, domain.RC.S_NO_NEW_FACT)
        original = self.ledger.get_task("QT-Q02-CRASH", self.run.run_id)
        self.assertEqual((original.status, original.attempts), (domain.TaskStatus.DONE, 1))

    def test_lost_sidecar_reuses_committed_plan_receipt(self) -> None:
        opportunity, search = self._stage_one_query()
        runner = self._runner(search, model=True)

        with patch.object(AsyncHttpClient, "post_json", side_effect=_finish_model_reply) as model:
            with self._crash_between_plan_receipt_and_graph_checkpoint(save_receipt=True):
                with self.assertRaisesRegex(RuntimeError, "before graph plan checkpoint"):
                    runner.run_opportunity(opportunity.opportunity_id)
            (self.base / "langgraph.sqlite").unlink()
            resumed = self._reopen(search, model=True)
            result = resumed.run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertEqual(result.stop_reason, domain.RC.S_REVIEWABLE)
        model.assert_awaited_once()
        self.assertEqual(len(search.search_calls), 1)
        self._assert_one_committed_request(opportunity)

    def test_final_round_uses_original_search_cursor_for_linked_read(self) -> None:
        create_graph_runner = partial(ResearchRunner, academic_engine="langgraph")
        with patch.object(test_agentic, "ResearchRunner", create_graph_runner):
            case = test_agentic.InstitutionEvidenceFollowupTests
            replay = case.test_final_round_resumes_exact_search_and_read_without_repeating_requests
            replay(self)
