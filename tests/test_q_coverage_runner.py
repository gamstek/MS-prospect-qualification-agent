"""Full-track Q scheduling with controlled source responses and hard budget limits."""

from dataclasses import replace
from unittest.mock import patch

from mca_harness import domain
from mca_harness.errors import PolicyDenied
from mca_harness.events import EventType
from mca_harness.runtime.context import PlanningContext
from mca_harness.runtime.context_budget import pack_planning_context
from mca_harness.runtime.q_coverage import coverage_blocker, coverage_cards
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.scheduling import Scheduling
from mca_harness.tools.base import (
    ConnectorContext, ExecutionResult, HttpRequest, HttpResponse, ReadRequest, SearchRequest,
    ToolDocument, ToolResult,
    make_result, scheduled_transport, source_status,
)
from mca_harness.tools.connectors.base import BaseConnector
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.publisher_papers import publisher_route
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import AcceptanceBase, NOW


class EarlyFinishPlanner:
    name = "heuristic"

    def propose_actions(self, _context):
        return [domain.ActionProposal(domain.ActionName.FINISH, stop_reason=domain.RC.S_NO_NEW_FACT)]


class FrozenSearch:
    offline_only = True

    def __init__(self, store):
        self.store = store
        self.cards = []

    def execute(self, task, opportunity, entity, *, now):
        self.cards.append(task.card_id)
        self.store.add_budget(task.run_id, task.opportunity_id, "requests", 1)
        status = domain.ObsStatus.BLOCKED if task.card_id == "Q02" else domain.ObsStatus.EMPTY
        return ExecutionResult(domain.ToolObservation(
            f"OBS-test-{task.task_id}", task.run_id, task.opportunity_id, task.task_id, task.tool,
            status=status, stop_reason="ACCESS_DENIED" if status == domain.ObsStatus.BLOCKED else None,
            actual_params={"fixture_requests": 1}, request_count=1, created_at=now))


