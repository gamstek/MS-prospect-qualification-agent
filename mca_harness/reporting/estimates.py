"""Propose review-only business anchors from scoped, locatable passages."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date

from .. import util
from ..config import Config
from ..domain import (
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    Opportunity,
    OpportunityScore,
    Support,
    WindowStatus,
)
from ..evidence.verifier import window_months_for
from .information_signals import review_keys
from .information_types import ReviewEstimate, ReviewLead

_CLOSED = {w.value for w in WindowStatus if w.closed} | {WindowStatus.CLOSED_PENDING_RESULT.value}


def _match(
    config: Config, lead: ReviewLead, keys: tuple[str, ...], cutoff: date
) -> ReviewEstimate | None:
    """Require all rubric conditions in this excerpt, without creating claims."""
    published = util.parse_date(lead.date)
    ceiling = 5
    if not lead.document_id or not published:
        ceiling = 1
    elif lead.source_kind == AccessLevel.ABSTRACT.value_cn:
        ceiling = 2
    classes = set()
    for name in keys:
        rule = config.rubric.judgment_keys.get(name)
        if not rule or rule.dimension != lead.dimension.value or rule.scope != "unit":
            continue
        if published and not util.in_window(
            published, cutoff, window_months_for(rule.fact_class, config)
        ):
            continue
        if 1 <= rule.base_anchor <= ceiling:
            classes.add(rule.fact_class)
    for value in range(ceiling, 0, -1):
        spec = config.rubric.anchor(lead.dimension.value, value)
        if (
            not spec
            or spec.requires_rebuttal
            or spec.device_table_level >= 4
            or spec.min_claims > 1
            or not (spec.fact_classes or spec.any_of)
            or not classes.issuperset(spec.fact_classes)
            or (spec.any_of and classes.isdisjoint(spec.any_of))
        ):
            continue
        basis = spec.notes
        if lead.source_kind == "论文资助索引":
            basis = "论文列有资助编号，仅作弱资金线索，未确认本人经费"
        return ReviewEstimate(value, basis, lead)
    return None


def estimate_leads(
    config: Config,
    opportunity: Opportunity,
    leads: Sequence[ReviewLead],
    claims: Mapping[str, Claim],
    score: OpportunityScore | None,
    conflicts: set[Dimension],
    cutoff: date,
) -> dict[Dimension, ReviewEstimate]:
    """Select one auditable estimate per axis only when it adds to a verified anchor.

    Args:
        config: Frozen rubric with business conditions for each score.
        opportunity: Scope already used to collect the review queue.
        leads: Deduplicated passages, including items for other scopes.
        claims: Claim lineage for this opportunity. Proposed scores are never read.
        score: Frozen score used only for exclusions and comparison.
        conflicts: Unresolved axes for which a point estimate would be misleading.
        cutoff: Batch cutoff for checking the original source date.

    Returns:
        The strongest single-passage estimate for each eligible dimension. A tie
        prefers the first lead in the existing evidence ordering. Absent entries
        retain the separately validated score or stay unestimated.
    """
    result: dict[Dimension, ReviewEstimate] = {}
    window = score.window_status if score else opportunity.window_status
    for lead in leads:
        dim = lead.dimension
        row = score.dimensions.get(dim.value) if score else None
        if (
            lead.separate
            or lead.level <= 0
            or dim in conflicts
            or not lead.locator
            or not (lead.document_id or lead.observation_id)
            or lead.source_kind == AccessLevel.METADATA.value_cn
            or (row and (row.anchor == 0 or row.required_module_levels))
            or (dim is Dimension.INTEGRATION and opportunity.required_modules)
            or (dim is Dimension.WILLINGNESS and window in _CLOSED)
        ):
            continue
        if lead.claim_id:
            claim = claims.get(lead.claim_id)
            if (
                not claim
                or claim.dimension != dim
                or claim.opportunity_id != opportunity.opportunity_id
                or claim.entity_id != opportunity.entity_id
                or claim.document_id != lead.document_id
                or claim.support is not Support.SUPPORT
                or claim.status in {ClaimStatus.CONFLICT, ClaimStatus.REJECTED}
                or (row and lead.claim_id in row.claim_ids)
            ):
                continue
        floor = row.anchor if row and row.anchor is not None else 0
        if dim in result:
            floor = max(floor, result[dim].anchor)
        # Preserve PDF soft wraps. Never pool different citations or snippet titles.
        if dim is Dimension.INTEGRATION and re.search(r"标准|行业指南|技术要求", lead.excerpt):
            continue
        text = re.sub(r"(?<=\d)[ \t]*\r?\n[ \t]*(?=[年月日万亿千元份批天时])", "", lead.excerpt)
        for passage in re.split(r"\s+…\s+|[。；;\r\n]+|(?<!\d)\.\s+", text):
            if not passage.strip():
                continue
            if lead.source_kind == "论文资助索引" and dim is Dimension.PURCHASING_POWER:
                keys = ("PUR-WEAK",)
            else:
                keys = review_keys(dim, passage)
            estimate = _match(config, lead, keys, cutoff) if keys else None
            if estimate and estimate.anchor > floor:
                result[dim] = estimate
                floor = estimate.anchor
    return result
