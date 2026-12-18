"""Test scope and request accounting for the evidence ranking history."""

import unittest
from dataclasses import replace

from mca_harness.domain import (
    AccessLevel,
    ClaimStatus,
    Dimension,
    Gap,
    ObservationItem,
    ObsStatus,
    QueryTask,
    Support,
    TaskStatus,
    ToolObservation,
)
from mca_harness.runtime.evidence_decision import EvidenceOption
from mca_harness.runtime.evidence_history import (
    EvidenceRouteHistory,
    collect_evidence_history,
    evidence_route,
)
from mca_harness.runtime.runner import ResearchRunner
from tests.test_acceptance import NOW, AcceptanceBase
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

    def test_only_usable_originals_can_yield_a_hit(self) -> None:
        task = self._task("read", tool="read_document")
        row = self._observation(task, documents=("D-1",))
        claim = make_claim("C", "direction.material_method_task", 3)
        key = evidence_route("read_document", "Q05", ("S29",))
        original = make_doc(text_chars=82)
        for changes in (
            {"text_chars": 0},
            {"access_level": AccessLevel.ABSTRACT},
            {"access_level": AccessLevel.METADATA},
            {"access_level": AccessLevel.INDEX},
            {"content_fingerprint": ""},
            {"locator_kind": "none"},
            {"url": ""},
            {"run_id": "OTHER"},
            {"document_id": "D-other"},
            {"publish_date": "2026-11-26"},
            {"publish_date": "2019-01-01"},
        ):
            with self.subTest(changes=changes):
                docs = {"D-1": replace(original, **changes)}
                self.assertEqual(
                    collect_evidence_history(
                        [task],
                        [row],
                        [claim],
                        documents=docs,
                        config=CFG,
                        cutoff=CUTOFF.isoformat(),
                    ),
                    {key: EvidenceRouteHistory(1, 1, 0, {})},
                )
        for status in (ObsStatus.BLOCKED, ObsStatus.EMPTY, ObsStatus.DEGRADED):
            with self.subTest(status=status):
                self.assertEqual(
                    collect_evidence_history(
                        [task],
                        [replace(row, status=status)],
                        [claim],
                        documents={"D-1": original},
                        config=CFG,
                        cutoff=CUTOFF,
                    ),
                    {key: EvidenceRouteHistory(1, 1, 0, {})},
                )

    def test_background_conflicts_and_untraceable_claims_are_not_gains(self) -> None:
        task = self._task("read", tool="read_document")
        row = replace(self._observation(task, documents=("D-1",)), status=ObsStatus.PARTIAL)
        claim = make_claim("C", "direction.material_method_task", 3)
        docs = {"D-1": make_doc(text_chars=90)}
        key = evidence_route("read_document", "Q05", ("S29",))
        for claims in (
            [replace(claim, support=Support.BACKGROUND)],
            [replace(claim, locator="")],
            [replace(claim, quote=" ")],
            [replace(claim, claim_scope="group")],
            [replace(claim, validated_anchor=0)],
            [replace(claim, source_id="S40")],
            [replace(claim, run_id="OTHER")],
            [replace(claim, opportunity_id="OTHER")],
            [claim, replace(claim, claim_id="K", status=ClaimStatus.CONFLICT, document_id="D-2")],
        ):
            with self.subTest(claims=claims):
                self.assertEqual(
                    collect_evidence_history(
                        [task], [row], claims, documents=docs, config=CFG, cutoff=CUTOFF
                    ),
                    {key: EvidenceRouteHistory(1, 1, 1, {})},
                )
        rebuttal = make_claim("C0", "willingness.rebuttal_cancelled", 0, support=Support.REBUTTAL)
        self.assertEqual(
            collect_evidence_history(
                [task],
                [row],
                [claim, rebuttal, rebuttal],
                documents=docs,
                config=CFG,
                cutoff=CUTOFF,
            ),
            {key: EvidenceRouteHistory(1, 1, 1, {"direction": 1, "willingness": 1})},
        )

    def test_first_original_receipt_wins_even_if_its_search_started_later(self) -> None:
        first = self._task("early-search")
        read = self._task("late-read", tool="read_document", search_task_id=first.task_id)
        direct = self._task("direct", tool="read_document", card="READ")
        again = self._task("repeat", tool="read_document", card="READ")
        docs = {
            "D-1": make_doc(text_chars=71),
            "mirror": make_doc("mirror", text_chars=71, content_fingerprint="fp-D-1"),
            "D-2": make_doc("D-2", text_chars=80),
        }
        rows = [
            replace(self._observation(first), created_at="01"),
            replace(self._observation(read, documents=("mirror", "D-1")), created_at="03"),
            replace(self._observation(direct, documents=("D-1",)), created_at="02"),
            replace(self._observation(again, documents=("D-2",)), created_at="04"),
        ]
        claim = make_claim("C", "direction.material_method_task", 3)
        claims = [claim, replace(claim, claim_id="C2", document_id="D-2")]
        expected = {
            evidence_route("search_records", "Q05", ("S29",)): EvidenceRouteHistory(1, 2, 0, {}),
            evidence_route("read_document", "READ", ("S29",)): EvidenceRouteHistory(
                2, 2, 2, {"direction": 1}
            ),
        }
        for order in (rows, list(reversed(rows))):
            self.assertEqual(
                collect_evidence_history(
                    [first, read, direct, again, read],
                    order,
                    claims,
                    documents=docs,
                    config=CFG,
                    cutoff=CUTOFF,
                ),
                expected,
            )

    def test_mixed_chain_cannot_borrow_hits_from_abstract_or_local_cache(self) -> None:
        search = self._task("search")
        local = self._task("local", tool="read_document", search_task_id=search.task_id)
        paid = self._task("paid", tool="read_document", search_task_id=search.task_id)
        rows = [
            self._observation(search, documents=("D-1",)),
            self._observation(local, documents=("D-2",), number=0),
            self._observation(paid, documents=("D-3",)),
        ]
        docs = {
            "D-1": make_doc(text_chars=70, access_level=AccessLevel.ABSTRACT),
            "D-2": make_doc("D-2", text_chars=90),
            "D-3": make_doc("D-3", text_chars=95),
        }
        claim = make_claim("C1", "direction.material_method_task", 3)
        claims = [claim, replace(claim, claim_id="C2", document_id="D-2")]
        self.assertEqual(
            collect_evidence_history(
                [search, local, paid], rows, claims, documents=docs, config=CFG, cutoff=CUTOFF
            ),
            {evidence_route("search_records", "Q05", ("S29",)): EvidenceRouteHistory(1, 2, 1, {})},
        )

    def test_cached_original_prevents_later_paid_credit_without_adding_trials(self) -> None:
        local = self._task("cached", tool="read_document")
        paid = self._task("paid", tool="read_document")
        rows = [
            replace(self._observation(local, documents=("D-1",), number=0), created_at="01"),
            replace(self._observation(paid, documents=("D-1",)), created_at="02"),
        ]
        history = collect_evidence_history(
            [local, paid],
            rows,
            [make_claim("C", "direction.material_method_task", 3)],
            documents={"D-1": make_doc(text_chars=100)},
            config=CFG,
            cutoff=CUTOFF,
        )
        key = evidence_route("read_document", "Q05", ("S29",))
        self.assertEqual(history, {key: EvidenceRouteHistory(1, 1, 0, {})})

    def test_fixture_mixed_scope_and_ambiguous_links_do_not_calibrate(self) -> None:
        first = self._task("first")
        other = replace(self._task("other"), opportunity_id="OTHER")
        ambiguous = self._task(
            "ambiguous",
            tool="read_document",
            search_task_id="first",
            evidence_followup_search_task_id="other",
        )
        for tasks, rows in (
            ([first], [self._observation(first, fixture_requests=1)]),
            ([first], [self._observation(first, verification_deferred=True)]),
            ([first], [replace(self._observation(first), opportunity_id="OTHER")]),
            ([first], [replace(self._observation(first), tool="read_document")]),
            ([first, other], [self._observation(first), self._observation(other)]),
            (
                [first, ambiguous],
                [self._observation(first, number=0), self._observation(ambiguous)],
            ),
            ([replace(first, status=TaskStatus.RUNNING)], [self._observation(first)]),
        ):
            with self.subTest(rows=rows):
                self.assertEqual(
                    collect_evidence_history(
                        tasks, rows, [], documents={}, config=CFG, cutoff=CUTOFF
                    ),
                    {},
                )


