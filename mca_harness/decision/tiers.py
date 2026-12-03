"""Tier assignment and per-track ranking (V2 §5 / technical design §5).

Order of decisions:

1. hard exclusions first -- compliance ban / verified blocking item, closed
   purchase window (awarded/terminated/accepted/operational closes only *this*
   opportunity), qualification fail;
2. missing formal total, window not verified or unresolved major risk -> verify list;
3. ``s >= 70`` with high/medium confidence, qualification pass, a checked open
   window and no unresolved major risk -> priority;
4. ``40 <= s < 70`` -> verify;
5. ``s < 40`` with sufficient evidence -> excluded, otherwise verify.

Each track and tier is sorted by
score, confidence, evidence date, pain and compliance risk. A confirmed
upcoming deadline orders tied priority entries for display before opportunity ID;
opportunities without a formal total are placed at the end of their tier with
``rank=None``.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..domain import (
    PROCUREMENT_DEADLINE_WINDOWS,
    ClaimStatus,
    Confidence,
    Opportunity,
    OpportunityScore,
    Support,
    Tier,
    Track,
    WindowStatus,
)

_BAN_FACT_CLASS = "compliance.rebuttal_blocked"
_BAN_JUDGMENT_KEY = "COM-BLOCKED"
_CLOSED_WINDOWS = frozenset(
    {"awarded", "terminated", "accepted", "operational"}
)
_PRIORITY_WINDOWS = frozenset({"in_research", "intent", "open_solicitation"})
_TIER_ORDER = {Tier.PRIORITY: 0, Tier.VERIFY: 1, Tier.EXCLUDED: 2}
_TRACK_ORDER = {track.value: index for index, track in enumerate((Track.ACADEMIC, Track.INDUSTRY))}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _confidence(score: OpportunityScore) -> Confidence | None:
    value = _attr(score, "confidence", None)
    if value is None or isinstance(value, Confidence):
        return value
    try:
        return Confidence(str(value))
    except ValueError:
        return None


def _window(opportunity: Opportunity) -> str:
    return str(_value(_attr(opportunity, "window_status", "unknown")) or "unknown")


def _track(score: OpportunityScore, opportunity: Opportunity | None = None) -> str:
    track = str(_value(_attr(score, "track", "")) or "")
    if not track and opportunity is not None:
        track = str(_value(_attr(opportunity, "track", "")) or "")
    return track


def _qualification_status(score: OpportunityScore) -> str:
    qualification = _attr(score, "qualification", {}) or {}
    if not isinstance(qualification, Mapping):
        return "pending"
    return str(qualification.get("status") or "pending")


def _has_ban(claims: Iterable[Any]) -> bool:
    for claim in claims or ():
        status = str(_value(_attr(claim, "status", "")) or "")
        if status not in ("", "accepted"):
            continue
        fact_class = str(_attr(claim, "fact_class", "") or "")
        judgment_key = str(_attr(claim, "judgment_key", "") or "")
        if fact_class == _BAN_FACT_CLASS or judgment_key == _BAN_JUDGMENT_KEY:
            return True
    return False


def _unresolved_conflict(score: OpportunityScore) -> bool:
    reasons = _attr(score, "reasons", ()) or ()
    risks = _attr(score, "risk", ()) or ()
    return (any(str(reason).startswith("CONFLICT:") for reason in reasons)
            or any(str(risk).startswith("R_CONFLICT:") for risk in risks))


def _hard_gate_evidence(opportunity: Opportunity, claims: Sequence[Any], config: Any) -> bool:
    """Academic hard gate for the priority list (V2 §2).

    A roster row with identity + unit may be researched, but the priority list
    additionally requires a verified material-experiment/platform-task fact.
    """
    if _value(_attr(opportunity, "track")) != Track.ACADEMIC.value:
        return True
    qualifying = set((config.thresholds.get("qualification", {}) or {})
                     .get("academic_hard_gate_fact_classes", []) or [])
    if not qualifying:
        return True
    for claim in claims:
        if _value(_attr(claim, "status", "")) not in ("", ClaimStatus.ACCEPTED.value):
            continue
        if _value(_attr(claim, "support", Support.SUPPORT)) != Support.SUPPORT.value:
            continue
        if str(_attr(claim, "fact_class", "") or "") in qualifying:
            return True
    return False


def _evidence_sufficient(score: OpportunityScore) -> bool:
    if not bool(_attr(score, "complete", False)):
        return False
    if _confidence(score) not in (Confidence.HIGH, Confidence.MEDIUM):
        return False
    return _qualification_status(score) == "pass"


# --------------------------------------------------------------------------- #
# tiering
# --------------------------------------------------------------------------- #
def tier_for(
    score: OpportunityScore, opportunity: Opportunity, claims: Sequence[Any], config: Any,
    *, cutoff: str | None = None,
) -> Tier:
    """Return the sales tier of one scored opportunity."""
    opp_id = str(_attr(opportunity, "opportunity_id", "") or "")
    claims = [claim for claim in claims or ()
              if str(_attr(claim, "opportunity_id", "") or "") == opp_id]
    # 1) hard exclusions --------------------------------------------------- #
    window = _window(opportunity)
    if window in _CLOSED_WINDOWS:
        return Tier.EXCLUDED
    if _has_ban(claims):
        return Tier.EXCLUDED
    if _qualification_status(score) == "fail":
        return Tier.EXCLUDED
    workflow = getattr(score, "business_workflow", None)
    if workflow is not None and workflow.stopped:
        return Tier.EXCLUDED
    if window not in _PRIORITY_WINDOWS or (
        window in PROCUREMENT_DEADLINE_WINDOWS
        and util.deadline_state(_attr(opportunity, "window_deadline"), cutoff) in {"expired", "due_today"}
    ):
        return Tier.VERIFY

    # 2) no formal total --------------------------------------------------- #
    if _attr(score, "s", None) is None or _unresolved_conflict(score):
        return Tier.VERIFY
    if workflow is not None and workflow.need.status != "passed":
        return Tier.VERIFY

    total = float(_attr(score, "s"))
    confidence = _confidence(score)
    qualifying = _qualification_status(score) == "pass"

    # 3) priority ---------------------------------------------------------- #
    if total >= float(config.thresholds.priority_min):
        if (
            confidence in (Confidence.HIGH, Confidence.MEDIUM)
            and qualifying
            and _hard_gate_evidence(opportunity, claims, config)
        ):
            return Tier.PRIORITY
        return Tier.VERIFY

    # 4) verify band ------------------------------------------------------- #
    if total >= float(config.thresholds.verify_min):
        return Tier.VERIFY

    # 5) below the verify floor: exclude only on sufficient evidence -------- #
    if _evidence_sufficient(score):
        return Tier.EXCLUDED
    return Tier.VERIFY


# --------------------------------------------------------------------------- #
# ordering / ranking
# --------------------------------------------------------------------------- #
def _latest_ordinal(score: OpportunityScore) -> int:
    ordering = _attr(score, "ordering", {}) or {}
    raw = ordering.get("latest_evidence_date") if isinstance(ordering, Mapping) else None
    parsed = util.parse_date(raw)
    return parsed.toordinal() if parsed else 0


def _pain_anchor(score: OpportunityScore) -> int:
    ordering = _attr(score, "ordering", {}) or {}
    raw = ordering.get("pain") if isinstance(ordering, Mapping) else None
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    dimensions = _attr(score, "dimensions", {}) or {}
    pain = dimensions.get("pain") if isinstance(dimensions, Mapping) else None
    try:
        return int(_attr(pain, "anchor", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _compliance_risk(score: OpportunityScore) -> int:
    ordering = _attr(score, "ordering", {}) or {}
    raw = ordering.get("compliance_risk") if isinstance(ordering, Mapping) else None
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    risk = _attr(score, "risk", ()) or ()
    return len(list(risk))


def ordering_keys(score: OpportunityScore, config: Any, *, opportunity: Opportunity | None = None,
                  cutoff: str | None = None) -> tuple:
    """Deterministic sort key described in CONTRACTS §5.4."""
    total = _attr(score, "s", None)
    total_value = float(total) if total is not None else 0.0
    confidence = _confidence(score)
    confidence_rank = confidence.rank if confidence else 0
    opportunity_id = str(_attr(score, "opportunity_id", "") or "")
    deadline = _attr(opportunity, "window_deadline")
    upcoming_deadline = (util.parse_date(deadline)
                         if _attr(score, "tier") == Tier.PRIORITY
                         and _window(opportunity) in PROCUREMENT_DEADLINE_WINDOWS
                         and util.deadline_state(deadline, cutoff) == "upcoming" else None)
    return (
        -total_value,
        -confidence_rank,
        -_latest_ordinal(score),
        -_pain_anchor(score),
        _compliance_risk(score),
        upcoming_deadline.toordinal() if upcoming_deadline else float("inf"),
        opportunity_id,
    )


def _as_score_list(scores: Any) -> list[OpportunityScore]:
    if scores is None:
        return []
    if isinstance(scores, Mapping):
        return list(scores.values())
    return list(scores)


def _as_opportunity_map(opportunities: Any) -> dict[str, Opportunity]:
    if opportunities is None:
        return {}
    if isinstance(opportunities, Mapping):
        return {str(key): value for key, value in opportunities.items()}
    return {str(_attr(opp, "opportunity_id", "") or ""): opp for opp in opportunities}


def rank_scores(scores: Any, opportunities: Any, config: Any, *,
                cutoff: str | None = None) -> list[OpportunityScore]:
    """Assign tier/rank per (track, tier) and return the canonical ordered list."""
    score_list = _as_score_list(scores)
    opp_map = _as_opportunity_map(opportunities)

    for score in score_list:
        opportunity = opp_map.get(str(_attr(score, "opportunity_id", "") or ""))
        if _attr(score, "tier", None) is None:
            tier = (tier_for(score, opportunity, (), config, cutoff=cutoff)
                    if opportunity is not None else Tier.VERIFY)
            score.tier = Tier(tier)
        else:
            score.tier = Tier(_value(_attr(score, "tier")))
        score.rank = None

    grouped: dict[tuple[str, Tier], list[OpportunityScore]] = {}
    for score in score_list:
        opportunity = opp_map.get(str(_attr(score, "opportunity_id", "") or ""))
        key = (_track(score, opportunity), score.tier)
        grouped.setdefault(key, []).append(score)

    ordered: list[OpportunityScore] = []
    for key in sorted(grouped, key=lambda k: (_TRACK_ORDER.get(k[0], 9), _TIER_ORDER.get(k[1], 9))):
        group = grouped[key]
        formal = [s for s in group if _attr(s, "s", None) is not None]
        informal = [s for s in group if _attr(s, "s", None) is None]
        formal.sort(key=lambda s: ordering_keys(
            s, config, opportunity=opp_map.get(s.opportunity_id), cutoff=cutoff))
        informal.sort(key=lambda s: ordering_keys(s, config))
        previous_key = None
        rank = None
        for index, score in enumerate(formal, start=1):
            rank_key = ordering_keys(score, config)[:5]
            if previous_key != rank_key:
                rank = index
                previous_key = rank_key
            score.rank = rank
            ordered.append(score)
        for score in informal:
            score.rank = None
            ordered.append(score)
    return ordered


def representative_scores(scores: Any, opportunities: Any) -> dict[str, str]:
    """One representative opportunity per entity (V2 §4: 代表单元).

    Prefer a formal (complete) score, then total, confidence, latest evidence,
    pain and finally the smaller opportunity id for determinism.
    """
    score_list = _as_score_list(scores)
    opp_map = _as_opportunity_map(opportunities)
    grouped: dict[str, list[Any]] = {}
    for score in score_list:
        opportunity = opp_map.get(str(_attr(score, "opportunity_id", "") or ""))
        entity_id = str(_attr(opportunity, "entity_id", "") or "")
        if entity_id:
            grouped.setdefault(entity_id, []).append(score)
    chosen: dict[str, str] = {}
    for entity_id, candidates in grouped.items():
        def _key(score: Any) -> tuple:
            formal = 1 if _attr(score, "s", None) is not None else 0
            confidence = _confidence(score)
            return (
                -formal,
                -float(_attr(score, "s", 0) or 0),
                -(confidence.rank if confidence else 0),
                -_latest_ordinal(score),
                -_pain_anchor(score),
                str(_attr(score, "opportunity_id", "") or ""),
            )
        chosen[entity_id] = str(_attr(sorted(candidates, key=_key)[0], "opportunity_id", "") or "")
    return chosen


__all__ = ["ordering_keys", "rank_scores", "representative_scores", "tier_for"]
