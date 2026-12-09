"""Offline tests of question-level retrieval-depth routing."""

import unittest
from dataclasses import replace

from mca_harness.domain import Dimension, Gap
from mca_harness.evidence.gap import G_MISSING_DIMENSION, G_WINDOW_UNKNOWN
from mca_harness.runtime.evidence_decision import EvidenceOption
from mca_harness.runtime.evidence_history import EvidenceRouteHistory
from mca_harness.runtime.retrieval_depth import RetrievalCandidate, route_retrieval_depth


class RetrievalDepthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.direction = Gap("G-direction", "RUN", "OPP", G_MISSING_DIMENSION, "核实实物任务",
                             dimension=Dimension.DIRECTION, suggested_cards=("Q02", "Q03"))
        self.integration = Gap("G-integration", "RUN", "OPP", G_MISSING_DIMENSION, "核实设备归属",
                               dimension=Dimension.INTEGRATION, suggested_cards=("Q04",))
        self.local = EvidenceOption("local", "Q02", "paper_methods", "回读原件",
                                    ("D-local",), estimated_requests=0,
                                    target_dimensions=("direction",))
        self.trace = EvidenceOption("trace", "Q03", "testing_lab", "沿方法核对执行方",
                                    ("D-method",), target_dimensions=("direction",))
        self.lookup = EvidenceOption("lookup", "Q04", "instrument_name", "取得设备原件",
                                     ("I-catalog",), target_dimensions=("integration",))

    def test_local_reuse_defers_only_external_work_for_the_same_gap(self) -> None:
        candidates = [RetrievalCandidate(self.trace, dependency_document_id="D-method"),
                      RetrievalCandidate(self.lookup), RetrievalCandidate(self.local)]
        plan = route_retrieval_depth(candidates, [self.direction, self.integration],
                                     requests_remaining=8, reserved_requests=3)
        self.assertEqual(plan.available_requests, 5)
        self.assertEqual(plan.local_options, (self.local,))
        self.assertEqual(plan.external_options, (self.lookup,))
        self.assertEqual({route.option_id: route.mode for route in plan.routes},
                         {"lookup": "lookup", "local": "reuse"})
        route, = plan.deferred
        self.assertEqual((route.option_id, route.mode, route.gap_id, route.reason),
                         ("trace", "trace", "G-direction", "local_first"))

    def test_grounded_chain_routes_to_trace_without_counting_first_probe_reserve(self) -> None:
        candidate = RetrievalCandidate(self.trace, dependency_document_id="D-method")
        plan = route_retrieval_depth([candidate], [self.direction], requests_remaining=8,
                                     reserved_requests=6)
        route, = plan.routes
        self.assertEqual(plan.external_options, (self.trace,))
        self.assertEqual(route.to_dict(), {
            "option_id": "trace", "card_id": "Q03", "gap_id": "G-direction",
            "gap_code": G_MISSING_DIMENSION, "mode": "trace", "evidence_ids": ["D-method"],
            "estimated_requests": 2, "reason": "original_dependency",
            "dependency_document_id": "D-method",
        })

    def test_zero_request_read_survives_when_reserve_uses_all_external_budget(self) -> None:
        plan = route_retrieval_depth(
            [RetrievalCandidate(self.lookup), RetrievalCandidate(self.local)],
            [self.direction, self.integration], requests_remaining=4, reserved_requests=4,
        )
        self.assertEqual(plan.local_options, (self.local,))
        self.assertFalse(plan.external_options)
        self.assertEqual(plan.deferred[0].reason, "request_reserve")

    def test_cost_accounts_for_measured_route_usage(self) -> None:
        costly = replace(self.lookup, history=EvidenceRouteHistory(1, 10, 0, {}))
        plan = route_retrieval_depth([RetrievalCandidate(costly)], [self.integration],
                                     requests_remaining=7, reserved_requests=3)
        self.assertFalse(plan.external_options)
        self.assertEqual(plan.deferred[0].estimated_requests, 5)
        self.assertEqual(plan.deferred[0].reason, "request_reserve")

    def test_unverified_dependencies_and_reuse_references_cannot_force_route(self) -> None:
        candidates = [RetrievalCandidate(self.trace, dependency_document_id="D-fake"),
                      RetrievalCandidate(replace(self.local, card_id="Q04", evidence_ids=())),
                      RetrievalCandidate(self.lookup)]
        plan = route_retrieval_depth(candidates, [], requests_remaining=2, reserved_requests=0)
        self.assertEqual(plan.external_options, (self.lookup,))
        self.assertFalse(plan.local_options)
        self.assertEqual({route.reason for route in plan.deferred},
                         {"missing_dependency", "missing_local_evidence"})

    def test_closed_gap_does_not_merge_other_cards_into_reuse_group(self) -> None:
        same_card = replace(self.trace, option_id="same-card", card_id="Q02")
        candidates = [RetrievalCandidate(self.local), RetrievalCandidate(same_card),
                      RetrievalCandidate(self.trace)]
        plan = route_retrieval_depth(candidates, [replace(self.direction, status="closed")],
                                     requests_remaining=4, reserved_requests=0)
        self.assertEqual(plan.external_options, (self.trace,))
        self.assertEqual(plan.deferred[0].option_id, "same-card")
        self.assertTrue(all(not route.gap_id for route in plan.routes))

    def test_contract_lifecycle_uses_its_own_window_gap(self) -> None:
        lifecycle = replace(self.trace, card_id="Q15", kind="project_procurement",
                            target_dimensions=("willingness",))
        window = Gap("G-window", "RUN", "OPP", G_WINDOW_UNKNOWN, "核实公告阶段")
        willingness = Gap("G-willingness", "RUN", "OPP", G_MISSING_DIMENSION, "确认建设意愿",
                          dimension=Dimension.WILLINGNESS, suggested_cards=("Q15",))
        plan = route_retrieval_depth(
            [RetrievalCandidate(lifecycle, "D-method")], [willingness, window],
            requests_remaining=2, reserved_requests=0,
        )
        self.assertEqual(plan.routes[0].gap_id, window.gap_id)


if __name__ == "__main__":
    unittest.main()
