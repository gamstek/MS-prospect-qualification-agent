from __future__ import annotations

from types import SimpleNamespace

from mca_harness.domain import ActionName, ActionProposal, BusinessWorkflow, Dimension, ObsStatus, Track, WorkflowStep
from mca_harness.evidence.gap import G_MISSING_DIMENSION, build_gaps
from mca_harness.runtime.context import build_planning_context
from mca_harness.runtime.planner import HeuristicPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import build_item, make_result
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import AcceptanceBase, NOW
from tests.test_tools import ScriptedConnector


class CardCoverageTests(AcceptanceBase):
    def test_one_card_issues_source_specific_queries_and_reads_distinct_originals(self):
        entity, opportunity = self.add_entity(track=Track.INDUSTRY, name="示例材料科技有限公司",
                                             unit="示例材料科技有限公司", attrs={"main_direction": "粉体材料"})
        filings = [build_item(title=f"研发项目披露 {index}", url=f"https://www.cninfo.com.cn/docs/{index}",
                              source_id="S11", publisher=entity.canonical_name, doc_type="annual_report")
                   for index in range(3)]
        test_report = build_item(title="粉体配方中试检测", url="https://www.btbu.edu.cn/lab/test-record.html",
                                 source_id="S29", publisher="示例发布单位", doc_type="project_record")
        connectors = {
            "web_discovery": ScriptedConnector(name="search_records", source_ids=("S14",), connector_type="web_discovery",
                                               outcomes=[make_result("search_records", ObsStatus.EMPTY)]),
            "bocha": ScriptedConnector(name="search_records", source_ids=("S29",), connector_type="bocha",
                                       outcomes=[make_result("search_records", ObsStatus.OK, items=[test_report])]),
            "cninfo": ScriptedConnector(name="search_records", source_ids=("S11",), connector_type="cninfo",
                                        outcomes=[make_result("search_records", ObsStatus.OK, items=filings)]),
        }
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, connectors)
        self.addCleanup(registry.close)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry,
                                planner=HeuristicPlanner(self.config), clock=lambda: NOW)
        runner.reads_per_observation = 2
        action = ActionProposal(action=ActionName.SEARCH, tool="search_records", card_id="Q10", target_gap="核实测",
                                params={"query": f"{entity.canonical_name} 专利实施例", "sources": ["S14"]})
        task = runner._build_task(action, self.run, opportunity, entity, NOW)
        self.assertEqual(task.sources, ("S14", "S29", "S11"))
        self.ledger.add_task(task)
        result = registry.execute(task, opportunity, entity, now=NOW)

        self.assertEqual(len(connectors["web_discovery"].search_calls), 1)
        self.assertEqual(connectors["web_discovery"].search_calls[0].query, action.params["query"])
        self.assertIn("检测报告", connectors["bocha"].search_calls[0].query)
        self.assertIn("研发项目", connectors["cninfo"].search_calls[0].query)
        self.assertEqual(result.observation.request_count, 3)
        self.assertEqual(set(result.observation.actual_params["source_queries"]), {"S29", "S11"})
        reads = runner._auto_read_tasks([result], self.run, opportunity, entity, now=NOW)
        self.assertEqual([read.sources for read in reads], [("S11",), ("S29",)])
        for read in reads:
            self.assertEqual(read.params["search_task_id"], task.task_id)
            self.assertIn("同族", runner._reading_question(self.run.run_id, SimpleNamespace(task_id=read.task_id)))

    def test_new_cards_are_selected_for_business_gaps_on_both_tracks(self):
        verified = WorkflowStep("passed", "已核")
        missing = WorkflowStep("pending", "待补证")
        for track in Track:
            with self.subTest(track=track):
                entity, opportunity = self.add_entity(track=track)
                playbook = self.config.playbooks[track.value]
                self.assertTrue({"Q27", "Q28", "Q29", "Q30"} <= set(playbook.targeted_rounds))
                score = SimpleNamespace(qualification={"status": "pass"}, dimensions={}, window_status="in_research",
                                        business_workflow=BusinessWorkflow(verified, missing, WorkflowStep("waiting", "待前一步")))
                gaps = build_gaps(opportunity, score, [], self.config, run_id=self.run.run_id)
                self.assertIn("Q27", gaps[0].suggested_cards)
                score.business_workflow = BusinessWorkflow(verified, verified, missing)
                gaps = build_gaps(opportunity, score, [], self.config, run_id=self.run.run_id)
                self.assertEqual(gaps[0].suggested_cards, ("Q28", "Q29"))
                funding = next(gap for gap in gaps if gap.reason_code == G_MISSING_DIMENSION
                               and gap.dimension == Dimension.PURCHASING_POWER)
                self.assertEqual(funding.suggested_cards[0], "Q30")
                context = build_planning_context(run=self.run, opportunity=opportunity, entity=entity,
                    stage="gap_check", round_index=1, gaps=gaps, claims=[], documents=[], observations=[], tasks=[],
                    config=self.config, cards_remaining=2, rounds_remaining=1, requests_remaining=8, requests_used=0)
                actions = HeuristicPlanner(self.config).propose_actions(context)
                self.assertEqual([action.card_id for action in actions], ["Q28", "Q29"])
