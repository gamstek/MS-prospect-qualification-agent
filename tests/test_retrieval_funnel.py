"""Synthetic publication and negative controls for the retrieval funnel."""

from __future__ import annotations

import csv
import json
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from mca_harness import app
from mca_harness.config import default_config_dir, load_config
from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.domain import (
    RC,
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    DimensionScore,
    DocumentVersion,
    Entity,
    ObservationItem,
    ObsStatus,
    Opportunity,
    OpportunityScore,
    QueryTask,
    Run,
    Snapshot,
    Support,
    ToolObservation,
    Track,
)
from mca_harness.errors import StoreError
from mca_harness.reporting.retrieval_funnel import build_retrieval_funnel
from mca_harness.store import open_store
from tests.report_stub import offline_report_writer

CONFIG = load_config(default_config_dir())
RUN = Run("private-run", "2026-01-01")
ENTITY = Entity("private-entity", RUN.run_id, Track.ACADEMIC, "private-name")
OPP = Opportunity("private-opp", RUN.run_id, ENTITY.entity_id, ENTITY.track, "private-unit", "")
SEARCH = QueryTask(
    "private-search",
    RUN.run_id,
    OPP.opportunity_id,
    "Q01",
    "private-query",
    "search_records",
    ("S01",),
)
READ = replace(
    SEARCH,
    task_id="private-read",
    tool="read_document",
    card_id="READ",
    params={"search_task_id": SEARCH.task_id},
    sources=("S29",),
)
DOC = DocumentVersion(
    "private-doc", RUN.run_id, "S29", "https://private.invalid", access_level=AccessLevel.FULL_TEXT
)
ITEM = ObservationItem("private-item", "private-title", DOC.url, source_id="S01")
FACT = Claim(
    "private-fact",
    RUN.run_id,
    OPP.opportunity_id,
    ENTITY.entity_id,
    "DIR-IDENTITY",
    Dimension.DIRECTION,
    "private-fact",
    "private-quote",
    "private-locator",
    DOC.document_id,
    status=ClaimStatus.ACCEPTED,
    validated_anchor=1,
)


def _event(task: QueryTask, event_type: str, **payload: Any) -> dict[str, Any]:
    return dict(
        run_id=task.run_id,
        opportunity_id=task.opportunity_id,
        task_id=task.task_id,
        event_type=event_type,
        payload=payload,
    )


def _start(task: QueryTask, request: str, source: str = "", **data: Any) -> dict[str, Any]:
    return _event(
        task,
        "upstream_request_started",
        request_id=request,
        resource="external",
        source_id=source,
        **data,
    )


def _obs(task: QueryTask, **kwargs: Any) -> ToolObservation:
    return ToolObservation(
        "private-obs-" + task.task_id,
        task.run_id,
        task.opportunity_id,
        task.task_id,
        task.tool,
        **kwargs,
    )


class RetrievalFunnelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.views: dict[str, Any] = {
            "entities": [ENTITY],
            "opportunities": [OPP],
            "documents": {DOC.document_id: DOC},
            "claims": [FACT],
            "scores": {},
            "tasks": [SEARCH, READ],
            "observations": [
                _obs(SEARCH, items=(ITEM,)),
                _obs(READ, document_ids=(DOC.document_id,)),
            ],
            "events": [_start(SEARCH, "one"), _start(READ, "two")],
            "gaps": [],
            "conflicts": [],
            "receipt": {},
        }

    def build(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("traceable", {FACT.claim_id})
        kwargs.setdefault("read_text", lambda _: "private-body")
        result = build_retrieval_funnel(RUN, CONFIG, self.views, **kwargs)
        self.assertNotIn("private", json.dumps(result))
        return result

    def test_costs_are_not_card_counts_or_hits(self) -> None:
        self.views["events"] += [
            _start(SEARCH, "one"),
            _start(SEARCH, "three", reservation_id="r"),
            _event(SEARCH, "tool_request_reserved", reservation_id="r"),
            _event(READ, "tool_request_reserved", reservation_id="u"),
            _event(READ, "tool_request_released", reservation_id="u"),
            _event(READ, "tool_request_reserved", reservation_id="v"),
            _event(READ, "upstream_request_started", resource="model", request_id="model"),
            _start(replace(SEARCH, run_id="another"), "other"),
        ]
        result = self.build()
        totals = result["primary"]["totals"]
        self.assertEqual(totals["registered_cards"], 24)
        self.assertEqual(totals["attempted_cards"], 1)
        self.assertEqual(totals["search_requests"], 2)
        self.assertEqual(totals["read_requests"], 1)
        self.assertEqual(totals["reservations"], 3)
        self.assertEqual(totals["releases"], 1)
        self.assertEqual(totals["unconfirmed_reservations"], 1)
        for name in (
            "hit_items",
            "hit_cards",
            "hit_observations",
            "successful_reads",
            "body_documents",
            "model_unknown_documents",
            "traceable_facts",
        ):
            self.assertEqual(totals[name], 1, name)
        routes = result["opportunities"][0]["by_card_source"]
        self.assertEqual([r["card"] for r in routes], ["Q01", "Q01"])
        self.assertEqual(routes[1]["source"], "S29")
        self.assertNotIn("search_requests", routes[1])

    def test_partial_sources_and_explicit_empty(self) -> None:
        sources = ("S01", "S02", "S29", "S33")
        task = replace(SEARCH, sources=sources)
        self.views.update(
            tasks=[task],
            events=[_start(task, s, s) for s in sources],
            observations=[
                _obs(
                    task,
                    status=ObsStatus.PARTIAL,
                    items=(ITEM, replace(ITEM, source_id="S29"), replace(ITEM, title="", url="")),
                    per_source={
                        s: {"status": status}
                        for s, status in zip(
                            sources, ("ok", "empty", "blocked", "unknown_empty"), strict=True
                        )
                    },
                )
            ],
        )
        data = self.build()["all"]
        self.assertEqual(data["totals"]["search_observations"], 1)
        self.assertEqual(data["totals"]["hit_items"], 1)
        self.assertEqual(data["totals"]["empty_only_searches"], 0)
        self.assertEqual(data["totals"]["inconclusive_searches"], 0)
        self.assertEqual(data["by_source"]["S02"]["empty_searches"], 1)
        self.assertEqual(data["by_source"]["S29"]["failed_searches"], 1)
        self.assertEqual(data["by_source"]["S33"]["unknown_searches"], 1)
        self.assertNotIn("hit_items", data["by_source"]["S29"])

    def test_only_unanimous_empty_is_a_conclusive_miss(self) -> None:
        sources = ("S01", "S02")
        task = replace(SEARCH, sources=sources)
        self.views.update(tasks=[task], events=[_start(task, s, s) for s in sources])
        for second in ("empty", "blocked", "unknown_empty", "ok", None):
            with self.subTest(second=second):
                self.views["observations"] = [
                    _obs(
                        task,
                        status=ObsStatus.PARTIAL,
                        per_source={"S01": {"status": "empty"}, "S02": {"status": second}},
                    )
                ]
                counts = self.build()["primary"]["totals"]
                self.assertEqual(counts["empty_searches"], 1)
                self.assertEqual(counts["empty_only_searches"], int(second == "empty"))
                self.assertEqual(counts["inconclusive_searches"], int(second != "empty"))
                self.assertEqual(counts["hit_observations"], 0)

    def test_empty_after_filtering_is_distinct_from_no_record(self) -> None:
        task = replace(SEARCH, sources=("S01", "S02"))
        empty = _obs(
            task,
            status=ObsStatus.EMPTY,
            per_source={s: {"status": "empty"} for s in task.sources},
            actual_params={"relevance_filtered": 8},
        )
        self.views.update(
            tasks=[task],
            events=[_start(task, s, s) for s in task.sources],
            observations=[
                empty,
                replace(empty, observation_id="no-record", actual_params={}),
                replace(
                    empty,
                    observation_id="old",
                    actual_params={"relevance_rejected": [{"title": "private"}]},
                ),
                replace(
                    empty,
                    observation_id="uncertain",
                    per_source={"S01": {"status": "empty"}, "S02": {"status": "blocked"}},
                    actual_params={"relevance_filtered": 2},
                ),
                replace(
                    empty,
                    observation_id="mock",
                    actual_params={"fixture_requests": 1, "relevance_filtered": 5},
                ),
            ],
        )
        data = self.build()["primary"]
        counts = data["totals"]
        self.assertEqual(counts["search_observations"], 4)
        self.assertEqual(counts["empty_only_searches"], 3)
        self.assertEqual(counts["filtered_empty_searches"], 2)
        self.assertEqual(counts["empty_without_filter_record"], 1)
        self.assertEqual(counts["relevance_filtered_items"], 10)
        self.assertNotIn("relevance_filtered_items", data["by_source"]["S01"])

    def test_zero_requests_fixture_old_and_duplicate_never_prove_external_hit(self) -> None:
        self.views["events"] = [_event(SEARCH, "q_card_coverage", attempted=21)]
        self.views["observations"] = [
            _obs(SEARCH, items=(ITEM,)),
            _obs(SEARCH, actual_params={"fixture_requests": 2}, items=(ITEM,)),
            _obs(
                READ,
                actual_params={"retained_passages": ["private"]},
                request_count=0,
                document_ids=(DOC.document_id,),
            ),
            _obs(SEARCH, status=ObsStatus.EMPTY, stop_reason=RC.P_DUPLICATE_TASK, request_count=0),
        ]
        counts = self.build()["all"]["totals"]
        for name in ("attempted_cards", "hit_items", "empty_searches", "successful_reads"):
            self.assertEqual(counts[name], 0, name)
        self.assertEqual(counts["fixture_requests"], 2)
        for name in (
            "unknown_observations",
            "reused_observations",
            "duplicate_observations",
            "fixture_cards",
            "body_documents",
        ):
            self.assertEqual(counts[name], 1, name)

    def test_read_requires_real_document_and_model_requires_matching_receipts(self) -> None:
        abstract = replace(DOC, document_id="abstract", access_level=AccessLevel.ABSTRACT)
        broken = replace(DOC, document_id="broken")
        self.views["documents"].update(abstract=abstract, broken=broken)
        obs = _obs(
            READ,
            document_ids=(DOC.document_id, "abstract", "broken"),
            article_reading={"inspected_passages": ["private-doc:1-20"]},
        )
        self.views["observations"] = [obs, replace(obs, observation_id="missing", document_ids=())]
        event = _event(
            READ,
            "model_call_finished",
            observation_id=obs.observation_id,
            planner="react",
            kind="reading",
            article_passages=1,
            fallback=False,
            error="",
        )
        self.views["events"].append(event)

        def text(key: str) -> str:
            if key == "broken":
                raise StoreError("private-archive")
            return "private-body"

        counts = self.build(read_text=text)["primary"]["totals"]
        self.assertEqual(counts["successful_reads"], 1)
        self.assertEqual(counts["unknown_reads"], 1)
        self.assertEqual(counts["abstract_documents"], 1)
        self.assertEqual(counts["text_cards"], 1)
        self.assertEqual(counts["unverified_documents"], 1)
        self.assertEqual(counts["model_read_documents"], 1)
        self.assertEqual(counts["model_unknown_documents"], 1)
        for change in (
            {"fallback": True},
            {"error": "private-failed"},
            {"planner": "heuristic"},
            {"observation_id": "unrelated"},
            {"kind": "planning"},
        ):
            self.views["events"][-1] = {**event, "payload": {**event["payload"], **change}}
            self.assertEqual(self.build()["all"]["totals"]["model_read_documents"], 0)

    def test_ambiguous_shared_document_and_explicit_review(self) -> None:
        other = replace(READ, card_id="Q30", task_id="other")
        self.views["tasks"].append(other)
        self.views["observations"].append(_obs(other, document_ids=(DOC.document_id,)))
        self.views["scores"][OPP.opportunity_id] = OpportunityScore(
            "private-score",
            RUN.run_id,
            OPP.opportunity_id,
            ENTITY.track,
            {"direction": DimensionScore(Dimension.DIRECTION, 1, (FACT.claim_id,))},
        )
        self.views["claims"] += [
            replace(FACT, claim_id="rejected", status=ClaimStatus.REJECTED),
            replace(FACT, claim_id="wrong", entity_id="other"),
            replace(FACT, claim_id="background", support=Support.BACKGROUND),
            replace(FACT, claim_id="unverified"),
        ]
        traceable = {FACT.claim_id, "wrong", "rejected", "background"}
        totals = self.build(traceable=traceable)["all"]["totals"]
        self.assertEqual(totals["traceable_facts"], 1)
        self.assertEqual(totals["background_claims"], 1)
        self.assertEqual(totals["body_documents"], 1)
        self.assertEqual(totals["body_cards"], 2)
        self.assertEqual(totals["unattributed_facts"], 1)
        self.assertEqual(totals["cited_facts"], 1)
        self.assertEqual(totals["cited_cards"], 0)
        self.views["claims"][0] = replace(FACT, review_card_id="Q30")
        routes = self.build()["opportunities"][0]["by_card_source"]
        self.assertEqual([r["card"] for r in routes if r.get("cited_facts")], ["Q30"])
        self.views["claims"][0] = replace(FACT, review_card_id="Q02")
        self.assertEqual(self.build()["all"]["totals"]["fact_cards"], 0)
        self.assertEqual(self.build(traceable=None)["all"]["totals"]["cited_facts"], 0)

    def test_child_and_opaque_source_are_isolated(self) -> None:
        child = replace(
            OPP, opportunity_id="private-child", parent_opportunity_id=OPP.opportunity_id
        )
        task = replace(SEARCH, opportunity_id=child.opportunity_id)
        self.views["opportunities"].append(child)
        self.views["tasks"].append(task)
        self.views["events"].append(_start(task, "child-request", "private-source"))
        self.views["observations"].append(_obs(task, status=ObsStatus.DEGRADED))
        self.views["claims"].append(replace(FACT, opportunity_id=child.opportunity_id))
        result = self.build()
        self.assertEqual(result["all"]["totals"]["attempted_cards"], 2)
        self.assertEqual(result["primary"]["totals"]["attempted_cards"], 1)
        self.assertEqual(result["all"]["by_source"]["unknown"]["search_requests"], 1)
        self.assertEqual(result["all"]["totals"]["unattributed_facts"], 1)
        self.assertEqual(result["primary"]["totals"]["unattributed_facts"], 0)
        self.assertFalse(result["opportunities"][1]["primary"])

    def test_no_data_and_legacy_coverage(self) -> None:
        self.views = {}
        self.assertEqual(self.build()["opportunities"], [])
        self.views.update(
            entities=[ENTITY],
            opportunities=[OPP],
            events=[_event(SEARCH, "q_card_coverage", attempted=20)],
        )
        row = self.build()["opportunities"][0]
        self.assertFalse(row["auditable"])
        self.assertEqual(row["totals"]["attempted_cards"], 0)
        self.assertEqual(row["totals"]["registered_cards"], 24)

    def test_start_without_observation_is_not_an_empty_response(self) -> None:
        self.views["observations"] = []
        self.views["events"].append(_start(SEARCH, "retry"))
        result = self.build()["all"]
        self.assertEqual(result["by_source"]["S01"]["search_request_cards"], 1)
        counts = result["totals"]
        self.assertEqual(counts["search_tasks_without_observation"], 1)
        self.assertEqual(counts["read_tasks_without_observation"], 1)
        self.assertEqual(counts["search_requests"], 2)
        self.assertEqual(counts["empty_searches"], 0)
        self.assertEqual(counts["successful_reads"], 0)
        self.assertEqual(counts["unattributed_facts"], 1)

    def test_reused_document_does_not_add_request_or_another_original(self) -> None:
        task = replace(READ, task_id="local", card_id="Q02")
        self.views["tasks"].append(task)
        self.views["observations"].append(
            _obs(
                task,
                actual_params={"historical_original": "private-archive"},
                document_ids=(DOC.document_id,),
                request_count=0,
            )
        )
        result = self.build()["all"]["totals"]
        self.assertEqual(result["read_requests"], 1)
        self.assertEqual(result["reused_documents"], 1)
        self.assertEqual(result["external_documents"], 1)
        self.assertEqual(result["documents"], 1)
        self.assertEqual(result["body_cards"], 2)
        self.assertEqual(result["fact_cards"], 1)
        self.assertEqual(result["unattributed_facts"], 0)

    def test_publication_writes_metrics_from_frozen_inputs(self) -> None:
        with TemporaryDirectory() as tmp, offline_report_writer():
            info = app.create_run(
                text="企业全称\n模拟材料实验集团",
                track="industry",
                run_id=RUN.run_id,
                cutoff=RUN.cutoff_date,
                out_dir=Path(tmp),
            )
            folder = Path(info["run_dir"])
            with open_store(folder / "ledger.sqlite") as ledger:
                run = ledger.get_run(RUN.run_id)
                opp = ledger.list_opportunities(run.run_id)[0]
                task = replace(SEARCH, opportunity_id=opp.opportunity_id)
                ledger.add_task(task)
                ledger.record_observation(_obs(task, status=ObsStatus.EMPTY), [], {})
                ledger.log_event(
                    run.run_id,
                    "executing",
                    "upstream_request_started",
                    _start(task, "a")["payload"],
                    opportunity_id=opp.opportunity_id,
                    task_id=task.task_id,
                )
                score = evaluate_opportunity(
                    opp, [], {}, CONFIG, cutoff=date.fromisoformat(run.cutoff_date)
                )
                ledger.save_score(score)
                ledger.save_snapshot(
                    Snapshot(
                        "snapshot",
                        run.run_id,
                        "2026-01-01T00:00:00Z",
                        run.config_digest,
                        ledger.evidence_digest(run.run_id),
                        {"run": run.to_dict(), "scores": [score.to_dict()]},
                    )
                )
            publication = app.generate_reports(folder)
            metrics = json.loads(Path(publication["files"]["metrics"]).read_text(encoding="utf-8"))
            funnel = metrics["retrieval_funnel"]
            self.assertNotIn("private", json.dumps(funnel))
            self.assertEqual(funnel["primary"]["totals"]["registered_cards"], 25)
            self.assertEqual(funnel["primary"]["totals"]["attempted_cards"], 1)
            self.assertEqual(funnel["primary"]["by_source"]["S01"]["empty_searches"], 1)
            self.assertEqual(metrics["accepted_claims"], 0)
            row = metrics["presales_assessments"][opp.opportunity_id]
            self.assertIsNone(row["match_strength"])
            self.assertIsNone(row["verified_total"])
            self.assertEqual((row["lower"], row["upper"]), (0, 100))
            self.assertEqual(row["action"], "identify")
            self.assertNotIn("axes", row)

            def assessment_rows(path: Path) -> list[tuple[str, ...]]:
                if path.is_dir():
                    sheet = next(path.glob("*_售前初评与行动.csv"))
                    with sheet.open(encoding="utf-8-sig", newline="") as stream:
                        return [tuple(values) for values in csv.reader(stream)]
                from openpyxl import load_workbook

                book = load_workbook(path, read_only=True)
                try:
                    return list(book["售前初评与行动"].values)
                finally:
                    book.close()

            published = assessment_rows(Path(publication["files"]["workbook"]))
            separate = assessment_rows(Path(app.export_workbook(folder, Path(tmp) / "out.xlsx")))
            self.assertEqual(published, separate)
            self.assertEqual(len(published), 2)
            self.assertIn("待评估，先消歧或找原件", published[1])