class FullCoverageRunnerTests(AcceptanceBase):
    def test_zero_request_keeps_first_allowance_for_replacement_after_last_round(self) -> None:
        for profile in ("baseline", "parallel-first"):
            with self.subTest(profile=profile):
                _, opportunity = self.add_entity()
                playbook = replace(self.config.playbooks["academic"], first_round=("Q30", "Q15"),
                                   targeted_rounds=(), stages=())
                budgets = {**self.config.thresholds.budgets, "requests_per_opportunity": 1}
                thresholds = replace(self.config.thresholds,
                                     raw={**self.config.thresholds.raw, "budgets": budgets})
                config = replace(self.config, thresholds=thresholds,
                                 playbooks={**self.config.playbooks, "academic": playbook})
                urls = []
                calls = []

                def send(request: HttpRequest) -> HttpResponse:
                    urls.append(request.url)
                    return HttpResponse(200, url=request.url)

                transport = scheduled_transport(send)

                class Search(BaseConnector):
                    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
                        source, = request.sources
                        calls.append((request.card_id, source))
                        if source == "S29":
                            assert ctx.reserve_request and ctx.reserve_request()
                            return make_result(self.name, domain.ObsStatus.BLOCKED, request_count=2,
                                stop_reason="SEARCH_QUOTA_EXHAUSTED", per_source={source:
                                    source_status(source, domain.ObsStatus.BLOCKED, limited=True)})
                        transport(HttpRequest(config.sources[source].url))
                        return make_result(self.name, domain.ObsStatus.EMPTY, request_count=1,
                            per_source={source: source_status(source, domain.ObsStatus.EMPTY)})

                scheduling = Scheduling().with_profile(profile)
                registry = ToolRegistry(config, config.policy, self.ledger, {
                    "records": Search(name="search_records", source_ids=("S29", "S10")),
                }, scheduling=scheduling, transport_accounting=True)
                optional = domain.QueryTask(
                    "QT-spare-" + profile, self.run.run_id, opportunity.opportunity_id, "Q24",
                    "可选补查", "search_records", sources=("S10",),
                    params={"query": "测试对象额外补查"}, idempotency_key="spare-" + profile,
                )
                self.ledger.add_task(optional)
                runner = ResearchRunner(config=config, store=self.ledger, registry=registry,
                    planner=EarlyFinishPlanner(), clock=lambda: NOW, max_rounds=1,
                    scheduling=scheduling)

                with patch.object(runner, "_build_gaps", return_value=[]):
                    outcome = runner.run_opportunity(opportunity.opportunity_id)

                self.assertEqual(calls, [("Q30", "S29"), ("Q30", "S10")])
                self.assertEqual(urls, [config.sources["S10"].url])
                self.assertEqual(outcome.score.coverage, 0)
                observations = self.ledger.list_observations(
                    self.run.run_id, opportunity.opportunity_id,
                )
                optional_receipt, = [obs for obs in observations if obs.task_id == optional.task_id]
                self.assertEqual(optional_receipt.request_count, 0)
                self.assertEqual(optional_receipt.stop_reason, domain.RC.P_BUDGET_EXHAUSTED)
                replacement, = [task for task in self.ledger.list_tasks(opportunity.opportunity_id)
                                 if task.params.get("q_first_source")]
                self.assertEqual(replacement.sources, ("S10",))
                usage = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)
                self.assertEqual({key: usage[key] for key in ("cards", "requests")},
                                 {"cards": 1, "requests": 1})
                events = self.ledger.list_events(self.run.run_id,
                                                opportunity_id=opportunity.opportunity_id)
                sent, = [event["payload"] for event in events
                         if event["event_type"] == "upstream_request_started"]
                reserved = {e["payload"]["reservation_id"] for e in events
                            if e["event_type"] == "tool_request_reserved"}
                released = {e["payload"]["reservation_id"] for e in events
                            if e["event_type"] == "tool_request_released"}
                self.assertEqual(len(released), 2)
                self.assertEqual(reserved - released, {sent["reservation_id"]})
                audit, = self.ledger.list_events(
                    self.run.run_id, opportunity_id=opportunity.opportunity_id,
                    event_type=EventType.Q_CARD_COVERAGE.value,
                )
                rows = {row["card_id"]: row for row in audit["payload"]["cards"]}
                self.assertEqual(audit["payload"]["attempted"], 1)
                self.assertEqual(rows["Q30"]["first_probe_status"], "sent")
                self.assertEqual(rows["Q15"]["first_probe_status"], "prerequisite")

    def test_open_gap_can_revisit_a_card_during_the_sweep(self):
        entity, opportunity = self.add_entity()
        anchor = "低温原位样品交换装置"
        original = self.add_document(text=f"课题组试制了{anchor}。")
        claim = domain.Claim(
            "CL-test-revisit", self.run.run_id, opportunity.opportunity_id,
            entity.entity_id, "DIR-MENTION", domain.Dimension.DIRECTION,
            anchor, f"课题组试制了{anchor}。", "正文", original.document_id, original.source_id,
            support=domain.Support.BACKGROUND, status=domain.ClaimStatus.ACCEPTED,
        )
        self.ledger.add_claim(claim)

        class RevisitPlanner(EarlyFinishPlanner):
            def __init__(self):
                self.round = None

            def propose_actions(self, ctx):
                if self.round is not None or "Q24" not in ctx.coverage_revisit_cards:
                    return super().propose_actions(ctx)
                self.round = ctx.round_index
                card = next(card for card in pack_planning_context(ctx)["available_cards"]
                            if card["card_id"] == "Q24")
                assert card["coverage_revisit"] and "S29" in card["sources"]
                return [domain.ActionProposal(domain.ActionName.SEARCH, "装置接口手册", "Q24",
                    "search_records", {"query": f"{anchor} 数据接口 使用手册", "sources": ["S29"],
                    "revisit_basis": {"claim_id": reference, "anchor": anchor}})
                    for reference in ("CL-invented", claim.claim_id, claim.claim_id)]

        class RecordingSearch(FrozenSearch):
            def __init__(self, store):
                super().__init__(store)
                self.task_ids = []

            def execute(self, task, opportunity, entity, *, now):
                self.task_ids.append(task.task_id)
                return super().execute(task, opportunity, entity, now=now)

        planner = RevisitPlanner()
        transport = RecordingSearch(self.ledger)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=transport,
            planner=planner, clock=lambda: NOW, max_workers=1)
        runner.run_opportunity(opportunity.opportunity_id)
        tasks = self.ledger.list_tasks(opportunity.opportunity_id)
        revisits = [task for task in tasks if "q_coverage_revisit" in task.params]
        self.assertEqual(len(revisits), 1)
        revisit = revisits[0]
        self.assertEqual(revisit.sources, ("S29",))
        self.assertEqual(revisit.params["q_coverage_revisit"], {
            "claim_id": claim.claim_id, "document_id": original.document_id,
            "anchor": anchor, "round_index": planner.round,
        })
        sent_queries = []

        class Provider:
            name = "offline-revisit"

            def search(self, query: str, *, count: int, domain: str) -> list:
                sent_queries.append(query)
                return []

        connector = BochaSearchConnector(provider=Provider(), source_ids=("S29",), settings={
            "S29": {"query_template": "{unit} 通用制度", "query_hints": ["设备管理"]},
        })
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {"web": connector})
        self.addCleanup(registry.close)
        resolution = registry._plan_search(revisit, opportunity, entity)
        self.assertEqual([source for source, _ in resolution.calls], ["S29"])
        self.assertEqual(resolution.request.query, revisit.params["query"])
        self.assertEqual(resolution.source_queries, {})
        search = registry.execute(revisit, opportunity, entity, now=NOW)
        self.assertEqual(sent_queries, [revisit.params["query"]])
        self.assertEqual(search.observation.request_count, 1)
        for card, source in (("Q02", "S39"), ("Q04", "S40"), ("Q05", "S38")):
            with self.subTest(card=card), self.assertRaises(PolicyDenied):
                registry._plan_search(replace(revisit, card_id=card, sources=(source,)),
                                      opportunity, entity)
        plan = next(event["payload"] for event in self.ledger.list_events(self.run.run_id,
                    opportunity_id=opportunity.opportunity_id, event_type="plan_proposed")
                    if event["payload"]["round_index"] == planner.round)
        self.assertTrue(plan["q_cards_due"])
        calls = transport.task_ids
        first_tasks = [task for task in tasks if "q_coverage_rank" in task.params]
        self.assertTrue(all(calls.index(task.task_id) < calls.index(revisit.task_id)
                            for task in first_tasks if task.card_id in plan["q_cards_due"]))
        expected = [card.card_id for card in coverage_cards(self.config, domain.Track.ACADEMIC)
                    if not coverage_blocker(card, entity, opportunity, self.config)]
        self.assertEqual(list(dict.fromkeys(transport.cards)), expected)

        ctx = PlanningContext(self.run, opportunity, entity, "gap_check", planner.round + 1,
                              coverage_revisit_cards=("Q24",), claims=(claim,),
                              card_states=({"card_id": "Q24", "attempts": 1},))
        repeat = domain.ActionProposal(domain.ActionName.SEARCH, revisit.target_gap, "Q24",
            "search_records", {"query": revisit.params["query"], "sources": ["S29"],
            "revisit_basis": {"claim_id": claim.claim_id, "anchor": anchor}})
        self.assertIsNone(runner._coverage_revisit(ctx, [repeat], [revisit]))
        unrelated_template = replace(revisit, params={**revisit.params, "query": "不含线索的通用模板"})
        ctx.observations = (replace(search.observation, actual_params={
            **search.observation.actual_params, "query": unrelated_template.params["query"],
        }),)
        self.assertIsNone(runner._coverage_revisit(ctx, [repeat], [unrelated_template]))

    def test_resume_reuses_tool_results_and_releases_only_orphaned_reservations(self):
        entity, opportunity = self.add_entity()
        ledger, run = self.ledger, self.run

        class IdempotentSearch(FrozenSearch):
            def execute(self, task, opportunity, entity, *, now):
                if not self.store.claim_idempotency(run.run_id, task.idempotency_key,
                                                     "tool_call", ref=task.task_id, now=now):
                    raise AssertionError(f"Unexpected second call for {task.task_id}")
                return super().execute(task, opportunity, entity, now=now)

        def add_task(card_id):
            task = domain.QueryTask(f"QT-interrupted-{card_id}", run.run_id,
                                    opportunity.opportunity_id, card_id, "离线恢复", "search_records",
                                    idempotency_key=f"interrupted-{card_id}", created_at=NOW)
            ledger.add_task(task)
            return task

        first_transport = IdempotentSearch(ledger)
        interrupted = ResearchRunner(config=self.config, store=ledger, registry=first_transport,
            planner=EarlyFinishPlanner(), clock=lambda: NOW, max_workers=1)
        committed, staged, orphan, legacy = [add_task(cid) for cid in ("Q01", "Q03", "Q05", "Q06")]
        executions = interrupted._execute_tasks([committed, staged], run, opportunity, entity,
                                                0, now=NOW, errors=[])
        interrupted._persist_execution(executions[0], (), run, opportunity, 0, now=NOW)
        self.assertIsNone(ledger.staged_tool_result(run.run_id, committed.task_id))
        self.assertIsNotNone(ledger.staged_tool_result(run.run_id, staged.task_id))
        for task in (orphan, legacy):
            ledger.claim_idempotency(run.run_id, task.idempotency_key,
                                     "tool_call", ref=task.task_id)
            ledger.add_budget(run.run_id, opportunity.opportunity_id,
                              "requests", task_id=task.task_id)
        legacy.status = domain.TaskStatus.DONE
        legacy.stop_reason = domain.RC.P_DUPLICATE_TASK
        ledger.update_task(legacy)
        ledger.record_observation(domain.ToolObservation(
            "TO-legacy-zero", run.run_id, opportunity.opportunity_id, legacy.task_id, legacy.tool,
            status=domain.ObsStatus.EMPTY, request_count=0, stop_reason=domain.RC.P_DUPLICATE_TASK,
            created_at=NOW))
        ledger.save_checkpoint(domain.Checkpoint(
            "CP-interrupted", run.run_id, opportunity.opportunity_id, "executing",
            {"round_index": 0, "stop_reason": domain.RC.S_CANCELLED}, NOW))

        resumed_transport = IdempotentSearch(ledger)
        resumed = ResearchRunner(config=self.config, store=ledger, registry=resumed_transport,
            planner=EarlyFinishPlanner(), clock=lambda: NOW, max_workers=1)
        result = resumed.run_opportunity(opportunity.opportunity_id, resume=True)
        self.assertNotEqual(result.stop_reason, domain.RC.S_CANCELLED)
        self.assertEqual(first_transport.cards, ["Q01", "Q03"])
        self.assertNotIn("Q01", resumed_transport.cards)
        self.assertNotIn("Q03", resumed_transport.cards)
        self.assertEqual(resumed_transport.cards.count("Q05"), 1)
        self.assertEqual(resumed_transport.cards.count("Q06"), 1)
        self.assertIsNone(ledger.staged_tool_result(run.run_id, staged.task_id))
        self.assertEqual(ledger.budget_used(run.run_id, opportunity.opportunity_id)["requests"],
                         4 + len(resumed_transport.cards))
        receipt = ledger.list_events(run.run_id, event_type=EventType.RESUME_RECOVERY.value)[0]
        recovered = {row["task_id"]: row for row in receipt["payload"]["tool_work"]}
        self.assertNotIn(committed.task_id, recovered)
        self.assertEqual(recovered[staged.task_id]["action"], "reuse_saved_result")
        self.assertEqual(recovered[orphan.task_id]["recorded_requests"], 1)
        self.assertEqual(recovered[legacy.task_id]["action"], "retry_without_saved_result")

    def test_cancellation_preserves_incomplete_round_for_resume(self):
        class InterruptedRound(ResearchRunner):
            def _round(self, *args, **kwargs):
                self.cancel_token.cancel("离线模拟取消")
                return domain.RC.S_CANCELLED

        _, opportunity = self.add_entity()
        transport = FrozenSearch(self.ledger)
        runner = InterruptedRound(config=self.config, store=self.ledger, registry=transport,
                                  planner=EarlyFinishPlanner(), clock=lambda: NOW)
        stopped = runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(stopped.stop_reason, domain.RC.S_CANCELLED)
        checkpoint = self.ledger.get_last_checkpoint(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(checkpoint["state"]["rounds"], 0)

        # A final checkpoint produced by older code could count its cancelled last round.
        self.ledger.save_checkpoint(domain.Checkpoint(
            "CP-legacy-final-cancelled", self.run.run_id, opportunity.opportunity_id, "freezing",
            {"rounds": runner.max_rounds, "stop_reason": domain.RC.S_CANCELLED}, NOW))
        restarted = ResearchRunner(config=self.config, store=self.ledger, registry=transport,
                                    planner=EarlyFinishPlanner(), clock=lambda: NOW)
        resumed = restarted.run_opportunity(opportunity.opportunity_id, resume=True)
        self.assertNotEqual(resumed.stop_reason, domain.RC.S_CANCELLED)
        self.assertTrue(transport.cards)

    def test_both_tracks_finish_card_sweep_after_empty_or_blocked_results(self):
        for track in (domain.Track.ACADEMIC, domain.Track.INDUSTRY):
            with self.subTest(track=track):
                entity, opportunity = self.add_entity(track=track)
                transport = FrozenSearch(self.ledger)
                runner = ResearchRunner(config=self.config, store=self.ledger, registry=transport,
                    planner=EarlyFinishPlanner(), clock=lambda: NOW, max_workers=1)
                result = runner.run_opportunity(opportunity.opportunity_id)
                cards = coverage_cards(self.config, track)
                eligible = [card.card_id for card in cards
                            if not coverage_blocker(card, entity, opportunity, self.config)]
                self.assertGreater(len(eligible), 10)
                mandatory = [task.card_id for task in self.ledger.list_tasks(opportunity.opportunity_id)
                             if "q_coverage_rank" in task.params]
                self.assertCountEqual(mandatory, eligible)
                first = list(dict.fromkeys(card for card in transport.cards if card in eligible))
                self.assertEqual(first, eligible)
                receipt, = self.ledger.list_events(self.run.run_id, opportunity_id=opportunity.opportunity_id,
                                                   event_type=EventType.Q_CARD_COVERAGE.value)
                payload = receipt["payload"]
                self.assertEqual(payload["attempted"], 0)
                self.assertEqual(payload["fixture_attempted"], len(eligible))
                by_id = {row["card_id"]: row["status"] for row in payload["cards"]}
                self.assertEqual(by_id["Q15"], "pending")
                self.assertEqual(by_id["Q24"], "no_support")
                self.assertEqual(by_id["Q29"], "no_support")
                if track == domain.Track.ACADEMIC:
                    self.assertEqual(by_id["Q02"], "unavailable")
                else:
                    self.assertIn("Q04", first)
                self.assertEqual(result.score.coverage, 0)

    def test_depleted_model_budget_does_not_erase_public_card_attempts(self):
        class NoModel(EarlyFinishPlanner):
            name = "react"

            def propose_actions(self, _context):
                raise AssertionError("The model should not be called when its budget is exhausted.")

        _, opportunity = self.add_entity()
        transport = FrozenSearch(self.ledger)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=transport,
            planner=NoModel(), clock=lambda: NOW, max_workers=1)
        self.ledger.add_budget(self.run.run_id, opportunity.opportunity_id, "model_calls",
                               runner.enforcer.model_calls_per_opportunity)
        runner.run_opportunity(opportunity.opportunity_id)
        self.assertIn("Q29", transport.cards)
        self.assertEqual(self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)["model_calls"],
                         runner.enforcer.model_calls_per_opportunity)

    def test_hard_request_budget_leaves_unissued_cards_pending(self):
        _, opportunity = self.add_entity()
        transport = FrozenSearch(self.ledger)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=transport,
            planner=EarlyFinishPlanner(), clock=lambda: NOW)
        self.ledger.add_budget(self.run.run_id, opportunity.opportunity_id, "requests",
                               runner.enforcer.requests_per_opportunity)
        runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(transport.cards, [])
        receipt, = self.ledger.list_events(self.run.run_id, opportunity_id=opportunity.opportunity_id,
                                           event_type=EventType.Q_CARD_COVERAGE.value)
        self.assertEqual(receipt["payload"]["attempted"], 0)

    def test_chatty_connectors_cannot_spend_reserve_for_untried_cards(self):
        transport = scheduled_transport(lambda request: HttpResponse(200, url=request.url))
        request_url = HttpRequest("https://fixture.example/lookup")

        class ChattySource(BaseConnector):
            def search(self, request, ctx):
                transport(request_url)
                used = 1
                for _ in range(7):
                    if not ctx.reserve_request():
                        break
                    transport(request_url)
                    used += 1
                source = request.sources[0]
                return make_result(self.name, domain.ObsStatus.EMPTY, request_count=used,
                                   per_source={source: source_status(source, domain.ObsStatus.EMPTY)})

        entity, opportunity = self.add_entity()
        paper_sources = ("S03", "S04", "S31", "S32", "S39")
        record_sources = tuple(source for source in self.config.sources if source not in paper_sources)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {
            "papers": ChattySource(name="search_papers", source_ids=paper_sources),
            "records": ChattySource(name="search_records", source_ids=record_sources),
        }, transport_accounting=True)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry,
            planner=EarlyFinishPlanner(), clock=lambda: NOW, max_workers=2)
        runner.run_opportunity(opportunity.opportunity_id)
        tasks = {task.task_id: task for task in self.ledger.list_tasks(opportunity.opportunity_id)}
        observed = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)
        sent = {tasks[obs.task_id].card_id for obs in observed if obs.request_count > 0}
        eligible = {card.card_id for card in coverage_cards(self.config, domain.Track.ACADEMIC)
                    if not coverage_blocker(card, entity, opportunity, self.config)}
        self.assertEqual(sent, eligible)
        used = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)["requests"]
        self.assertEqual(used, runner.enforcer.requests_per_opportunity)

    def test_matched_paper_gets_a_publisher_read_from_optional_budget(self) -> None:
        doi = "10.1016/j.actamat.2025.121212"
        title = "Preparation of thin films and atomic force microscopy"
        article = "Thin film samples were prepared and measured by atomic force microscopy."
        original = self.add_document(text=article, title=title, url=publisher_route(doi),
                                     source_id="S39")
        paper_sources = ("S03", "S04", "S31", "S32", "S39")
        record_sources = tuple(sid for sid in self.config.sources if sid not in paper_sources)

        class NoAdditionalActions(EarlyFinishPlanner):
            def propose_claims(self, _context: object) -> list[domain.ClaimProposal]:
                return []

        for profile, matched, spare in (("baseline", True, 4), ("parallel-first", True, 4),
                                        ("baseline", False, 4), ("parallel-first", True, 3)):
            with self.subTest(profile=profile, matched=matched, spare=spare):
                publisher_requests: list[str] = []
                transport = scheduled_transport(lambda request: HttpResponse(200, url=request.url))
                request_url = HttpRequest("https://fixture.example/paper")

                class SearchAndRead(BaseConnector):
                    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
                        sid = request.sources[0]
                        transport(request_url)
                        count = 1
                        for _ in range(7):
                            if not ctx.reserve_request():
                                break
                            transport(request_url)
                            count += 1
                        items = ()
                        if request.card_id == "Q02" and sid == "S03" and count >= 2:
                            items = (domain.ObservationItem(
                                "I-index", title, url=f"https://doi.org/{doi}", source_id=sid,
                                doc_type=domain.DocType.PAPER, publish_date="2025-03-01",
                                identifiers={"doi": doi, "author_affiliation_status": (
                                    "matched" if matched else "unverified")},
                            ),)
                        status = domain.ObsStatus.OK if items else domain.ObsStatus.EMPTY
                        return make_result(self.name, status, items=items, request_count=count,
                                           per_source={sid: source_status(sid, status)})

                    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
                        sid = request.source_id
                        transport(request_url)
                        if sid == "S39":
                            publisher_requests.append(request.document_ref)
                            if ctx.reserve_request():
                                transport(request_url)
                            if ctx.reserve_request():
                                transport(request_url)
                                return make_result("read_document", domain.ObsStatus.OK,
                                                   documents=(ToolDocument(original, article),),
                                                   request_count=3)
                        return make_result("read_document", domain.ObsStatus.EMPTY, request_count=1)

                entity, opportunity = self.add_entity(attrs={"main_direction": "薄膜制样与表征"})
                covered = {card.card_id for card in coverage_cards(self.config, opportunity.track)
                           if not coverage_blocker(card, entity, opportunity, self.config)}
                self.assertIn("Q02", covered)
                cap = len(covered) + spare
                config = replace(self.config, thresholds=replace(self.config.thresholds, raw={
                    **self.config.thresholds.raw, "budgets": {
                        **self.config.thresholds.budgets, "requests_per_opportunity": cap,
                    },
                }))
                scheduling = Scheduling().with_profile(profile)
                registry = ToolRegistry(config, config.policy, self.ledger, {
                    "papers": SearchAndRead(name="search_papers", source_ids=paper_sources),
                    "records": SearchAndRead(name="search_records", source_ids=record_sources),
                    "reader": SearchAndRead(name="read_document"),
                }, scheduling=scheduling, transport_accounting=True)
                runner = ResearchRunner(config=config, store=self.ledger, registry=registry,
                                        planner=NoAdditionalActions(), scheduling=scheduling,
                                        clock=lambda: NOW, max_workers=2)
                result = runner.run_opportunity(opportunity.opportunity_id)
                tasks = {task.task_id: task for task in self.ledger.list_tasks(
                    opportunity.opportunity_id, self.run.run_id)}
                observations = self.ledger.list_observations(self.run.run_id,
                                                             opportunity.opportunity_id)
                self.assertEqual({tasks[obs.task_id].card_id for obs in observations
                                  if obs.request_count and obs.tool.startswith("search_")}, covered)
                self.assertLessEqual(sum(obs.request_count for obs in observations), cap)
                if matched and spare >= 4:
                    self.assertEqual(publisher_requests, [doi], (
                        result.stop_reason,
                        [(tasks[obs.task_id].card_id, obs.tool, obs.request_count, obs.item_count,
                          obs.stop_reason, list(obs.per_source)) for obs in observations],
                        [event["payload"] for event in self.ledger.list_events(
                            self.run.run_id, opportunity_id=opportunity.opportunity_id,
                            event_type=EventType.RETRIEVAL_DEPTH_ROUTED.value)],
                    ))
                    receipt, = [obs for obs in observations if original.document_id in obs.document_ids]
                    self.assertEqual(receipt.request_count, 3)
                    self.assertEqual(tasks[receipt.task_id].params["evidence_decision"]["phase"],
                                     "verified_paper_original")
                else:
                    self.assertEqual(publisher_requests, [])
                    if not matched:
                        self.assertEqual(sum(obs.request_count for obs in observations), cap)
