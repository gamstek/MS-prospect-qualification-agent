"""Measure completed evidence routes from the opportunity's existing ledger."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Mapping, Sequence

from ..decision.scoring import aggregate_dimension
from ..domain import AccessLevel, Claim, ClaimStatus, DocumentVersion, QueryTask, Support, TaskStatus, ToolObservation


EvidenceRoute = tuple[str, str, tuple[str, ...], str]
_SEARCH_TOOLS = {"search_papers", "search_records"}
_ORIGINAL_LEVELS = {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}
_TEXT_LEVELS = _ORIGINAL_LEVELS | {AccessLevel.ABSTRACT}
_PARENT_TASK_FIELDS = (
    "evidence_followup_search_task_id", "article_search_task_id", "search_task_id", "project_search_task_id",
    "lot_search_task_id", "regional_search_task_id", "institution_procurement_search_task_id",
)


@dataclass(frozen=True)
class EvidenceRouteHistory:
    attempts: int
    requests: int
    readbacks: int
    dimension_hits: Mapping[str, int]


def evidence_route(tool: str, card_id: str, sources: Sequence[str], kind: str = "") -> EvidenceRoute:
    return tool, card_id, tuple(sorted(set(sources))), kind


def _same_scope(left, right) -> bool:
    return (left.run_id, left.opportunity_id) == (right.run_id, right.opportunity_id)


def _task_route(task: QueryTask, config) -> EvidenceRoute:
    followup = task.params.get("evidence_followup") or {}
    kind = str(followup.get("kind") or "")
    if kind and followup.get("stage"):
        kind += f":{followup['stage']}"
    sources = task.sources
    if not sources and task.tool in _SEARCH_TOOLS and (card := config.cards.get(task.card_id)):
        sources = (*card.source_ids, *card.source_queries)
    return evidence_route(task.tool, task.card_id, sources, kind)


def _trial_root(task: QueryTask, by_task: Mapping[str, QueryTask],
                document_tasks: Mapping[str, set[str]]) -> str | None:
    seen = set()
    while task.tool == "read_document" and task.task_id not in seen:
        seen.add(task.task_id)
        parent_id = next((task.params[field] for field in _PARENT_TASK_FIELDS if task.params.get(field)), "")
        if not parent_id and (parent_doc := task.params.get("attachment_parent_id") or task.params.get("lab_parent_id")):
            candidates = {key for key in document_tasks.get(parent_doc, ()) if key != task.task_id
                          and _same_scope(by_task[key], task)}
            if len(candidates) != 1:
                return None
            parent_id = next(iter(candidates))
        if not parent_id:
            return task.task_id
        if (parent := by_task.get(parent_id)) is None or not _same_scope(parent, task):
            return None
        task = parent
    return task.task_id if task.tool in _SEARCH_TOOLS else None


def collect_evidence_history(tasks: Sequence[QueryTask], observations: Sequence[ToolObservation],
                             claims: Sequence[Claim], *, documents: Mapping[str, DocumentVersion],
                             config, cutoff: str | date | None) -> dict[EvidenceRoute, EvidenceRouteHistory]:
    """Count paid, completed trials and their original-linked, scorable outcomes."""
    by_task = {task.task_id: task for task in tasks}
    unique = {row.observation_id: row for row in observations if row.task_id in by_task
              and _same_scope(row, by_task[row.task_id])}
    by_observation = defaultdict(list)
    document_tasks = defaultdict(set)
    for row in unique.values():
        by_observation[row.task_id].append(row)
        for document_id in row.document_ids:
            document_tasks[document_id].add(row.task_id)

    trials = defaultdict(list)
    for task in tasks:
        if root_id := _trial_root(task, by_task, document_tasks):
            trials[root_id].append(task)

    claims_by_document = defaultdict(list)
    for claim in claims:
        if (claim.status is ClaimStatus.ACCEPTED and claim.support in {Support.SUPPORT, Support.REBUTTAL}
                and claim.claim_scope != "group" and claim.validated_anchor is not None):
            claims_by_document[claim.document_id].append(claim)

    history = {}
    credited_documents = set()
    trial_order = sorted(trials, key=lambda key: min((row.created_at, row.observation_id)
                                                    for row in by_observation[key]) if by_observation[key] else ("", key))
    for root_id in trial_order:
        root = by_task[root_id]
        parent_rows = by_observation[root_id]
        if not parent_rows:
            continue
        members = trials[root_id]
        rows = [row for task in members for row in by_observation[task.task_id]]
        if any(row.actual_params.get("offline_only") or row.actual_params.get("fixture_id") for row in rows):
            continue
        if any(task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING} and not by_observation[task.task_id]
               for task in members):
            continue
        document_ids = {doc_id for row in rows for doc_id in row.document_ids
                        if doc_id in documents and documents[doc_id].run_id == root.run_id}
        text_docs = [documents[doc_id] for doc_id in document_ids
                     if documents[doc_id].text_chars > 0 and documents[doc_id].access_level in _TEXT_LEVELS]
        if (root.tool in _SEARCH_TOOLS and not text_docs and any(row.items for row in parent_rows)
                and not any(row.tool == "read_document" and row.request_count > 0 for row in rows)):
            continue
        requests = sum(row.request_count for row in rows)
        if requests <= 0:
            continue

        trial_claims = defaultdict(list)
        for document_id in document_ids:
            document_key = (root.run_id, root.opportunity_id, document_id)
            if document_key in credited_documents:
                continue
            credited_documents.add(document_key)
            for claim in claims_by_document[document_id]:
                if _same_scope(claim, root):
                    trial_claims[claim.dimension].append(claim)
        hits = Counter({dimension.value: 1 for dimension, evidence in trial_claims.items()
                        if aggregate_dimension(dimension, evidence, config, device_table=config.device_table,
                                               documents=documents, cutoff=cutoff).anchor is not None})
        readback = any(document.access_level in _ORIGINAL_LEVELS for document in text_docs)
        route = _task_route(root, config)
        previous = history.get(route, EvidenceRouteHistory(0, 0, 0, {}))
        history[route] = EvidenceRouteHistory(previous.attempts + 1, previous.requests + requests,
                                               previous.readbacks + int(readback),
                                               dict(Counter(previous.dimension_hits) + hits))
    return history
