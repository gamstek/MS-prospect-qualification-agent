"""Evidence layer: source independence, four-step verification, gap queue.

Public entry points (CONTRACTS §5.1/§5.2/§5.5)::

    from mca_harness.evidence import (
        independent_source_count, same_event, source_family_key,
        VerifyContext, verify_claim, verify_batch, detect_conflicts,
        claim_confidence, claim_id_for, qualification,
        build_gaps, suggested_cards, priority_for,
    )
"""

from .independence import (
    distinct_source_families,
    independent_source_count,
    manual_transcription_only,
    same_event,
    share_same_source,
    source_family_key,
)
from .verifier import (
    VerifyContext,
    claim_confidence,
    claim_id_for,
    detect_conflicts,
    qualification,
    verify_batch,
    verify_claim,
)
from .gap import build_gaps, priority_for, suggested_cards

__all__ = [
    "VerifyContext",
    "build_gaps",
    "claim_confidence",
    "claim_id_for",
    "detect_conflicts",
    "distinct_source_families",
    "independent_source_count",
    "manual_transcription_only",
    "priority_for",
    "qualification",
    "same_event",
    "share_same_source",
    "source_family_key",
    "suggested_cards",
    "verify_batch",
    "verify_claim",
]
