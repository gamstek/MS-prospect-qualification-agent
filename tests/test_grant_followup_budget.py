"""Offline Q05 admission controls with synthetic originals and transport receipts."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

from mca_harness import domain as d
from mca_harness.events import EventType
from mca_harness.runtime.lead_followup import GrantFollowupBudget, grant_followup_budget
from mca_harness.runtime.q_coverage import coverage_receipt
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.scheduling import dispatch_external
from mca_harness.tools.base import HttpResponse
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import SearchHit
from tests.test_acceptance import NOW, AcceptanceBase


class _EmptyTransport:
    name = "synthetic"

    def search(self, query: str, *, count: int, domain: str) -> list[SearchHit]:
        dispatch_external("search.example", lambda _: HttpResponse(200, b"[]", {}, ""))
        return []


class GrantFollowupBudgetTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.op = self.add_entity(name="示例甲", unit="示例大学")
        self.runner = self.new_runner()

    def new_runner(self) -> ResearchRunner:
        registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.ledger,
            {
                "search": BochaSearchConnector(provider=_EmptyTransport()),
            },
            transport_accounting=True,
        )
        return ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=registry,
            clock=lambda: NOW,
            max_workers=1,
        )

    def event(self, kind: EventType, task_id: str, **payload: object) -> None:
        self.ledger.log_event(
            self.run.run_id,
            "executing",
            kind,
            payload,
            opportunity_id=self.op.opportunity_id,
            task_id=task_id,
            now=NOW,
        )

    def complete(
        self,
        suffix: str,
        code: str,
        stage: str = "grant_issuer",
        *,
        statuses: tuple[int, ...] = (200,),
        hit: bool = False,
        changes: dict | None = None,
        final_status: d.TaskStatus = d.TaskStatus.DONE,
        resumed: bool = False,
        first: bool = False,
    ) -> None:
        run_id, op_id = self.run.run_id, self.op.opportunity_id
        source = "S33" if stage == "grant_campus" else "S29"
        proof = {
            "kind": "project_number",
            "identifier": code,
            "stage": stage,
            "funding_acknowledgment": True,
            "grant_priority": 1,
            "publisher_host": "prior.example",
            "campus_document_id": "prior-campus",
            "exact_number_institution": stage == "grant_institution",
        }
        task = d.QueryTask(
            f"task-{suffix}",
            run_id,
            op_id,
            "Q05",
            "",
            "search_records",
            (source,),
            params={} if first else {"evidence_followup": proof},
            idempotency_key=f"fixture-{suffix}",
            created_at=NOW,
        )
        self.ledger.add_task(task)
        task_id = task.task_id
        self.event(EventType.TOOL_CALL_STARTED, task_id)
        if resumed:
            self.event(
                EventType.UPSTREAM_REQUEST_STARTED,
                task_id,
                resource="external",
                source_id=source,
                request_id=f"{suffix}-interrupted",
            )
            self.event(EventType.TOOL_CALL_STARTED, task_id)
        for index, status in enumerate(statuses):
            receipt = {
                "request_id": f"{suffix}-send-{index}",
                "resource": "external",
                "source_id": source,
            }
            self.event(EventType.UPSTREAM_REQUEST_STARTED, task_id, **receipt)
            if status:
                self.event(
                    EventType.UPSTREAM_REQUEST_FINISHED,
                    task_id,
                    **receipt,
                    sent=True,
                    responded=True,
                    status=status,
                )
        items = (d.ObservationItem("fixture-hit", "合成录取条目", source_id=source),) if hit else ()
        obs = d.ToolObservation(
            f"obs-{suffix}",
            run_id,
            op_id,
            task_id,
            task.tool,
            status=d.ObsStatus.OK if hit else d.ObsStatus.EMPTY,
            per_source={source: {"status": "ok" if hit else "empty", "count": int(hit)}},
            items=items,
            request_count=len(statuses),
            created_at=NOW,
        )
        obs = replace(obs, **(changes or {}))
        self.event(EventType.TOOL_RESULT_STAGED, task_id, observation_id=obs.observation_id)
        self.ledger.record_observation(obs, completed_task=replace(task, status=final_status))
        self.event(EventType.OBSERVATION, task_id, observation_id=obs.observation_id)

    def budget(self) -> GrantFollowupBudget:
        run, op = self.run.run_id, self.op.opportunity_id
        return grant_followup_budget(
            self.ledger.list_tasks(op, run),
            self.ledger.list_observations(run, op),
            self.ledger.list_events(run, opportunity_id=op),
            run_id=run,
            opportunity_id=op,
            attempts=self.runner.enforcer.card_attempts_max,
        )

    def seed_empties(self) -> None:
        routes = ("grant_issuer", "grant_campus", "grant_institution")
        for index in range(6):
            self.complete(
                str(index),
                f"5200010{index}",
                routes[index % len(routes)],
                statuses=(200, 200) if index == 0 else (200,),
            )

    def paper(
        self,
        suffix: str,
        codes: str = "",
        *,
        doi_suffix: str | None = None,
        date: str = "2025-01-01",
        article_number: str = "",
    ) -> None:
        quote = f"Project reference {article_number} supported the synthetic experiment."
        text = (
            f"Synthetic article {suffix}\nAcknowledgments\n"
            "This work was funded by the National Natural Science Foundation of China "
            f"({codes})."
        )
        if article_number:
            text = f"{quote}\n{text}"
        doc = self.add_document(
            text=text,
            doc_type=d.DocType.PAPER,
            source_id="S39",
            url=f"https://doi.org/10.1234/{suffix}",
            publish_date=date,
        )
        doc.identifiers["doi"] = f"10.1234/{doi_suffix or suffix}"
        task_id = f"read-{suffix}"
        obs = d.ToolObservation(
            f"obs-{suffix}",
            self.run.run_id,
            self.op.opportunity_id,
            task_id,
            "read_document",
            document_ids=(doc.document_id,),
            request_count=0,
            created_at=NOW,
        )
        if article_number:
            obs.article_reading = {
                "leads": [
                    {
                        "kind": "project_number",
                        "value": article_number,
                        "quote": quote,
                        "document_id": doc.document_id,
                    }
                ]
            }
        self.ledger.record_observation(obs, [doc], {doc.document_id: text})
        self.event(EventType.OBSERVATION, task_id, observation_id=obs.observation_id)
        self.ledger.add_claim(
            d.Claim(
                f"claim-{suffix}",
                self.run.run_id,
                self.op.opportunity_id,
                self.entity.entity_id,
                judgment_key="DIR-IDENTITY",
                dimension=d.Dimension.DIRECTION,
                fact="合成作者原件",
                quote="合成作者原件",
                document_id=doc.document_id,
                locator="题名页",
                status=d.ClaimStatus.ACCEPTED,
                fact_class="direction.identity",
            )
        )

    def state(self) -> tuple:
        run, op = self.run.run_id, self.op.opportunity_id
        return (
            self.ledger.list_tasks(op, run),
            self.ledger.list_observations(run, op),
            self.ledger.list_claims(op, run),
        )

    def options(self) -> dict[str, str | None]:
        tasks, observations, _ = self.state()
        specs, *_ = self.runner._compile_evidence_followups(
            self.run,
            self.op,
            self.entity,
            1,
            observations,
            tasks,
        )
        return {
            proof["identifier"]: proof.get("stage")
            for _, _, _, _, proof, _, _ in specs.values()
            if proof.get("kind") == "project_number"
        }

    def score_and_first_probes(self) -> tuple:
        tasks, observations, claims = self.state()
        score = self.runner._evaluate(
            self.op, claims, self.runner._documents(self.run.run_id), cutoff=self.run.cutoff_date
        )
        sent, _ = self.ledger.external_request_activity(self.run.run_id, self.op.opportunity_id)
        receipt = coverage_receipt(
            self.config,
            self.op,
            self.entity,
            tasks=tasks,
            observations=observations,
            claims=claims,
            sent_by_task=sent,
        )
        first_options = self.runner._q_first_options(
            self.run,
            self.op,
            self.entity,
            tasks,
            claims,
            observations,
        )
        budget = self.runner.enforcer.budget(self.run.run_id, self.op.opportunity_id)
        first_status = {row["card_id"]: row["first_probe_status"] for row in receipt["cards"]}
        return score.to_dict(), first_status, first_options, budget

    def test_same_candidates_before_and_after_cap(self) -> None:
        weak = {f"5200020{index}" for index in range(1, 7)}
        strong = {"52000211", "52000212"}
        self.paper("weak", ", ".join(sorted(weak)))
        self.paper("repeat-a", "52000211")
        self.paper("repeat-b", "52000211")
        self.paper("named", "52000212 to 示例甲")
        profile = self.add_document(
            text="示例甲\n示例大学教授",
            doc_type=d.DocType.NEWS,
            source_id="S33",
            title="示例甲",
            publisher="示例大学",
            url="https://faculty.example.edu.cn/szdw/profile.htm",
        )
        self.ledger.record_observation(
            d.ToolObservation(
                "obs-profile",
                self.run.run_id,
                self.op.opportunity_id,
                "read-profile",
                "read_document",
                document_ids=(profile.document_id,),
                created_at=NOW,
            )
        )
        self.complete("first-probe", "not-a-grant", first=True)
        self.seed_empties()
        failure = {"status": d.ObsStatus.DEGRADED}
        self.complete("issuer-a", "52000201", statuses=(), changes=failure)
        self.complete("issuer-b", "52000202", statuses=(), changes=failure)
        self.complete("campus-b", "52000202", "grant_campus", statuses=(), changes=failure)
        self.assertEqual(self.budget().empty_count, 6)
        marker = "mca_harness.runtime.runner.grant_followup_budget"
        with patch(marker, return_value=GrantFollowupBudget(6, 0)):
            control = self.options()
            before = self.score_and_first_probes()
        self.assertEqual(set(control), strong | weak)
        self.assertEqual(control["52000201"], "grant_campus")
        self.assertEqual(control["52000202"], "grant_institution")
        self.assertEqual(control["52000203"], "grant_issuer")
        self.assertEqual(set(self.options()), strong)
        self.assertEqual(self.score_and_first_probes(), before)
        self.assertEqual(before[1]["Q05"], "sent")
        self.assertTrue(before[2])
        self.runner = self.new_runner()
        self.assertEqual(set(self.options()), strong)
        (audit, *_) = [
            event["payload"]
            for event in self.ledger.list_events(self.run.run_id)
            if event["payload"].get("reason") == "q05_cross_route_empty"
        ]
        self.assertEqual(
            audit,
            {
                "card_id": "Q05",
                "status": "paused",
                "reason": "q05_cross_route_empty",
                "consecutive_empty_projects": 6,
                "empty_threshold": 6,
                "paused_projects": 6,
            },
        )

    def test_only_complete_independent_empty_results_count_and_valid_hit_resets(self) -> None:
        for index in range(5):
            self.complete(f"before-{index}", f"5200030{index}")
        self.complete("duplicate-number", "52000300", "grant_campus", statuses=(200, 200))
        self.complete("not-sent", "52000311", statuses=(), changes={"request_count": 1})
        self.complete("unfinished", "52000312", statuses=(0,))
        self.complete("refused", "52000313", statuses=(403,))
        self.complete("failed-transport", "52000314", statuses=(200, 503))
        self.complete("partial", "52000315", changes={"status": d.ObsStatus.PARTIAL})
        self.complete("retry", "52000316", changes={"retry_count": 1})
        self.complete("cached", "52000317", changes={"request_count": 0})
        self.complete("fixture", "52000318", changes={"actual_params": {"fixture_requests": 1}})
        self.complete("offline", "52000325", changes={"actual_params": {"offline_only": True}})
        self.complete("duplicate-task", "52000319", changes={"stop_reason": d.RC.P_DUPLICATE_TASK})
        self.complete("failed-task", "52000320", final_status=d.TaskStatus.FAILED)
        self.assertEqual(self.budget().empty_count, 5)
        self.complete("resumed", "52000321", resumed=True)
        self.assertTrue(self.budget().paused)
        self.complete("cached-hit", "52000322", statuses=(), hit=True)
        self.assertTrue(self.budget().paused)
        self.complete("hit", "52000323", hit=True)
        self.complete("duplicate-after-hit", "52000300")
        self.complete("new-after-hit", "52000324")
        self.assertEqual(self.budget().empty_count, 1)

    def test_cross_opportunity_and_run_events_do_not_nudge_the_streak(self) -> None:
        self.seed_empties()
        tasks, observations, _ = self.state()
        events = self.ledger.list_events(self.run.run_id, opportunity_id=self.op.opportunity_id)
        for field in ("run_id", "opportunity_id"):
            with self.subTest(field=field):
                changed = [
                    {**event, field: "other"} if event["task_id"] == "task-5" else event
                    for event in events
                ]
                budget = grant_followup_budget(
                    tasks,
                    observations,
                    changed,
                    run_id=self.run.run_id,
                    opportunity_id=self.op.opportunity_id,
                    attempts=2,
                )
                self.assertEqual(budget.empty_count, 5)

    def test_new_in_window_original_can_reopen_one_lead(self) -> None:
        self.paper("early", "52000401")
        self.seed_empties()
        self.paper("in-window", "52000402")
        self.paper("new-copy", "52000403", doi_suffix="early")
        self.paper("out-of-window", "52000404", date="2019-01-01")
        self.assertEqual(set(self.options()), {"52000402"})
        self.complete("valid-hit", "52000402", hit=True)
        self.assertEqual(set(self.options()), {"52000401", "52000402", "52000403", "52000404"})

    def test_number_from_article_text_obeys_same_cap_without_losing_repeated_dois(self) -> None:
        self.paper("single-body", article_number="G52000701")
        self.paper("body-repeat-a", article_number="G52000702")
        self.paper("body-repeat-b", article_number="G52000702")
        self.assertEqual(set(self.options()), {"G52000701", "G52000702"})
        self.seed_empties()
        self.assertEqual(set(self.options()), {"G52000702"})

    def test_paused_weak_only_wave_does_not_call_model_or_tools(self) -> None:
        self.paper("weak-only", "52000501, 52000502")
        self.seed_empties()
        for adaptive in (False, True):
            with (
                self.subTest(adaptive=adaptive),
                patch.object(self.runner, "adaptive_retrieval_depth", adaptive),
                patch.object(self.runner.planner, "_chat_claims", create=True) as model,
                patch.object(self.runner.registry, "execute") as tool,
            ):
                self.assertFalse(
                    self.runner._run_evidence_followups(
                        self.run,
                        self.op,
                        self.entity,
                        1,
                        now=NOW,
                        errors=[],
                    )
                )
                model.assert_not_called()
                tool.assert_not_called()

    def test_real_runner_stages_one_empty_for_two_local_transport_responses(self) -> None:
        self.paper("transport", "52000601")
        self.assertTrue(
            self.runner._run_evidence_followups(
                self.run,
                self.op,
                self.entity,
                1,
                now=NOW,
                errors=[],
            )
        )
        (_, observations, _) = self.state()
        (search,) = [obs for obs in observations if obs.tool == "search_records"]
        self.assertEqual((search.status, search.request_count), (d.ObsStatus.EMPTY, 2))
        self.assertEqual(self.budget().empty_count, 1)
