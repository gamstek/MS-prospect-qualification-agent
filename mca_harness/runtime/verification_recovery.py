"""Choose a bounded next check for evidence that left an axis unresolved."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..config import Config
from ..domain import (
    RC,
    Claim,
    ClaimDecision,
    ClaimProposal,
    ClaimStatus,
    Dimension,
    Entity,
    Gap,
    Opportunity,
    OpportunityScore,
    Support,
)
from ..evidence.gap import G_MISSING_DIMENSION
from ..evidence.verifier import WORKFLOW_EQUIVALENCE_REVIEWABLE
from .semantic_claims import SemanticClaimProposal

# --------------------------------------------------------------------------- #
# rejection audit classification (merged from rejection_audit.py)
# --------------------------------------------------------------------------- #
RECHECK_KIND = "rejection_recheck"
WORDING = "wording_mismatch"
CONTEXT = "missing_context"

_HARD_REJECTIONS = {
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
_READING_REJECTIONS = {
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
    for category, hard_codes in _HARD_REJECTIONS.items():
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
    return _READING_REJECTIONS.get(code, "unclassified")


def hard_rejection(decision: ClaimDecision) -> bool:
    """Identify historical candidates that cannot be replayed as written."""
    return rejection_kind(decision) in _HARD_REJECTIONS

_INSTRUCTIONS = {
    "scope": "先查实际承担方、单位、项目及标包归属，不能沿用其他主体的证据。",
    "original": "保留原件标识，换有权限的发布入口取得可核实的正文。",
    "date": "另查同一机会在期、有日期的原件，核对最新变更。",
    "quote": "回读原件，定位含主语、动作和限定词的完整原句，无法定位则转人工。",
    "classify": "对照原句重选已授权的低档事实类别；缺少直接依据则留空。",
    "combine": "已核事实尚不能组合定档，查同一机会缺少的独立依据。",
    "manual": "留待人工核对原件与适用范围，避免重复提交同一判断。",
    "other_source": "本次复核没有可用候选，改查同机会其他原件，缺证仍待核。",
    "semantic": "独立语义复核未确认，查独立依据或交人工核对，不能据此反推零档。",
    "unavailable": "本次复核未完成，保留原件和待核状态，检查请求回执与剩余额度。",
    WORDING: "核对原句与本档定义是否语义等价，保留原句、适用范围和限定条件。",
    CONTEXT: "在同一原件补齐原句周边的主体、动作及限定条件，仍不明确则留待核对。",
}
_REASONS = {
    "scope": {RC.R_SCOPE_UNCLEAR, RC.R_UNIT_MISMATCH, RC.R_ENTITY_MISMATCH,
              RC.R_GROUP_SCOPE_NOT_ALLOWED},
    "original": {RC.R_DOC_MISSING, RC.R_DOC_TEXT_MISSING, RC.R_ACCESS_LEVEL_INSUFFICIENT},
    "date": {RC.R_DATE_MISSING, RC.R_DATE_AFTER_CUTOFF, RC.R_DATE_OUT_OF_WINDOW},
    "quote": {RC.R_QUOTE_NOT_FOUND, RC.R_LOCATOR_MISSING, RC.R_QUOTE_TOO_SHORT},
    "classify": {RC.R_FACT_CLASS_MISMATCH, RC.R_ANCHOR_UNSUPPORTED, RC.R_DIM_MISMATCH,
                 RC.R_KEY_UNKNOWN},
}


@dataclass(frozen=True)
class Recovery:
    """A suggestion for one missing axis, with no permission to create evidence."""

    action: str
    keys: tuple[str, ...] = ()
    document_id: str = ""

    @property
    def instruction(self) -> str:
        hint = f"待核类别 {'、'.join(self.keys)}。" if self.keys else ""
        return _INSTRUCTIONS[self.action] + hint


def rejection_recovery(
    decision: ClaimDecision, opportunity: Opportunity, config: Config,
) -> Recovery | None:
    """Allow one narrowly scoped reread only for explicit verifier feedback."""
    claim = decision.claim
    action = rejection_kind(decision)
    if claim is None or action not in {WORDING, CONTEXT}:
        return None
    if (claim.run_id, claim.opportunity_id, claim.entity_id) != (
        opportunity.run_id, opportunity.opportunity_id, opportunity.entity_id,
    ):
        return None
    key = config.rubric.judgment_keys.get(claim.judgment_key)
    if (key is None or key.dimension != claim.dimension.value or not 1 <= key.base_anchor <= 3
            or claim.dimension not in {Dimension.AUTOMATION, Dimension.PAIN}
            or claim.additional_citations):
        return None
    return Recovery(action, (claim.judgment_key,), claim.document_id)


def matches_recheck(
    proposal: ClaimProposal, prior: Claim, *, action: str, opportunity: Opportunity, entity: Entity,
) -> bool:
    """Bind re-read proposals to the same key, source and original sentence."""
    if (not isinstance(proposal, SemanticClaimProposal) or proposal.assessment is None
            or proposal.assessment.polarity != "affirmed" or proposal.support is not Support.SUPPORT
            or proposal.document_id != prior.document_id
            or proposal.judgment_key != prior.judgment_key
            or proposal.dimension is not prior.dimension
            or proposal.applicable_unit != prior.applicable_unit
            or proposal.additional_citations):
        return False
    if action == WORDING:
        return proposal.quote == prior.quote and proposal.claim_scope == prior.claim_scope
    subjects = {entity.canonical_name, entity.group_name, *entity.aliases}
    if opportunity.track.value == "industry":
        for unit in (opportunity.execution_unit, *opportunity.unit_aliases):
            if unit:
                subjects.update((unit, f"{unit}的实验室", f"{unit}的检测中心"))
    subject = proposal.assessment.subject
    return bool(
        action == CONTEXT and prior.quote in proposal.quote
        and len(prior.quote) < len(proposal.quote) <= len(prior.quote) + 240
        and proposal.assessment.attribution == "explicit" and subject
        and subject in subjects and proposal.quote.startswith(subject)
    )


def review_instruction(review: Mapping) -> str:
    """Project only a whitelisted action; never echo a rejected model suggestion."""
    action = review.get("recovery_action")
    if not isinstance(action, str) or action not in _INSTRUCTIONS:
        return ""
    dimension = review.get("recovery_dimension")
    label = next((dim.value_cn for dim in Dimension if dim.value == dimension), "")
    return f"{label}复核。{_INSTRUCTIONS[action]}"


def recovery_plan(
    config: Config,
    opportunity: Opportunity,
    score: OpportunityScore,
    claims: Sequence[Claim],
) -> dict[Dimension, Recovery]:
    """Use the scorer's surviving facts and the verifier's reason codes only.

    A missing constituent can steer an already permitted review. It never authorizes
    new cards, bypasses the independent verifier or infers a lower score.
    """
    identity = (opportunity.run_id, opportunity.opportunity_id)
    if (score.run_id, score.opportunity_id) != identity:
        return {}
    local = [
        claim for claim in claims
        if (claim.run_id, claim.opportunity_id) == identity
        and claim.entity_id == opportunity.entity_id
    ]
    result = {}
    for row in score.dimensions.values():
        dim = row.dimension
        group = [c for c in local if c.dimension is dim]
        if (row.anchor is not None or RC.R_CONFLICT in row.notes
                or any(c.status is ClaimStatus.CONFLICT for c in group)):
            continue
        present = set(row.fact_classes)
        for claim in reversed(group):
            if (claim.status is not ClaimStatus.ACCEPTED or claim.support is not Support.SUPPORT
                    or claim.claim_id not in row.claim_ids or claim.fact_class not in present
                    or not claim.validated_anchor):
                continue
            rule = config.rubric.anchor(dim.value, claim.validated_anchor)
            if not rule or rule.requires_rebuttal:
                continue
            missing = set(rule.fact_classes) - present
            if rule.any_of and not present.intersection(rule.any_of):
                missing.update(rule.any_of)
            keys = tuple(
                k for k, spec in config.rubric.judgment_keys.items()
                if spec.dimension == dim.value and spec.fact_class in missing
            )
            if keys:
                result[dim] = Recovery("combine", keys, claim.document_id)
                break
        if dim in result:
            continue
        for claim in reversed(group):
            if claim.status not in {ClaimStatus.REJECTED, ClaimStatus.GAP}:
                continue
            codes = {claim.reason_code, *claim.reasons}
            action = next((k for k, reasons in _REASONS.items() if codes & reasons), "manual")
            result[dim] = Recovery(action, document_id=claim.document_id)
            break
    return result


def apply_recovery(
    gaps: Sequence[Gap], plan: Mapping[Dimension, Recovery], last_review: Mapping,
) -> dict[str, str]:
    """Attach safe next steps to existing open gaps without changing their priorities."""
    decisions = {}
    for gap in gaps:
        if gap.reason_code != G_MISSING_DIMENSION or gap.dimension is None:
            continue
        recovery = plan.get(gap.dimension)
        action = last_review.get("recovery_action")
        if (not recovery and last_review.get("recovery_dimension") == gap.dimension.value
                and isinstance(action, str) and action in _INSTRUCTIONS):
            recovery = Recovery(action)
        if recovery:
            gap.description = f"{gap.description}。{recovery.instruction}"
            decisions[gap.dimension.value] = recovery.action
    return decisions
