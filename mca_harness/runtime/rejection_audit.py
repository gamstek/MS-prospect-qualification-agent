"""Stable, text-free receipt fields for rejected evidence and bounded rechecks."""

from __future__ import annotations

from ..domain import RC, ClaimDecision, ClaimStatus, Support
from ..evidence.verifier import WORKFLOW_EQUIVALENCE_REVIEWABLE

RECHECK_KIND = "rejection_recheck"
WORDING = "wording_mismatch"
CONTEXT = "missing_context"

_HARD = {
    "wrong_subject": {
        RC.R_UNIT_MISMATCH, RC.R_ENTITY_MISMATCH, "引文需归属此机会的执行基地",
    },
    "invalid_citation": {RC.R_QUOTE_NOT_FOUND, RC.R_LOCATOR_MISSING, RC.R_QUOTE_TOO_SHORT},
    "cross_opportunity": {
        "CANDIDATE_OPPORTUNITY_MISMATCH", "采购附件需绑定同一公告、采购人和标包编号。",
    },
    "polarity": {RC.R_REBUTTAL_NEEDED},
    "hard_permission": {RC.R_ACCESS_LEVEL_INSUFFICIENT, RC.R_GROUP_SCOPE_NOT_ALLOWED},
    "time_boundary": {RC.R_DATE_AFTER_CUTOFF, RC.R_DATE_OUT_OF_WINDOW, RC.R_DATE_MISSING},
}
_READING = {
    "semantic_quote_not_visible_or_complete": "invalid_citation",
    "semantic_unknown_document": "invalid_citation",
    "semantic_polarity_key_mismatch": "polarity",
    "semantic_polarity_or_subject_unresolved": "polarity_or_subject_unresolved",
    "semantic_strength_exceeds_conditions": "missing_context",
    "semantic_unauthorized_judgment": "hard_permission",
    "semantic_conflict": "conflict",
}


def rejection_kind(decision: ClaimDecision) -> str:
    """Trust explicit verifier markers and keep unclassified failures closed."""
    codes = {decision.reason_code, *decision.reasons}
    for category, hard_codes in _HARD.items():
        if codes & hard_codes:
            return category
    claim = decision.claim
    if (decision.status is ClaimStatus.GAP and decision.reason_code == RC.R_REVIEW_REQUIRED
            and claim is not None and claim.support is Support.SUPPORT):
        if WORKFLOW_EQUIVALENCE_REVIEWABLE in codes:
            return WORDING
        if codes == {RC.R_REVIEW_REQUIRED, RC.R_SCOPE_UNCLEAR} and claim.claim_scope == "unknown":
            return CONTEXT
    return "unclassified"


def reader_rejection_kind(code: str) -> str:
    """Map parser reasons without exposing arbitrary strings in the audit."""
    return _READING.get(code, "unclassified")


def hard_rejection(decision: ClaimDecision) -> bool:
    """Identify historical candidates that cannot be replayed as written."""
    return rejection_kind(decision) in _HARD
