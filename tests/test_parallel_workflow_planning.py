from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mca_harness.domain import BusinessWorkflow, OpportunityScore, Run, ToolObservation, Track, WorkflowStep
from mca_harness.evidence.gap import BUSINESS_GAP_CODES, build_gaps
from mca_harness.runtime.context import BudgetView, PlanningContext
from mca_harness.runtime.evidence_decision import EvidenceOption, business_gaps_by_option, choose_evidence_next
from mca_harness.runtime.planner import HeuristicPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.store import open_store
from tests.test_scoring import CFG, NOW, make_entity, make_opp


def workflow_config(enabled):
    qualification = {**CFG.thresholds.raw["qualification"], "parallel_evidence_workflow": enabled}
    return replace(CFG, thresholds=replace(CFG.thresholds, raw={**CFG.thresholds.raw, "qualification": qualification}))


def build_for(track, *, parallel=True, intent="waiting", need="waiting", association="pending"):
    opportunity = make_opp(track=track)
    workflow = BusinessWorkflow(WorkflowStep(association, "实际材料任务待核"),
                                WorkflowStep(intent, "正式意愿待核"), WorkflowStep(need, "需求待核"))
    score = OpportunityScore("SC-1", opportunity.run_id, opportunity.opportunity_id, track,
        qualification={"status": "pass"}, academic_workflow=workflow if track is Track.ACADEMIC else None,
        industry_workflow=workflow if track is Track.INDUSTRY else None)
    return build_gaps(opportunity, score, [], workflow_config(parallel), run_id=opportunity.run_id)


class ParallelWorkflowPlanningTests(unittest.TestCase):
    def test_both_tracks_can_seek_intent_and_preview_while_association_is_pending(self):
        for track in Track:
            with self.subTest(track=track):
                prefix = f"G_{track.value.upper()}"
                active = [gap for gap in build_for(track) if gap.reason_code in BUSINESS_GAP_CODES]
                self.assertEqual([gap.reason_code for gap in active], [f"{prefix}_ASSOCIATION",
                    f"{prefix}_INTENT", f"{prefix}_NEED_PREVIEW"])
                self.assertIn("预研", active[-1].description)
                older = [gap.reason_code for gap in build_for(track, parallel=False)
                         if gap.reason_code in BUSINESS_GAP_CODES]
                self.assertEqual(older, [f"{prefix}_ASSOCIATION"])
                self.assertFalse(build_for(track, association="stopped"))

    def test_affordable_intent_can_be_selected_before_unresolved_association(self):
        gaps = build_for(Track.ACADEMIC)
        association = EvidenceOption("association", "Q03", "field_trial", "核对材料实测", ("D1",),
                                     estimated_requests=4, target_dimensions=("direction",))
        intent = EvidenceOption("intent", "Q14", "procurement_window", "核对课题组建设原件", ("D2",),
                                estimated_requests=1, target_dimensions=("willingness",))
        preview = EvidenceOption("preview", "Q28", "operating_record", "查排队基线", ("D3",),
                                 estimated_requests=2, target_dimensions=("pain",))
        options = [association, intent, preview]
        branches = business_gaps_by_option(options, gaps)
        self.assertEqual(branches, {"association": "G_ACADEMIC_ASSOCIATION", "intent": "G_ACADEMIC_INTENT",
                                    "preview": "G_ACADEMIC_NEED_PREVIEW"})
        decision = choose_evidence_next(options, requests_remaining=5, option_gap_codes=branches,
            missing_weights={"direction": 20, "willingness": 20, "pain": 25},
            model=lambda _: {"option_ids": ["association"]})
        self.assertEqual(decision.option_ids, ("intent", "preview"))
        self.assertEqual(decision.method, "rule")

    def test_preview_respects_verified_external_testing_role(self):
        gaps = build_for(Track.INDUSTRY, association="passed", intent="pending")
        inventory = EvidenceOption("inventory", "Q29", "operating_record", "核企业设备", ("D1",),
                                   estimated_requests=1, target_dimensions=("automation",))
        external = EvidenceOption("external", "Q28", "handoff", "核委外样品交接", ("D2",),
                                  estimated_requests=2, target_dimensions=("integration",))
        options = [inventory, external]
        decision = choose_evidence_next(options, requests_remaining=2, max_choices=1, role="external",
            option_gap_codes=business_gaps_by_option(options, gaps), missing_weights={"automation": 10, "integration": 10})
        self.assertEqual(decision.option_ids, ("external",))
        self.assertIn("外部测试方", decision.reason)

    def test_heuristic_offers_all_three_branches_for_one_remaining_card(self):
        config = workflow_config(True)
        for track in Track:
            with self.subTest(track=track), TemporaryDirectory() as folder:
                entity = make_entity(track=track)
                opportunity = make_opp(track=track, stage="planning")
                run = Run(opportunity.run_id, "2026-11-30")
                baseline = tuple(config.playbooks[track.value].first_round)
                gaps = tuple(build_for(track))
                ctx = PlanningContext(run, opportunity, entity, "planning", 1, gaps,
                    tried_cards=baseline, available_cards=(config.cards[gaps[0].suggested_cards[0]],),
                    budget=BudgetView(round_index=1, cards_remaining=1, rounds_remaining=1, requests_remaining=60))
                planner = HeuristicPlanner(config)
                self.assertEqual(len(planner.propose_actions(ctx)), 1)
                ctx.observations = (ToolObservation("OBS-1", run.run_id, opportunity.opportunity_id,
                                                    "QT-1", "search_records"),)
                proposals = planner.propose_actions(ctx)
                self.assertEqual({p.card_id for p in proposals},
                                 {next((card for card in gap.suggested_cards if card not in baseline), gap.suggested_cards[0])
                                  for gap in gaps if gap.reason_code in BUSINESS_GAP_CODES})
                with open_store(Path(folder) / "ledger.sqlite") as store:
                    store.create_run(run)
                    store.add_entity(entity)
                    store.add_opportunity(opportunity)
                    runner = ResearchRunner(config=config, store=store, registry=object(), planner=planner)
                    budget = runner.enforcer.budget(run.run_id, opportunity.opportunity_id)
                    store.add_budget(run.run_id, opportunity.opportunity_id, "cards", budget.cards_remaining - 1)
                    chosen, audit = runner._choose_planned_actions(ctx, proposals, now=NOW)
                    self.assertEqual(len(chosen), 1)
                    self.assertEqual(len(audit), 1)
                    store.add_budget(run.run_id, opportunity.opportunity_id, "requests", budget.requests_remaining - 1)
                    self.assertEqual(runner._choose_planned_actions(ctx, proposals, now=NOW), ([], {}))
