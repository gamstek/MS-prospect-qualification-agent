"""Test scope and request accounting for the evidence ranking history."""

from dataclasses import replace
import unittest

from mca_harness.domain import AccessLevel, ObsStatus, ObservationItem, QueryTask, Support, TaskStatus, ToolObservation
from mca_harness.runtime.evidence_history import EvidenceRouteHistory, collect_evidence_history, evidence_route
from tests.test_scoring import CFG, CUTOFF, OPP_ID, RUN_ID, make_claim, make_doc


class EvidenceHistoryTests(unittest.TestCase):
    @staticmethod
    def _task(task_id, *, card="Q05", tool="search_records", sources=("S29",), **params):
        return QueryTask(task_id, RUN_ID, OPP_ID, card, "核对原件", tool, sources=sources, params=params,
                         status=TaskStatus.DONE)

    @staticmethod
    def _observation(task, *, number=1, documents=(), items=(), **actual_params):
        return ToolObservation(f"TO-{task.task_id}", task.run_id, task.opportunity_id, task.task_id, task.tool,
                               request_count=number, actual_params=actual_params, document_ids=documents,
                               items=items)

    def test_cost_counts_search_read_and_attachment_once_with_scoped_anchors(self):
        exact = self._task("exact", sources=("S29", "S41"), evidence_followup={"kind": "project_evidence", "stage": "equipment"})
        read = self._task("read", card="READ", tool="read_document", evidence_followup_search_task_id=exact.task_id)
        attachment = self._task("attach", card="READ", tool="read_document", lab_parent_id="D-notice")
        documents = {doc_id: make_doc(doc_id, text_chars=90) for doc_id in ("D-notice", "D-attachment")}
        search_result = self._observation(exact, number=2, items=(ObservationItem("I-1", "材料工程项目"),))
        first_read = self._observation(read, documents=("D-notice",))
        appendix = self._observation(attachment, documents=("D-attachment",))
        accepted = make_claim("C-pain", "pain.bottleneck_located", 3, document_id="D-attachment")
        background = make_claim("C-background", "direction.material_method_task", 3, document_id="D-attachment",
                                support=Support.BACKGROUND)
        unrelated = make_claim("C-other", "direction.material_method_task", 3, document_id="D-notice",
                               opportunity_id="OTHER")
        history = collect_evidence_history([exact, read, attachment], [search_result, first_read, appendix, appendix],
                                           [accepted, background, unrelated], documents=documents, config=CFG, cutoff=CUTOFF)
        key = evidence_route("search_records", "Q05", ("S41", "S29"), "project_evidence:equipment")
        self.assertEqual(history, {key: EvidenceRouteHistory(1, 4, 1, {"pain": 1})})

    def test_skips_offline_zero_cost_and_hit_awaiting_a_read(self):
        offline = self._task("offline")
        uncharged = self._task("uncharged")
        metadata = self._task("meta")
        pending = self._task("pending")
        queued = replace(self._task("queued", tool="read_document", search_task_id=pending.task_id), status=TaskStatus.QUEUED)
        empty = self._task("empty", sources=())
        item = ObservationItem("I-2", "元数据候选")
        docs = {"D-meta": make_doc("D-meta", text_chars=90, access_level=AccessLevel.METADATA)}
        observations = [self._observation(offline, offline_only=True), self._observation(uncharged, number=0),
                        self._observation(metadata, documents=("D-meta",), items=(item,)),
                        self._observation(pending, items=(item,)),
                        replace(self._observation(empty), status=ObsStatus.EMPTY)]
        history = collect_evidence_history([offline, uncharged, metadata, pending, queued, empty], observations, [],
                                           documents=docs, config=CFG, cutoff=CUTOFF)
        card = CFG.cards["Q05"]
        expected = evidence_route("search_records", card.card_id, (*card.source_ids, *card.source_queries))
        self.assertEqual(history, {expected: EvidenceRouteHistory(1, 1, 0, {})})

    def test_exact_direct_read_does_not_share_search_or_broad_read_history(self):
        direct = self._task("direct", card="", tool="read_document", sources=("S39",),
                            evidence_followup={"kind": "paper_methods"})
        broad = self._task("broad", card="READ", tool="read_document", sources=("S39",))
        docs = {"D-1": make_doc(text_chars=61, access_level=AccessLevel.MANUAL_TRANSCRIPTION)}
        claim = make_claim("C-1", "direction.material_method_task", 3)
        history = collect_evidence_history([direct, broad], [self._observation(direct, documents=("D-1",)),
                                           self._observation(broad, number=3)], [claim],
                                           documents=docs, config=CFG, cutoff=CUTOFF)
        self.assertEqual(history[evidence_route("read_document", "", ("S39",), "paper_methods")],
                         EvidenceRouteHistory(1, 1, 1, {"direction": 1}))
        self.assertEqual(history[evidence_route("read_document", "READ", ("S39",))], EvidenceRouteHistory(1, 3, 0, {}))


if __name__ == "__main__":
    unittest.main()