class EvidenceHistoryRunnerTests(AcceptanceBase):
    def test_frozen_switch_changes_selection_and_audit_at_fixed_budget(self) -> None:
        """Replay synthetic receipts through the host without calling tools or a model."""
        _, opportunity = self.add_entity()
        run_id = self.run.run_id
        oid = opportunity.opportunity_id
        text = "公开平台介绍，未定位执行方。"
        doc = self.add_document(text=text, source_id="S39")
        self.ledger.upsert_document(
            replace(doc, locator_kind="paragraph", text_chars=len(text)), text
        )
        options = []
        for name, source, ids in (("empty", "S29", ()), ("original", "S39", (doc.document_id,))):
            task = QueryTask(
                name,
                run_id,
                oid,
                "",
                "核对表征",
                "read_document",
                (source,),
                params={"evidence_followup": {"kind": "paper_methods"}},
                status=TaskStatus.DONE,
                idempotency_key=name,
                created_at=NOW,
            )
            self.ledger.add_task(task)
            self.ledger.record_observation(
                ToolObservation(
                    f"obs-{name}",
                    run_id,
                    oid,
                    name,
                    task.tool,
                    document_ids=ids,
                    request_count=1,
                    status=ObsStatus.OK if ids else ObsStatus.EMPTY,
                    created_at=NOW,
                    read_at=NOW,
                    actual_params={"verification_deferred": True},
                )
            )
            options.append(
                EvidenceOption(
                    name,
                    "Q03",
                    "paper_methods",
                    "核对表征",
                    estimated_requests=1,
                    target_dimensions=("direction",),
                    route=evidence_route(task.tool, "", (source,), "paper_methods"),
                )
            )
        gap = Gap(
            "gap", run_id, oid, "G_MISSING_DIMENSION", "核对方向", dimension=Dimension.DIRECTION
        )
        for enabled, choice in ((False, "empty"), (True, "original")):
            thresholds = self.config.thresholds
            budgets = {**thresholds.budgets, "evidence_history_ranking": enabled}
            frozen = replace(thresholds, raw={**thresholds.raw, "budgets": budgets})
            runner = ResearchRunner(
                config=replace(self.config, thresholds=frozen),
                store=self.ledger,
                registry=None,
                clock=lambda: NOW,
            )
            selected, _ = runner._select_evidence_step(
                self.run,
                opportunity,
                1,
                options,
                (),
                (gap,),
                phase="plan",
                max_choices=1,
                request_limit=1,
                allow_model=False,
                now=NOW,
            )
            self.assertEqual(selected, (choice,))
        events = self.ledger.list_events(run_id, event_type="evidence_decision")
        cold, adjusted = [event["payload"]["selected"][0] for event in events]
        self.assertEqual(cold["estimate_basis"], "target_ceiling")
        self.assertNotIn("historical_attempts", cold)
        self.assertEqual(adjusted["estimated_requests"], 1)
        self.assertEqual(adjusted["historical_readbacks"], 1)
        self.assertEqual(adjusted["historical_dimension_hits"], {"direction": 0})
        self.assertEqual(adjusted["conditional_hit_factors"], {"direction": "2/3"})


if __name__ == "__main__":
    unittest.main()
