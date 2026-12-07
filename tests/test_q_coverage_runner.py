"""Full-track Q scheduling with controlled source responses and hard budget limits."""

from mca_harness import domain
from mca_harness.events import EventType
from mca_harness.runtime.q_coverage import coverage_blocker, coverage_cards
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import ExecutionResult, make_result, source_status
from mca_harness.tools.connectors.base import BaseConnector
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
            request_count=1, created_at=now))


class FullCoverageRunnerTests(AcceptanceBase):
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
                self.assertEqual(payload["attempted"], len(eligible))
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
        class ChattySource(BaseConnector):
            def search(self, request, ctx):
                used = 1
                for _ in range(7):
                    if not ctx.reserve_request():
                        break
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
        })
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
