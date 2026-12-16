"""Measure completed evidence routes from the opportunity's existing ledger."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from .. import util
from ..config import Config
from ..decision.scoring import aggregate_dimension
from ..domain import (
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    DocumentVersion,
    QueryTask,
    Support,
    TaskStatus,
    ToolObservation,
)
from ..evidence.verifier import window_months_for

EvidenceRoute = tuple[str, str, tuple[str, ...], str]
_SEARCH_TOOLS = {"search_papers", "search_records"}
_ORIGINAL_LEVELS = {
    AccessLevel.ARTICLE_TEXT,
    AccessLevel.FULL_TEXT,
    AccessLevel.MANUAL_TRANSCRIPTION,
}
_TEXT_LEVELS = _ORIGINAL_LEVELS | {AccessLevel.ABSTRACT}
_PARENT_TASK_FIELDS = (
    "evidence_followup_search_task_id",
    "article_search_task_id",
    "search_task_id",
    "project_search_task_id",
    "lot_search_task_id",
    "regional_search_task_id",
    "institution_procurement_search_task_id",
)


@dataclass(frozen=True)
class EvidenceRouteHistory:
    """Paid root trials, trials with a new original, and first verified coverage."""

    attempts: int
    requests: int
    readbacks: int
    dimension_hits: Mapping[str, int]


def evidence_route(
    tool: str, card_id: str, sources: Sequence[str], kind: str = ""
) -> EvidenceRoute:
    return tool, card_id, tuple(sorted(set(sources))), kind


def _same_scope(left: QueryTask | ToolObservation | Claim, right: QueryTask) -> bool:
    return (left.run_id, left.opportunity_id) == (right.run_id, right.opportunity_id)


def _task_route(task: QueryTask, config: Config) -> EvidenceRoute:
    followup = task.params.get("evidence_followup") or {}
    kind = str(followup.get("kind") or "")
    if kind and followup.get("stage"):
        kind += f":{followup['stage']}"
    sources = task.sources
    if not sources and task.tool in _SEARCH_TOOLS and (card := config.cards.get(task.card_id)):
        sources = (*card.source_ids, *card.source_queries)
    return evidence_route(task.tool, task.card_id, sources, kind)


def _trial_root(
    task: QueryTask, by_task: Mapping[str, QueryTask], document_tasks: Mapping[str, set[str]]
) -> str | None:
    seen = set()
    while task.tool == "read_document" and task.task_id not in seen:
        seen.add(task.task_id)
        parents = {task.params[field] for field in _PARENT_TASK_FIELDS if task.params.get(field)}
        if len(parents) > 1:
            return None
        parent_id = next(iter(parents), "")
        if not parent_id and (
            parent_doc := task.params.get("attachment_parent_id")
            or task.params.get("lab_parent_id")
        ):
            candidates = {
                key
                for key in document_tasks.get(parent_doc, ())
                if key != task.task_id and _same_scope(by_task[key], task)
            }
            if len(candidates) != 1:
                return None
            parent_id = next(iter(candidates))
        if not parent_id:
            return task.task_id
        if (parent := by_task.get(parent_id)) is None or not _same_scope(parent, task):
            return None
        task = parent
    return task.task_id if task.tool in _SEARCH_TOOLS else None


def _completed_cost(
    root: QueryTask,
    members: Sequence[QueryTask],
    rows: Sequence[ToolObservation],
    documents: Mapping[str, DocumentVersion],
) -> int | None:
    """Return actual cost including zero for local reuse, or None for ineligible chains."""
    if any(task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING} for task in members):
        return None
    if any(
        row.request_count < 0
        or row.actual_params.get("offline_only")
        or row.actual_params.get("fixture_id")
        or row.actual_params.get("fixture_requests")
        or (row.actual_params.get("verification_deferred") and not row.read_at)
        for row in rows
    ):
        return None
    awaiting_read = root.tool in _SEARCH_TOOLS and any(
        row.task_id == root.task_id and row.status.usable and row.items for row in rows
    )
    # Abstracts complete a text search but cannot supply original-linked hits.
    if awaiting_read and not any(
        (row.tool == "read_document" and row.request_count > 0)
        or (
            row.status.usable
            and any(
                (doc := documents.get(key)) is not None
                and doc.run_id == root.run_id
                and doc.document_id == key
                and doc.text_chars > 0
                and doc.access_level in _TEXT_LEVELS
                for key in row.document_ids
            )
        )
        for row in rows
    ):
        return None
    return sum(row.request_count for row in rows)


def _usable_original(doc: DocumentVersion, cutoff: date | None, config: Config) -> bool:
    if (
        doc.access_level not in _ORIGINAL_LEVELS
        or doc.text_chars <= 0
        or not doc.content_fingerprint.strip()
        or not doc.source_id.strip()
        or doc.locator_kind.strip() in {"", "none"}
        or not (doc.url.strip() or doc.snapshot_path.strip())
    ):
        return False
    published = util.parse_date(doc.publish_date)
    if doc.publish_date and not published:
        return False
    if cutoff and published:
        months = max(
            config.thresholds.default_window_months, config.thresholds.project_window_months
        )
        return util.in_window(published, cutoff, months)
    # Undated texts can guide research. The scoring gate checks admissible date
    # exceptions separately for each claim.
    return True


def _original_hits(
    doc: DocumentVersion, claims: Sequence[Claim], config: Config, cutoff: date | None
) -> set[Dimension]:
    """Count only anchors independently established on this original in one unit."""
    groups: dict[tuple[str, str, Dimension], list[Claim]] = defaultdict(list)
    published = util.parse_date(doc.publish_date)
    for claim in claims:
        if (
            claim.status is not ClaimStatus.ACCEPTED
            or claim.claim_scope != "unit"
            or not claim.claim_id
            or not claim.entity_id
            or (claim.source_id and claim.source_id != doc.source_id)
            or any(not part.quote.strip() or not part.locator.strip() for part in claim.citations)
            or not (
                (claim.support is Support.SUPPORT and claim.validated_anchor in range(1, 6))
                or (claim.support is Support.REBUTTAL and claim.validated_anchor == 0)
            )
        ):
            continue
        if (
            cutoff
            and published
            and not util.in_window(
                published,
                cutoff,
                window_months_for(claim.fact_class, config, support=claim.support),
            )
        ):
            continue
        groups[claim.entity_id, claim.applicable_unit, claim.dimension].append(claim)
    return {
        dimension
        for (_, _, dimension), evidence in groups.items()
        if aggregate_dimension(
            dimension,
            evidence,
            config,
            device_table=config.device_table,
            documents={doc.document_id: doc},
            cutoff=cutoff,
        ).anchor
        is not None
    }


def collect_evidence_history(
    tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation],
    claims: Sequence[Claim],
    *,
    documents: Mapping[str, DocumentVersion],
    config: Config,
    cutoff: str | date | None,
) -> dict[EvidenceRoute, EvidenceRouteHistory]:
    """Estimate route outcomes from completed trials of a single opportunity.

    Args:
        tasks: Host tasks for one run and opportunity, including linked reads.
        observations: Receipts with actual request counts, possibly repeated.
        claims: Verified ledger state. Open conflicts prevent coverage credit.
        documents: Run-level versions referenced by the receipts.
        config: Frozen rubric, source cards and time windows.
        cutoff: Evaluation day for the ledger.

    Returns:
        Per-route counts. Mixed scopes cannot be represented by a route key.
        Each trial pays its whole cost. First receipt of an original and first
        verified coverage of a dimension are credited at most once.
    """
    day = util.parse_date(cutoff)
    if not tasks or (cutoff and not day) or any(not _same_scope(task, tasks[0]) for task in tasks):
        return {}
    by_task = {task.task_id: task for task in tasks}
    unique = {
        row.observation_id: row
        for row in observations
        if row.observation_id
        and row.task_id in by_task
        and row.tool == by_task[row.task_id].tool
        and _same_scope(row, tasks[0])
    }
    by_observation: dict[str, list[ToolObservation]] = defaultdict(list)
    document_tasks: dict[str, set[str]] = defaultdict(set)
    for row in unique.values():
        by_observation[row.task_id].append(row)
        if row.status.usable:
            for document_id in row.document_ids:
                document_tasks[document_id].add(row.task_id)

    trials: dict[str, list[QueryTask]] = defaultdict(list)
    for task in by_task.values():
        if root_id := _trial_root(task, by_task, document_tasks):
            trials[root_id].append(task)

    claims_by_document: dict[str, list[Claim]] = defaultdict(list)
    unavailable: set[Dimension] = set()
    for claim in claims:
        if _same_scope(claim, tasks[0]):
            if claim.status is ClaimStatus.CONFLICT:
                unavailable.add(claim.dimension)
            claims_by_document[claim.document_id].append(claim)

    costs: dict[str, int] = {}
    receipts: list[tuple[ToolObservation, str]] = []
    for root_id, members in trials.items():
        if not by_observation[root_id]:
            continue
        rows = [row for task in members for row in by_observation[task.task_id]]
        cost = _completed_cost(by_task[root_id], members, rows, documents)
        if cost is None:
            continue
        if cost > 0:
            costs[root_id] = cost
        receipts.extend((row, root_id) for row in rows if row.status.usable)

    # Concurrent searches may finish in a different order than their reads.
    credited: set[str] = set()
    readbacks: set[str] = set()
    hits: dict[str, set[str]] = defaultdict(set)
    for row, root_id in sorted(
        receipts, key=lambda pair: (pair[0].created_at, pair[0].observation_id)
    ):
        for key in row.document_ids:
            doc = documents.get(key)
            if (
                not doc
                or not key
                or key != doc.document_id
                or doc.run_id != row.run_id
                or doc.content_fingerprint in credited
                or not _usable_original(doc, day, config)
            ):
                continue
            credited.add(doc.content_fingerprint)
            gained = _original_hits(doc, claims_by_document[key], config, day) - unavailable
            unavailable.update(gained)
            # Local reuse establishes what was already available, never paid yield.
            if row.request_count > 0:
                readbacks.add(root_id)
                hits[root_id].update(dim.value for dim in gained)

    history: dict[EvidenceRoute, EvidenceRouteHistory] = {}
    for root_id, requests in costs.items():
        route = _task_route(by_task[root_id], config)
        previous = history.get(route, EvidenceRouteHistory(0, 0, 0, {}))
        history[route] = EvidenceRouteHistory(
            previous.attempts + 1,
            previous.requests + requests,
            previous.readbacks + int(root_id in readbacks),
            dict(Counter(previous.dimension_hits) + Counter(hits.get(root_id, ()))),
        )
    return history
