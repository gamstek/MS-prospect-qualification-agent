"""Select original-document lookups using evidence already in the opportunity ledger."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .. import util
from ..domain import (
    DocumentVersion,
    ObservationItem,
    ObsStatus,
    QueryTask,
    TaskStatus,
    ToolObservation,
)
from ..events import EventType
from ..evidence.financial_tables import _cover_year, issuer_annual_original
from ..tools.connectors.cninfo import disclosure_terms, disclosure_title
from ..tools.securities_identity import verified_securities_alias

_GRANT_ROUTE_SOURCES = {
    "grant_issuer": "S29",
    "grant_campus": "S33",
    "grant_institution": "S29",
}


@dataclass(frozen=True)
class GrantFollowupBudget:
    """Opportunity-wide admission state rebuilt from committed work and send receipts."""

    threshold: int
    empty_count: int
    fresh_document_ids: frozenset[str] = frozenset()

    @property
    def paused(self) -> bool:
        return self.threshold > 0 and self.empty_count >= self.threshold


def grant_followup_budget(
    tasks: Sequence[QueryTask], observations: Sequence[ToolObservation],
    events: Iterable[Mapping[str, Any]], *, run_id: str, opportunity_id: str, attempts: int,
) -> GrantFollowupBudget:
    """Rebuild the consecutive empty streak using one completion per project number.

    The current limit is two attempts per card times the three controlled routes.
    Event order binds each committed observation to its sends across resumes and
    distinguishes originals acquired after the pause. Ambiguous work has no effect.
    """
    threshold = attempts * len(_GRANT_ROUTE_SOURCES)
    routes = {}
    for task in tasks:
        proof = task.params.get("evidence_followup") or {}
        source = _GRANT_ROUTE_SOURCES.get(proof.get("stage") or "grant_issuer")
        identifier = util.norm_for_match(str(proof.get("identifier") or "")).casefold()
        if (source and task.run_id == run_id and task.opportunity_id == opportunity_id
                and task.card_id == "Q05" and task.tool == "search_records"
                and task.status is TaskStatus.DONE and task.sources == (source,)
                and proof.get("kind") == "project_number" and identifier):
            routes[task.task_id] = (source, identifier)
    if threshold <= 0 or not routes:
        return GrantFollowupBudget(threshold, 0)

    by_id = {obs.observation_id: obs for obs in observations
             if obs.run_id == run_id and obs.opportunity_id == opportunity_id}
    starts: dict[str, set[str]] = defaultdict(set)
    finishes: dict[str, dict[str, bool]] = defaultdict(dict)
    consumed: set[str] = set()
    seen_empty: set[str] = set()
    first_read: dict[str, int] = {}
    empty_count = 0
    paused_at = None
    for index, event in enumerate(events):
        if event.get("run_id") != run_id or event.get("opportunity_id") != opportunity_id:
            continue
        task_id, kind = event.get("task_id"), event.get("event_type")
        payload = event.get("payload") or {}
        obs_id = payload.get("observation_id")
        obs = by_id.get(obs_id)
        if (kind == EventType.OBSERVATION and obs and obs.task_id == task_id
                and obs.tool == "read_document" and obs.status.usable):
            for document_id in obs.document_ids:
                first_read.setdefault(document_id, index)
        if task_id not in routes:
            continue
        source, identifier = routes[task_id]
        if kind == EventType.TOOL_CALL_STARTED:
            starts.pop(task_id, None)
            finishes.pop(task_id, None)
        if kind in (EventType.UPSTREAM_REQUEST_STARTED, EventType.UPSTREAM_REQUEST_FINISHED):
            request_id = payload.get("request_id")
            if (request_id and payload.get("resource") == "external"
                    and payload.get("source_id") == source):
                if kind == EventType.UPSTREAM_REQUEST_STARTED:
                    starts[task_id].add(request_id)
                elif request_id in starts.get(task_id, ()):
                    status = payload.get("status")
                    finishes[task_id][request_id] = bool(
                        payload.get("sent") is True and payload.get("responded") is True
                        and type(status) is int and 200 <= status < 300
                        and not payload.get("error_type")
                    )
        if (kind not in (EventType.TOOL_RESULT_STAGED, EventType.OBSERVATION)
                or not obs or obs.task_id != task_id or obs_id in consumed):
            continue
        consumed.add(obs_id)
        sent = starts.pop(task_id, set())
        finished = finishes.pop(task_id, {})
        simulated = any(obs.actual_params.get(key) for key in (
            "offline_only", "fixture_id", "fixture_requests",
        ))
        if (not sent or len(sent) != obs.request_count or sent != finished.keys()
                or not all(finished.values()) or obs.tool != "search_records"
                or obs.stop_reason or simulated):
            continue
        result = obs.per_source.get(source, {})
        if (obs.status.usable and (obs.items or obs.document_ids)
                and result.get("status") in {ObsStatus.OK.value, ObsStatus.PARTIAL.value}
                and result.get("count", 0) > 0):
            empty_count, paused_at = 0, None
        elif identifier not in seen_empty and _is_empty_grant_result(obs, source):
            seen_empty.add(identifier)
            empty_count += 1
            if empty_count == threshold:
                paused_at = index

    fresh = frozenset(doc_id for doc_id, index in first_read.items()
                      if paused_at is not None and index > paused_at)
    return GrantFollowupBudget(threshold, empty_count, fresh)


def _is_empty_grant_result(obs: ToolObservation, source: str) -> bool:
    result = obs.per_source.get(source, {})
    diagnostic = result.get("error") or ""
    return bool(
        obs.status is ObsStatus.EMPTY and not obs.items and not obs.document_ids
        and not obs.retry_count
        and result.get("status") == ObsStatus.EMPTY.value and result.get("count") == 0
        and not result.get("limited")
        and (not diagnostic or re.fullmatch(r"relevance_filtered=\d+", diagnostic))
        and (not obs.error or obs.error == f"{source}: {diagnostic}")
        and not obs.actual_params.get("source_receipts", {}).get(source, {}).get("stop_reason")
    )


def exhausted_grant_routes(
    tasks: Sequence[QueryTask], observations: Sequence[ToolObservation], attempts: int
) -> set[tuple[str, str]]:
    """Find repeatedly empty Q05 routes without counting failures or duplicate requests.

    Args:
        tasks: Search tasks from a single opportunity.
        observations: Its observations in ledger order, including resumed work.
        attempts: Existing per-card attempt limit, applied to distinct weak leads.

    Returns:
        Stage and publisher or campus pairs with confirmed zero-hit results.
    """
    by_id = {task.task_id: task for task in tasks if task.card_id == "Q05"}
    empty: dict[tuple[str, str], set[str]] = defaultdict(set)
    for obs in observations:
        task = by_id.get(obs.task_id)
        if (
            not task
            or obs.tool != "search_records"
            or obs.request_count <= 0
            or obs.run_id != task.run_id
            or obs.opportunity_id != task.opportunity_id
            or obs.actual_params.get("fixture_requests")
        ):
            continue
        proof = task.params.get("evidence_followup") or {}
        stage = proof.get("stage")
        if not proof.get("funding_acknowledgment") or stage not in _GRANT_ROUTE_SOURCES:
            continue
        source = _GRANT_ROUTE_SOURCES[stage]
        if task.sources != (source,):
            continue
        scope = "publisher_host" if stage == "grant_issuer" else "campus_document_id"
        route = (stage, proof.get(scope, ""))
        if obs.status.usable and (obs.items or obs.document_ids):
            empty.pop(route, None)
            continue
        result = obs.per_source.get(source, {})
        # The search connector records its relevance filter count in the error field.
        diagnostic = result.get("error") or ""
        if diagnostic and not re.fullmatch(r"relevance_filtered=\d+", diagnostic):
            continue
        if obs.error and obs.error != f"{source}: {diagnostic}":
            continue
        if (
            obs.status is ObsStatus.EMPTY
            and not obs.stop_reason
            and not obs.items
            and not obs.document_ids
            and not result.get("limited")
            and result.get("status") == ObsStatus.EMPTY.value
            and not result.get("count")
            and proof.get("grant_priority") == 1
            and proof.get("identifier")
            and not proof.get("distinct_paper_count")
        ):
            empty[route].add(proof["identifier"].casefold())
    return {route for route, codes in empty.items() if len(codes) >= attempts}


def disclosure_period(document: DocumentVersion, text: str, issuer: str) -> str:
    """Use the named issuer's annual cover, never the publication year as a proxy."""
    if not issuer_annual_original(document, text, issuer):
        return ""
    year = _cover_year(text, issuer)
    if year and re.search(
        rf"{re.escape(util.norm_for_match(issuer))}{year}年(?:年度|度)?报告"
        r"[(【]?(?:摘要|英文|草案|征求意见稿|取消|更正公告)",
        util.norm_for_match(text[:1300]),
    ):
        return ""
    return year if year and year <= document.publish_date[:4] else ""


