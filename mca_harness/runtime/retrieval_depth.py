"""Route optional evidence work according to the current question and its evidence."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Literal, Sequence

from ..domain import Gap
from ..evidence.gap import G_WINDOW_UNKNOWN
from .evidence_decision import EvidenceOption, business_gaps_by_option


RetrievalMode = Literal["reuse", "lookup", "trace"]


@dataclass(frozen=True)
class RetrievalCandidate:
    """An admitted action and the retained original on which it explicitly depends."""

    option: EvidenceOption
    dependency_document_id: str = ""


@dataclass(frozen=True)
class RetrievalRoute:
    """The depth decision for one candidate, with its audit references."""

    option_id: str
    card_id: str
    gap_id: str
    mode: RetrievalMode
    evidence_ids: tuple[str, ...]
    estimated_requests: int
    gap_code: str = ""
    reason: str = ""
    dependency_document_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "option_id": self.option_id,
            "card_id": self.card_id,
            "gap_id": self.gap_id,
            "gap_code": self.gap_code,
            "mode": self.mode,
            "evidence_ids": list(self.evidence_ids),
            "estimated_requests": self.estimated_requests,
            "reason": self.reason,
            "dependency_document_id": self.dependency_document_id,
        }


@dataclass(frozen=True)
class RetrievalDepthPlan:
    """Eligible local and external actions plus the reason for each deferral."""

    routes: tuple[RetrievalRoute, ...]
    local_options: tuple[EvidenceOption, ...]
    external_options: tuple[EvidenceOption, ...]
    deferred: tuple[RetrievalRoute, ...]
    available_requests: int


def _match_gap(option: EvidenceOption, gaps: Sequence[Gap], business_code: str) -> Gap | None:
    # The procurement window is a lifecycle question even if multiple scoring
    # dimensions could benefit from the same announcement.
    if business_code == G_WINDOW_UNKNOWN:
        return next(gap for gap in gaps if gap.reason_code == G_WINDOW_UNKNOWN)
    related = [gap for gap in gaps if gap.dimension
               and gap.dimension.value in option.target_dimensions]
    if related:
        return min(related, key=lambda gap: (
            option.card_id not in gap.suggested_cards,
            gap.reason_code != business_code,
            -gap.priority,
            gap.gap_id,
        ))
    if business_gap := next((gap for gap in gaps if gap.reason_code == business_code), None):
        return business_gap
    return next((gap for gap in gaps if option.card_id in gap.suggested_cards
                 and (not option.target_dimensions or not gap.dimension)), None)


def route_retrieval_depth(
    candidates: Sequence[RetrievalCandidate],
    gaps: Sequence[Gap],
    *,
    requests_remaining: int,
    reserved_requests: int,
) -> RetrievalDepthPlan:
    """Route each question before the selector ranks the eligible actions.

    Args:
        candidates: Actions supplied by the host's source and evidence builders.
        gaps: The opportunity's current evidence gaps, including closed history.
        requests_remaining: Remaining hard request budget for the opportunity.
        reserved_requests: Part of the remaining budget protected for other work.

    Returns:
        Admitted and deferred routes. A local read defers external work for the
        same gap. The caller ranks alternatives and enforces aggregate cost.
    """
    available = max(0, requests_remaining - max(0, reserved_requests))
    opened = tuple(gap for gap in gaps if gap.status == "open")
    unique: dict[str, RetrievalCandidate] = {}
    for candidate in candidates:
        option = candidate.option
        if option.option_id and option.estimated_requests >= 0:
            unique.setdefault(option.option_id, candidate)
    business = business_gaps_by_option([candidate.option for candidate in unique.values()], opened)
    routed: list[tuple[EvidenceOption, RetrievalRoute, tuple[str, str]]] = []
    deferred: list[RetrievalRoute] = []
    for candidate in unique.values():
        option = candidate.option
        cost = option.request_cost()
        dependency = candidate.dependency_document_id
        bound = bool(dependency and dependency in option.evidence_ids)
        mode: RetrievalMode = "reuse" if cost == 0 else "trace" if bound else "lookup"
        gap = _match_gap(option, opened, business.get(option.option_id, ""))
        reason = {
            "reuse": "retained_evidence",
            "lookup": "direct_lookup",
            "trace": "original_dependency",
        }[mode]
        route = RetrievalRoute(
            option.option_id, option.card_id, gap.gap_id if gap else "", mode, option.evidence_ids,
            cost, gap.reason_code if gap else "", reason, dependency if bound else "",
        )
        if dependency and not bound:
            deferred.append(replace(route, reason="missing_dependency"))
            continue
        if mode == "reuse" and not any(option.evidence_ids):
            deferred.append(replace(route, reason="missing_local_evidence"))
            continue
        if cost > available:
            deferred.append(replace(route, reason="request_reserve"))
            continue
        group = ("gap", gap.gap_id) if gap else ("card", option.card_id or option.option_id)
        routed.append((option, route, group))

    local_groups = {group for _, route, group in routed if route.mode == "reuse"}
    routes: list[RetrievalRoute] = []
    local: list[EvidenceOption] = []
    external: list[EvidenceOption] = []
    for option, route, group in routed:
        if route.mode == "reuse":
            local.append(option)
        elif group in local_groups:
            deferred.append(replace(route, reason="local_first"))
            continue
        else:
            external.append(option)
        routes.append(route)
    return RetrievalDepthPlan(
        tuple(routes), tuple(local), tuple(external), tuple(deferred), available,
    )
