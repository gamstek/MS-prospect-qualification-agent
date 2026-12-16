"""Select original-document lookups using evidence already in the opportunity ledger."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence

from .. import util
from ..domain import (
    DocumentVersion,
    ObservationItem,
    ObsStatus,
    QueryTask,
    ToolObservation,
)
from ..evidence.financial_tables import _cover_year, issuer_annual_original
from ..tools.connectors.cninfo import disclosure_terms, disclosure_title
from ..tools.securities_identity import verified_securities_alias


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
        if not proof.get("funding_acknowledgment") or stage not in {
            "grant_issuer",
            "grant_campus",
            "grant_institution",
        }:
            continue
        source = "S33" if stage == "grant_campus" else "S29"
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
