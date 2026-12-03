"""Decision layer: deterministic anchors, scoring, confidence, tiers, device.

Public entry points (CONTRACTS §5.3/§5.4)::

    from mca_harness.decision import (
        aggregate_dimension, evaluate_opportunity, evaluate_run, qualification_gate,
        tier_for, rank_scores, ordering_keys,
        claim_confidence, dimension_confidence, opportunity_confidence,
        device_mapping, check_level, integration_level, weakest_required, gate_for_claims,
    )
"""

from .confidence import (
    cap_confidence,
    claim_confidence,
    confidence_rank,
    dimension_confidence,
    min_confidence,
    opportunity_confidence,
)
from .device import (
    DeviceMapping,
    GateResult,
    check_level,
    device_mapping,
    gate_for_claims,
    integration_level,
    mapping_from_claim,
    no_table_max_level,
    resolve_row,
    weakest_required,
)
from .scoring import (
    aggregate_dimension,
    evaluate_opportunity,
    evaluate_run,
    qualification_gate,
)
from .tiers import ordering_keys, rank_scores, tier_for

__all__ = [
    "DeviceMapping",
    "GateResult",
    "aggregate_dimension",
    "cap_confidence",
    "check_level",
    "claim_confidence",
    "confidence_rank",
    "device_mapping",
    "dimension_confidence",
    "evaluate_opportunity",
    "evaluate_run",
    "gate_for_claims",
    "integration_level",
    "mapping_from_claim",
    "min_confidence",
    "no_table_max_level",
    "opportunity_confidence",
    "ordering_keys",
    "qualification_gate",
    "rank_scores",
    "resolve_row",
    "tier_for",
    "weakest_required",
]