def disclosure_search(
    document: DocumentVersion,
    text: str,
    year: str,
    issuer: str,
    stock_code: str,
    observations: Sequence[ToolObservation],
) -> tuple[str, dict] | None:
    """Bind a single lookup to the issuer and its already-read annual attachment.

    The matching S11 search result can supply an exchange abbreviation that
    cannot be inferred by removing the legal suffix from the issuer's name.
    """
    code = stock_code.strip().split(".")[0]
    cover = re.search(r"(?:股票|证券|公司)代码:?(\d{6})(?!\d)", util.norm_for_match(text[:3000]))
    if cover and code and code != cover[1]:
        return None
    code = code or (cover[1] if cover else "")
    filters: dict[str, bool | str] = {"issuer_disclosure": True}
    if cover:
        filters["cover_stock_code"] = cover[1]
    alias = verified_securities_alias(
        {"canonical_name": issuer, "attrs": {"stock_code": code}},
        (obs for obs in observations if obs.run_id == document.run_id),
    )
    names = {issuer, re.sub(r"(?:股份有限公司|有限责任公司|有限公司)$", "", issuer)}
    if alias and alias.proof_url == document.url:
        filters["annual_publisher"] = alias.short_name
        names.add(alias.short_name)
    query = f"{issuer} {disclosure_terms(text, year, names)}"
    return query, {"year": year, "filters": filters}


def same_period_disclosure(item: ObservationItem, year: str, cutoff: str) -> bool:
    """Require a dated disclosure for the same fiscal year before spending a read."""
    names = {util.norm_for_match(item.publisher), *item.identifiers.get("disclosure_names", ())}
    return bool(
        item.source_id == "S11"
        and re.fullmatch(r"\d{6}", item.identifiers.get("stock_code", ""))
        and item.publisher
        and item.publish_date
        and util.iso_date(item.publish_date) == item.publish_date
        and year <= item.publish_date <= cutoff
        and disclosure_title(item.title, year, names)
    )
