"""Exercise dispatch order and budget contention through the batch runtime."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

from mca_harness import app, domain, store, util
from mca_harness.errors import ConfigError, McaError
from mca_harness.runtime.async_runtime import CancellationToken, ModelBudgetExceeded, RunCancelled
from mca_harness.runtime.langgraph_flow import check_unconfirmed_requests
from mca_harness.runtime.planner import LlmConfig, LlmPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.scheduling import (
    DispatchDeadlineReached,
    RequestScope,
    Scheduling,
    dispatch_external,
    dispatch_request,
    request_scope,
    unsent_request,
)
from mca_harness.tools.base import ExecutionResult, HttpResponse
from tests import test_acceptance
from tests.test_async_runtime import LocalAsyncServer


class BatchSchedulingTests(test_acceptance.AcceptanceBase):
    def task(
        self,
        opportunity: domain.Opportunity,
        name: str,
        *,
        card: str = "Q01",
        tool: str = "search_records",
        depends_on: tuple[str, ...] = (),
        **params: Any,
    ) -> domain.QueryTask:
        task = domain.QueryTask(
            name,
            self.run.run_id,
            opportunity.opportunity_id,
            card,
            "核对原件",
            tool,
            ("S29",),
            params=params,
            depends_on=depends_on,
            idempotency_key=name,
            created_at=test_acceptance.NOW,
        )
        self.ledger.add_task(task)
        return task

    def test_available_read_runs_while_an_unrelated_search_is_waiting(self) -> None:
        entity, opportunity = self.add_entity()
        found = self.task(opportunity, "fast")
        slow = self.task(opportunity, "slow")
        url = "https://example.com/original"
        original = self.task(
            opportunity,
            "original",
            card="READ",
            tool="read_document",
            depends_on=(found.task_id,),
            planned_read=True,
            search_task_id=found.task_id,
            url=url,
        )
        wrong = self.task(
            opportunity,
            "unconfirmed",
            card="READ",
            tool="read_document",
            depends_on=(found.task_id,),
            planned_read=True,
            search_task_id=found.task_id,
            url="https://example.com/unconfirmed",
        )
        slow_started = Event()
        original_started = Event()
        release_slow = Event()

        def execute(task, _opportunity, _entity, *, now):
            if task.task_id == slow.task_id:
                slow_started.set()
                self.assertTrue(release_slow.wait(5))
            if task.task_id == original.task_id:
                original_started.set()
            items = (
                (domain.ObservationItem("item", "原件", url),)
                if task.task_id == found.task_id
                else ()
            )
            return ExecutionResult(
                domain.ToolObservation(
                    "OBS-" + task.task_id,
                    task.run_id,
                    task.opportunity_id,
                    task.task_id,
                    task.tool,
                    items=items,
                    created_at=now,
                )
            )

        registry = type("Registry", (), {"execute": staticmethod(execute)})()
        runner = ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=registry,
            max_workers=2,
            scheduling=Scheduling(rolling=True),
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            completion = executor.submit(
                runner._execute_ready_tasks,
                self.run,
                opportunity,
                entity,
                0,
                now=test_acceptance.NOW,
                errors=[],
            )
            try:
                self.assertTrue(slow_started.wait(5))
                self.assertTrue(original_started.wait(5))
                self.assertFalse(completion.done())
            finally:
                release_slow.set()
            results = completion.result()
        self.assertEqual(
            {result.observation.task_id for result in results},
            {found.task_id, slow.task_id, original.task_id},
        )
        ids = [result.observation.task_id for result in results]
        self.assertLess(ids.index(found.task_id), ids.index(original.task_id))
        self.assertEqual(self.ledger.get_task(wrong.task_id).status, domain.TaskStatus.QUEUED)

    def test_optional_requests_cannot_spend_another_cards_first_allowance(self) -> None:
        _, first = self.add_entity(name="对象甲")
        _, second = self.add_entity(name="对象乙")
        mandatory = (
            self.task(first, "A1"),
            self.task(first, "A2", card="Q02"),
            self.task(second, "B1"),
        )
        extra = [self.task(first if i % 2 == 0 else second, f"extra-{i}") for i in range(8)]
        limits = {"opportunity_limit": 4, "run_limit": 5}
        self.ledger.reserve_first_requests(
            self.run.run_id,
            {first.opportunity_id: ("Q01", "Q02"), second.opportunity_id: ("Q01",)},
            **limits,
        )

        def spend(task: domain.QueryTask, first_card: str = "") -> bool:
            with store.Store(self.ledger.path) as peer:
                return peer.charge_tool_request(
                    task, protect_first=True, first_card=first_card, **limits
                )

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(sum(executor.map(spend, extra)), 2)
            self.assertTrue(all(executor.map(lambda task: spend(task, task.card_id), mandatory)))
        self.assertEqual(self.ledger.budget_used(self.run.run_id)["requests"], 5)
        self.assertFalse(spend(extra[0]))

    def test_origin_backoff_leaves_other_origins_ready_and_unsent_attempt_refundable(self) -> None:
        _, opportunity = self.add_entity()
        token = CancellationToken()
        task = self.task(opportunity, "limited-source")
        scope = RequestScope(
            self.ledger,
            self.run.run_id,
            opportunity.opportunity_id,
            task.task_id,
            Scheduling(),
            token,
            lambda: None,
        )
        sent = Event()
        held = Event()
        release = Event()

        def hold(_remaining):
            held.set()
            self.assertTrue(release.wait(5))
            return HttpResponse(429, "", {"retry-after": "60"})

        def waiting():
            binding = request_scope.set(scope)
            ticket = unsent_request.set(lambda: self.ledger.refund_unsent_tool_request(task))
            try:
                return dispatch_external("busy.example", lambda _: sent.set())
            finally:
                unsent_request.reset(ticket)
                request_scope.reset(binding)

        self.ledger.charge_tool_request(task, opportunity_limit=2, run_limit=2)
        with ThreadPoolExecutor(max_workers=3) as executor:
            first = executor.submit(
                dispatch_request, scope, "busy.example", hold, resource="external"
            )
            try:
                self.assertTrue(held.wait(5))
                second = executor.submit(waiting)
                other = executor.submit(
                    dispatch_request,
                    scope,
                    "available.example",
                    lambda _: "ready",
                    resource="external",
                )
                self.assertEqual(other.result(timeout=5), "ready")
                release.set()
                self.assertEqual(first.result(timeout=5).status, 429)
                token.cancel()
                with self.assertRaises(RunCancelled):
                    second.result(timeout=5)
            finally:
                release.set()
                token.cancel()
        self.assertFalse(sent.is_set())
        self.assertEqual(self.ledger.tool_requests_charged(self.run.run_id, task.task_id), 0)
        events = self.ledger.list_events(self.run.run_id, event_type="upstream_request_finished")
        self.assertEqual(sum(event["payload"]["sent"] for event in events), 2)

    def test_dispatch_stops_at_the_deadline_without_sending(self) -> None:
        _, opportunity = self.add_entity()
        scope = RequestScope(
            self.ledger,
            self.run.run_id,
            opportunity.opportunity_id,
            None,
            Scheduling(),
            CancellationToken(),
            lambda: 0,
        )
        with self.assertRaises(DispatchDeadlineReached):
            dispatch_request(
                scope, "deadline.example", lambda _: self.fail("request sent"), resource="external"
            )
        events = self.ledger.list_events(self.run.run_id, event_type="upstream_request_finished")
        self.assertFalse(events[0]["payload"]["sent"])

    def test_independent_model_scopes_share_capacity_and_charge_their_own_budget(self) -> None:
        _, first = self.add_entity(name="模型对象甲")
        _, second = self.add_entity(name="模型对象乙")
        in_flight = peak = 0
        data = json.dumps({"choices": [{"message": {"content": '{"ok":true}'}}]}).encode()

        async def respond(_reader, writer, _header, _body):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.04)
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(data)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + data
                )
                await writer.drain()
            finally:
                in_flight -= 1

        with LocalAsyncServer(respond) as server, ThreadPoolExecutor(max_workers=2) as executor:
            primary = LlmPlanner(
                self.config, LlmConfig(f"http://127.0.0.1:{server.port}/v1", "", "test")
            )
            planners = [primary.fork_for_opportunity(), primary.fork_for_opportunity()]
            try:
                for op, planner in zip((first, second), planners):
                    runner = ResearchRunner(
                        config=self.config,
                        store=self.ledger,
                        registry=object(),
                        planner=planner,
                        scheduling=Scheduling(model_in_flight=1),
                    )
                    runner._install_model_budget_hook(self.run.run_id, op.opportunity_id)
                calls = [executor.submit(planner._chat, "system", "user") for planner in planners]
                self.assertEqual([call.result(timeout=5) for call in calls], [{"ok": True}] * 2)
            finally:
                for planner in planners:
                    planner.close()
        self.assertEqual(peak, 1)
        for op in (first, second):
            budget = self.ledger.budget_used(self.run.run_id, op.opportunity_id)
            self.assertEqual(budget["model_calls"], 1)

    def test_model_retry_counts_starts_and_excludes_budget_denial(self) -> None:
        _, opportunity = self.add_entity()
        run_id, oid = self.run.run_id, opportunity.opportunity_id
        planner = LlmPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "test"))
        self.addCleanup(planner.close)
        runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=object(),
            planner=planner, scheduling=Scheduling(),
        )
        runner.enforcer.model_calls_per_opportunity = 2
        runner._install_model_budget_hook(run_id, oid)
        with patch(
            "mca_harness.runtime.planner.AsyncHttpClient.post_json",
            side_effect=ConnectionError("simulated"),
        ) as post:
            with self.assertRaises(ConfigError):
                planner._chat("system", "user")
            with self.assertRaises(ModelBudgetExceeded):
                planner._chat("system", "user")
        self.assertEqual(post.await_count, 2)
        self.assertEqual(self.ledger.budget_used(run_id, oid)["model_calls"], 2)
        events = self.ledger.list_events(run_id, opportunity_id=oid)
        started = {e["payload"]["request_id"] for e in events
                   if e["event_type"] == "upstream_request_started"}
        finished = [e["payload"] for e in events if e["event_type"] == "upstream_request_finished"]
        self.assertEqual(len(started), 2)
        self.assertEqual(len(finished), 3)
        self.assertEqual(started, {row["request_id"] for row in finished if row["sent"]})

    def test_verified_unsent_work_can_resume_but_an_unconfirmed_send_is_held(self) -> None:
        _, opportunity = self.add_entity()
        task = self.task(opportunity, "paused")
        for kind, payload in (
            ("tool_call_started", {}),
            ("tool_dispatch_paused", {"sent_or_unconfirmed": False}),
        ):
            self.ledger.log_event(
                self.run.run_id,
                "executing",
                kind,
                payload,
                opportunity_id=opportunity.opportunity_id,
                task_id=task.task_id,
            )
        check_unconfirmed_requests(self.ledger, self.run.run_id, opportunity.opportunity_id)
        self.ledger.log_event(
            self.run.run_id,
            "executing",
            "upstream_request_started",
            {"resource": "external"},
            opportunity_id=opportunity.opportunity_id,
            task_id=task.task_id,
        )
        with self.assertRaisesRegex(McaError, "Unconfirmed tool request"):
            check_unconfirmed_requests(
                self.ledger, self.run.run_id, opportunity.opportunity_id, transport_only=True
            )

    def test_same_frozen_inputs_keep_evidence_scores_and_windows_by_mode(self) -> None:
        observed = {}
        for profile in ("baseline", "rolling", "batch", "parallel-first"):
            with (
                self.subTest(profile=profile),
                patch.object(util, "utc_now_iso", return_value=test_acceptance.NOW),
            ):
                info = app.create_run(
                    inputs=[
                        test_acceptance.FIXTURES.parent / "demo_live_academic.csv",
                        test_acceptance.FIXTURES.parent / "demo_industry.csv",
                    ],
                    track="auto",
                    run_id="R-SCHEDULING",
                    out_dir=self.base / profile,
                )
                path = Path(info["run_dir"])
                result = app.run_batch(
                    path, offline=True, use_react=False, use_mcp=False, scheduling_profile=profile
                )
                self.assertFalse(result["failed_opportunities"], result["opportunities"])
                if profile == "rolling":
                    with self.assertRaisesRegex(ConfigError, "冻结的编排"):
                        app.run_batch(path, offline=True, resume=True, scheduling_profile="batch")
                with store.open_store(path / "ledger.sqlite") as ledger:
                    expected = ledger.list_opportunities("R-SCHEDULING")
                    docs = {doc.document_id: doc for doc in ledger.list_documents("R-SCHEDULING")}
                    observed[profile] = {
                        "documents": {(d.url, d.content_fingerprint) for d in docs.values()},
                        "opportunities": {
                            op.opportunity_id: (
                                op.window_status,
                                ledger.budget_used("R-SCHEDULING", op.opportunity_id),
                                {
                                    (
                                        claim.judgment_key,
                                        claim.validated_anchor,
                                        claim.quote,
                                        docs[claim.document_id].url,
                                    )
                                    for claim in ledger.list_claims(
                                        op.opportunity_id, "R-SCHEDULING", status="accepted"
                                    )
                                },
                                ledger.list_events(
                                    "R-SCHEDULING",
                                    opportunity_id=op.opportunity_id,
                                    event_type="q_card_coverage",
                                )[-1]["payload"],
                            )
                            for op in expected
                        },
                        "scores": result["scores"],
                    }
        baseline = observed.pop("baseline")
        self.assertGreaterEqual(len(baseline["documents"]), 4)
        for profile, outcome in observed.items():
            with self.subTest(profile=profile):
                self.assertEqual(outcome, baseline)
