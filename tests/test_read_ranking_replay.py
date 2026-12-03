import json
import unittest
from types import SimpleNamespace

from mca_harness.domain import ClaimStatus, ObsStatus, QueryTask, ToolObservation
from mca_harness.read_ranking_replay import _first_batch, _read_row, _same_evidence
from mca_harness.util import url_key


class ReadRankingReplayTests(unittest.TestCase):
    def test_first_queue_uses_persisted_execution_order_and_excludes_its_reads(self):
        def event(seq, kind, task=None, **payload):
            return {"seq": seq, "event_type": kind, "task_id": task, "payload": json.dumps({"payload": payload})}

        events = [event(1, "stage_transition", to="executing"),
                  event(2, "tool_call_started", "b"), event(3, "tool_call_started", "a"),
                  event(4, "read_planned", "read", url="https://repo.example/original"),
                  event(5, "tool_call_started", "read"), event(6, "stage_transition", to="verifying"),
                  event(7, "observation", "a", observation_id="obs-a"),
                  event(8, "observation", "b", observation_id="obs-b"),
                  event(9, "observation", "read", observation_id="obs-read"),
                  event(10, "stage_transition", to="gap_check")]
        tasks = tuple(SimpleNamespace(task_id=identifier) for identifier in ("a", "b", "read", "future"))
        observations = tuple(SimpleNamespace(task_id=identifier, observation_id=f"obs-{identifier}")
                             for identifier in ("b", "a", "read", "future"))
        result = _first_batch(events, tasks, observations)
        self.assertEqual([task.task_id for task in result.tasks], ["a", "b"])
        self.assertEqual([observation.task_id for observation in result.observations], ["a", "b"])
        self.assertEqual(result.historical_reads, ("https://repo.example/original",))

    def test_missing_archived_response_is_distinct_from_recorded_read_failure(self):
        url = "https://repo.example/original"
        task = QueryTask("new-read", "run", "opp", "READ", "", "read_document",
                         params={"url": url, "source_id": "S29"})
        failed = ToolObservation("obs-read", "run", "opp", "historical-read", "read_document",
                                 status=ObsStatus.DEGRADED, request_count=2)
        unknown_row, unknown_execution = _read_row(task, {}, {}, lambda _: None)
        self.assertEqual(unknown_row["status"], "unavailable")
        self.assertIsNone(unknown_row["recorded_requests"])
        self.assertIsNone(unknown_execution)
        failed_row, failure = _read_row(task, {(url_key(url), "S29"): failed}, {}, lambda _: None)
        self.assertEqual(failed_row["status"], "archived_failure")
        self.assertEqual(failed_row["recorded_requests"], 2)
        self.assertEqual(failure.observation.task_id, "new-read")

    def test_labeled_closure_needs_same_scope_and_cited_text(self):
        basis = dict(document_id="source", judgment_key="budget", support="support", claim_scope="unit",
                     applicable_unit="Site A", status=ClaimStatus.ACCEPTED,
                     citations=(SimpleNamespace(quote="Site A operates the shared instrument"),))
        expected = SimpleNamespace(**basis)
        self.assertTrue(_same_evidence(SimpleNamespace(**basis), expected))
        self.assertFalse(_same_evidence(SimpleNamespace(**(basis | {"applicable_unit": "Site B"})), expected))
        related = (SimpleNamespace(quote="Site A is part of the laboratory"),)
        self.assertFalse(_same_evidence(SimpleNamespace(**(basis | {"citations": related})), expected))
