"""Exercise retrieval-depth routing through the real opportunity task ledger."""

import sqlite3
from dataclasses import replace
from unittest.mock import patch

from mca_harness import domain
from mca_harness.evidence.gap import G_MISSING_DIMENSION, G_WINDOW_UNKNOWN
from mca_harness.runtime.evidence_history import EvidenceRouteHistory, evidence_route
from mca_harness.runtime.evidence_recovery import OriginalRecovery
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.store import Store
from mca_harness.tools.base import ExecutionResult
from tests.test_acceptance import AcceptanceBase, NOW


class RecordingTransport:
    """Use only an injected in-memory original and deterministic empty search results."""

    # Keep the online candidate compilers active, without opening a network connection.
    offline_only = False

    def __init__(self, ledger: Store, local: domain.DocumentVersion, text: str) -> None:
        self.ledger = ledger
        self.local = local
        self.text = text
        self.executed: list[domain.QueryTask] = []

    def execute(self, task: domain.QueryTask, _opportunity: domain.Opportunity,
                _entity: domain.Entity, *, now: str) -> ExecutionResult:
        self.executed.append(task)
        local = bool(task.params.get("historical_paper"))
        cost = 0 if local else 1
        self.ledger.add_budget(task.run_id, task.opportunity_id, "requests", cost)
        observation = domain.ToolObservation(
            f"OBS-{task.task_id}", task.run_id, task.opportunity_id, task.task_id, task.tool,
            status=domain.ObsStatus.OK if local else domain.ObsStatus.EMPTY,
            document_ids=(self.local.document_id,) if local else (), request_count=cost,
            actual_params=dict(task.params), created_at=now,
        )
        if local:
            return ExecutionResult(observation, (self.local,), {self.local.document_id: self.text})
        return ExecutionResult(observation)


class RetrievalDepthRunnerTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.opportunity = self.add_entity()
        self.text = "Porous specimen characterization. This supplement is already in the archive."
        doi = "10.1002/advs.202501111"
        url = f"https://doi.org/{doi}"
        self.original = self.add_document(text=self.text, source_id="S39", url=url)
        self.transport = RecordingTransport(self.ledger, self.original, self.text)
        self.runner = self.make_runner()
        self.save_gap("direction", "Q02", domain.Dimension.DIRECTION)
        self.save_gap("platform", "Q04", domain.Dimension.INTEGRATION)
        self.local = OriginalRecovery(
            "paper_methods", "Q02", "S39", doi, "I-paper", url, "读取已存同 DOI 论文", 0,
            {"url": url, "source_id": "S39", "document_ref": doi, "historical_paper": True},
        )
        self.direct = replace(self.local, requests=2,
                              read_params={"url": url, "source_id": "S39", "document_ref": doi})

    def make_runner(self) -> ResearchRunner:
        return ResearchRunner(config=self.config, store=self.ledger, registry=self.transport,
                              clock=lambda: NOW, max_workers=1)

    def save_gap(self, name: str, card: str, dimension: domain.Dimension | None, *,
                 reason: str = G_MISSING_DIMENSION) -> None:
        self.ledger.save_gaps([domain.Gap(
            f"gap-{name}", self.run.run_id, self.opportunity.opportunity_id,
            reason, f"核对{card}对应的缺口", dimension=dimension, suggested_cards=(card,),
        )])

    def record_platform_lead(self, *, read: bool = True) -> domain.DocumentVersion:
        title = "Quantitative imaging of porous materials"
        doi = "10.1234/analysis"
        method = "Transmission electron microscopy was performed using a scanning microscope."
        body = f"题名：{title}\n【正文节：Actual testing】\n{method}"
        document = self.add_document(text=body, title=title, source_id="S39",
                                     url=f"https://doi.org/{doi}")
        document = replace(document, identifiers={"doi": doi})
        self.ledger.upsert_document(document, text=body)
        item = domain.ObservationItem(
            "I-index", title, source_id="S03", doc_type=domain.DocType.PAPER,
            identifiers={"doi": doi, "author_affiliation_status": "matched"},
        )
        for label, tool, items, documents in (
            ("index", "search_papers", (item,), ()),
            ("methods", "read_document", (), (document.document_id,)),
        ):
            if label == "methods" and not read:
                continue
            self.ledger.record_observation(domain.ToolObservation(
                f"OBS-{label}", self.run.run_id, self.opportunity.opportunity_id, f"QT-{label}",
                tool, items=items, document_ids=documents, created_at=NOW,
            ))
        return document

    def leave_spare_requests(self, spare: int) -> int:
        options = self.runner._q_first_options(self.run, self.opportunity, self.entity, (), ())
        pending = sum(bool(sources) for sources in options.values())
        budget = self.runner.enforcer.budget(self.run.run_id, self.opportunity.opportunity_id)
        self.assertGreater(pending, 0)
        spent = budget.requests_remaining - pending - spare
        self.ledger.add_budget(self.run.run_id, self.opportunity.opportunity_id, "requests", spent)
        self.assertEqual(self.runner._q_spare_requests(self.run, self.opportunity, self.entity, ()),
                         spare)
        return spent

    def test_reuses_unread_contribution_in_current_original_without_network(self) -> None:
        self.save_gap("role", "Q03", domain.Dimension.DIRECTION)
        text = ("【正文节：Methods】\nPorous samples were prepared.\n\n"
                "【正文节：Author contributions】\nA. Chen performed the experiments.")
        doc = self.add_document(text=text, doc_type=domain.DocType.PAPER, source_id="S39")
        self.ledger.record_observation(domain.ToolObservation(
            "OBS-unread-role", self.run.run_id, self.opportunity.opportunity_id,
            "QT-existing-paper", "read_document", document_ids=(doc.document_id,), created_at=NOW,
            article_reading={"missing_fields": [{"document_id": doc.document_id, "field": "role",
                                                 "verify_next": "核实作者分工和实验执行者"}]},
        ))
        self.leave_spare_requests(0)
        self.assertTrue(self.runner._run_evidence_followups(
            self.run, self.opportunity, self.entity, 1, now=NOW, errors=[],
        ))
        task, = [row for row in self.ledger.list_tasks(self.opportunity.opportunity_id)
                 if row.params.get("retrieval_depth")]
        self.assertEqual(task.params["retrieval_depth"]["mode"], "reuse")
        self.assertEqual(task.params["retrieval_depth"]["gap_id"], "gap-role")
        self.assertEqual(task.params["document_ref"], doc.document_id)
        self.assertTrue(task.params["retained_passages"])
        self.assertEqual(self.transport.executed, [])
        self.assertFalse(self.runner._run_evidence_followups(
            self.run, self.opportunity, self.entity, 1, now=NOW, errors=[],
        ))

    def test_queued_wave_and_first_card_charge_are_atomic(self) -> None:
        first = domain.QueryTask("QT-wave-a", self.run.run_id, self.opportunity.opportunity_id,
                                 "Q04", "核对设备", "search_records", idempotency_key="wave-a")
        conflicting = replace(first, task_id="QT-wave-b")
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.add_tasks([first, conflicting], count_first_cards=True)
        self.assertEqual(self.ledger.list_tasks(self.opportunity.opportunity_id), [])
        counters = self.ledger.budget_used(self.run.run_id, self.opportunity.opportunity_id)
        self.assertEqual(counters.get("cards", 0), 0)

        next_stage = replace(conflicting, idempotency_key="wave-b")
        self.ledger.add_tasks([first, next_stage], count_first_cards=True)
        self.assertEqual(len(self.ledger.list_tasks(self.opportunity.opportunity_id)), 2)
        counters = self.ledger.budget_used(self.run.run_id, self.opportunity.opportunity_id)
        self.assertEqual(counters["cards"], 1)

    def test_local_reuse_and_distinct_trace_are_executed_once(self) -> None:
        document = self.record_platform_lead()
        self.leave_spare_requests(2)
        candidates = [("local-paper", self.local), ("web-paper", self.direct)]
        persist = self.runner._persist_execution

        def stop_after_local(*args, **kwargs):
            accepted = persist(*args, **kwargs)
            self.runner.cancel("模拟第一条路由已提交后中断")
            return accepted

        with patch.object(self.runner, "_pending_original_recoveries", return_value=candidates), \
                patch.object(self.runner, "_persist_execution", side_effect=stop_after_local):
            self.assertTrue(self.runner._run_evidence_followups(
                self.run, self.opportunity, self.entity, 1, now=NOW, errors=[],
            ))

        local, = self.transport.executed
        trace, = [task for task in self.ledger.list_tasks(self.opportunity.opportunity_id,
                                                         self.run.run_id)
                  if task.status == domain.TaskStatus.QUEUED]
        self.assertEqual((local.tool, local.params["retrieval_depth"]["mode"]),
                         ("read_document", "reuse"))
        route = trace.params["retrieval_depth"]
        self.assertEqual((trace.card_id, trace.sources, route["mode"]), ("Q04", ("S40",), "trace"))
        self.assertEqual(route["dependency_document_id"], document.document_id)
        self.assertEqual((local.params["retrieval_depth"]["gap_id"], route["gap_id"]),
                         ("gap-direction", "gap-platform"))
        self.assertIsNone(self.ledger.find_task_by_key(self.run.run_id, "web-paper"))
        saved = self.ledger.get_task(trace.task_id, self.run.run_id)
        self.assertEqual(saved.params["retrieval_depth"], route)

        resumed = self.make_runner()
        with patch.object(resumed, "_pending_original_recoveries", side_effect=AssertionError):
            self.assertTrue(resumed._run_evidence_followups(
                self.run, self.opportunity, self.entity, 1, now=NOW, errors=[], allow_new=False,
            ))
            self.assertFalse(resumed._run_evidence_followups(
                self.run, self.opportunity, self.entity, 1, now=NOW, errors=[], allow_new=False,
            ))
        self.assertEqual([task.task_id for task in self.transport.executed],
                         [local.task_id, trace.task_id])
        self.assertEqual(self.ledger.get_task(trace.task_id, self.run.run_id).status,
                         domain.TaskStatus.DONE)

    def test_first_search_reserve_does_not_block_zero_request_reuse(self) -> None:
        self.record_platform_lead()
        spent = self.leave_spare_requests(0)
        candidates = [("local-paper", self.local), ("web-paper", self.direct)]
        with patch.object(self.runner, "_pending_original_recoveries", return_value=candidates):
            self.assertTrue(self.runner._run_evidence_followups(
                self.run, self.opportunity, self.entity, 1, now=NOW, errors=[],
            ))

        local, = self.transport.executed
        self.assertEqual(local.params["retrieval_depth"]["mode"], "reuse")
        self.assertEqual(self.ledger.budget_used(self.run.run_id, self.opportunity.opportunity_id)
                         ["requests"], spent)

    def test_known_publisher_read_uses_single_lookup_without_local_copy(self) -> None:
        with patch.object(self.runner, "_pending_original_recoveries",
                          return_value=[("web-paper", self.direct)]):
            self.assertTrue(self.runner._run_evidence_followups(
                self.run, self.opportunity, self.entity, 1, now=NOW, errors=[],
            ))

        lookup, = self.transport.executed
        self.assertEqual(lookup.tool, "read_document")
        self.assertEqual(lookup.params["retrieval_depth"]["mode"], "lookup")
        self.assertFalse(lookup.params["retrieval_depth"].get("dependency_document_id"))

    def test_pre_router_snapshot_uses_legacy_single_branch_behavior(self) -> None:
        self.record_platform_lead()
        budgets = dict(self.config.thresholds.budgets)
        budgets.pop("adaptive_retrieval_depth")
        thresholds = replace(self.config.thresholds, raw={**self.config.thresholds.raw,
                                                          "budgets": budgets})
        config = replace(self.config, thresholds=thresholds)
        runner = ResearchRunner(config=config, store=self.ledger, registry=self.transport,
                                clock=lambda: NOW, max_workers=1)
        with patch.object(runner, "_pending_original_recoveries",
                          return_value=[("local-paper", self.local)]):
            self.assertTrue(runner._run_evidence_followups(
                self.run, self.opportunity, self.entity, 1, now=NOW, errors=[],
            ))

        local, = self.transport.executed
        self.assertTrue(local.params["historical_paper"])
        self.assertNotIn("retrieval_depth", local.params)

    def test_scoped_window_keeps_first_external_slot_when_only_one_fits(self) -> None:
        original = self.record_platform_lead()
        self.save_gap("window", "Q14", None, reason=G_WINDOW_UNKNOWN)
        self.leave_spare_requests(2)
        window = (
            "Q14", "S29", "核对同一项目的采购意向", "测试大学 多孔样品 采购意向",
            {"origin_document_id": original.document_id, "identifier": "多孔样品表征",
             "kind": "project_procurement", "stage": "title",
             "target_dimensions": ("willingness",)},
            {},
        )
        observations = self.ledger.list_observations(
            self.run.run_id, self.opportunity.opportunity_id,
        )
        platform, = [spec for spec in self.runner._evidence_followup_specs(
            self.run, self.opportunity, self.entity, observations,
        ) if spec[0] == "Q04"]
        with (
            patch.object(self.runner, "_pending_original_recoveries", return_value=[]),
            patch.object(self.runner, "_evidence_followup_specs", return_value=[platform, window]),
        ):
            self.assertTrue(self.runner._run_evidence_followups(
                self.run, self.opportunity, self.entity, 1, now=NOW, errors=[],
            ))

        task, = self.transport.executed
        self.assertEqual(task.params["evidence_followup"]["kind"], "project_procurement")
        self.assertEqual(task.params["retrieval_depth"]["gap_id"], "gap-window")
        saved = self.ledger.get_opportunity(self.opportunity.opportunity_id, self.run.run_id)
        self.assertEqual(saved.window_status, domain.WindowStatus.UNKNOWN)

    def test_only_new_affordable_original_extends_a_trace_to_the_next_round(self) -> None:
        document = self.record_platform_lead(read=False)
        source = domain.QueryTask(
            "QT-depth-lookup", self.run.run_id, self.opportunity.opportunity_id, "", "读取论文方法",
            "read_document", ("S39",), idempotency_key="depth-lookup",
            status=domain.TaskStatus.DONE,
            params={"evidence_followup": {"round_index": 1, "kind": "paper_methods"},
                    "retrieval_depth": {"mode": "lookup", "gap_id": "gap-direction"}},
        )
        discovery = domain.ToolObservation(
            "OBS-new-method", self.run.run_id, self.opportunity.opportunity_id, source.task_id,
            "read_document", document_ids=(document.document_id,), status=domain.ObsStatus.OK,
            created_at=NOW,
        )
        self.ledger.add_task(source)
        self.ledger.record_observation(discovery)
        gaps = self.ledger.list_gaps(self.opportunity.opportunity_id, self.run.run_id)

        def can_extend(index: int = 1, *, earlier: tuple[domain.ToolObservation, ...] = (),
                       source_task: domain.QueryTask = source) -> bool:
            observations = self.ledger.list_observations(
                self.run.run_id, self.opportunity.opportunity_id,
            )
            tasks = self.ledger.list_tasks(self.opportunity.opportunity_id, self.run.run_id)
            tasks = [source_task if task.task_id == source.task_id else task for task in tasks]
            return self.runner._has_adaptive_trace(
                self.run, self.opportunity, self.entity, index, (*earlier, *observations),
                tasks, (), gaps,
            )

        self.assertTrue(can_extend())
        duplicate = replace(discovery, observation_id="OBS-prior-copy", task_id="QT-prior-copy",
                            created_at="2026-11-24T23:00:00Z")
        self.assertFalse(can_extend(earlier=(duplicate,)))
        final_round = self.runner.max_rounds - 1
        final_task = replace(source, params={**source.params, "evidence_followup": {
            **source.params["evidence_followup"], "round_index": final_round,
        }})
        self.assertFalse(can_extend(final_round, source_task=final_task))
        with patch.object(self.runner, "_q_spare_requests", return_value=0):
            self.assertFalse(can_extend())
        route = evidence_route("search_records", "Q04", ("S40",),
                               "paper_instrument_topic:measured_platform")
        history = {route: EvidenceRouteHistory(1, 5, 0, {})}
        with patch.object(self.runner, "_q_spare_requests", return_value=2), patch(
            "mca_harness.runtime.runner.collect_evidence_history", return_value=history,
        ):
            self.assertFalse(can_extend())

        self.assertTrue(self.runner._run_evidence_followups(
            self.run, self.opportunity, self.entity, 2, now=NOW, errors=[],
        ))
        trace, = self.transport.executed
        self.assertEqual((trace.card_id, trace.params["retrieval_depth"]["dependency_document_id"]),
                         ("Q04", document.document_id))
        self.assertFalse(can_extend())
