"""Derive a presales assessment and a research queue from frozen evidence."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import Any

from .. import util
from ..config import Config
from ..decision.tiers import representative_scores, tier_for
from ..decision.workflow import ORIGINAL_LEVELS, execution_units, scope_claims
from ..domain import (
    DIMENSIONS,
    PROCUREMENT_DEADLINE_WINDOWS,
    RC,
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    DimensionScore,
    DocumentVersion,
    Entity,
    Opportunity,
    OpportunityScore,
    Run,
    Support,
    Tier,
    ToolObservation,
    Track,
    WindowStatus,
)
from ..evidence.verifier import scoring_source_issue
from .estimates import estimate_leads
from .information_signals import review_guidance
from .information_types import InformationProfile, ReviewEstimate, ReviewLead
from .review_queue import ReviewSources, review_text

_ACTIVE_WINDOWS = {WindowStatus.IN_RESEARCH, WindowStatus.INTENT, WindowStatus.OPEN_SOLICITATION}
_ANCHOR_SIDES = {(Support.REBUTTAL, 0)} | {(Support.SUPPORT, a) for a in range(1, 6)}
_ACTION_LABELS = {
    "do_not_contact": "禁联",
    "qualification_failed": "资格不通过",
    "window_closed": "对应窗口关闭",
    "stopped": "停止推进",
    "priority": "优先跟进",
    "manual_check": "优先人工核实",
    "targeted_research": "定向补证",
    "identify": "待评估，先消歧或找原件",
    "verify": "核实推进条件",
    "low_fit": "已核低匹配",
}
COMPLIANCE_LABELS = {
    "unknown": "待核",
    "conflict": "证据冲突",
    "low": "已有低档依据",
    "partial": "已有部分依据",
    "verified": "已有已核依据",
    "blocked": "已证禁联",
}
_STOP_ACTIONS = {"do_not_contact", "qualification_failed", "window_closed", "stopped", "low_fit"}


@dataclass(frozen=True)
class AssessmentAxis:
    """One eligible axis and the frozen records supporting its value."""

    dimension: Dimension
    weight: int
    anchor: int
    status: str
    claim_ids: tuple[str, ...] = ()
    document_ids: tuple[str, ...] = ()
    observation_id: str = ""
    source_url: str = ""
    locator: str = ""


@dataclass(frozen=True)
class PresalesAssessment:
    """Presales strength, evidence interval and next step for a single opportunity."""

    opportunity_id: str
    track: Track
    axes: tuple[AssessmentAxis, ...]
    verified_weight: int
    available_weight: int
    information_weight: int | None
    match_strength: float | None
    lower: float
    upper: float
    verified_total: float | None
    conflicts: tuple[Dimension, ...]
    review_upgrades: tuple[Dimension, ...]
    scope_verified: bool
    compliance: str
    window: WindowStatus
    business_tier: Tier | None
    action: str
    reason: str
    next_question: str
    next_original: str
    deadline: str | None
    deadline_tz: str
    estimated_requests: int | None
    research_order: int | None = None
    representative: bool = False

    @property
    def action_label(self) -> str:
        """Return the reader-facing action name."""
        return _ACTION_LABELS[self.action]

    def to_dict(self) -> dict[str, Any]:
        """Serialize without mutating the assessment or the frozen inputs."""
        return asdict(self)


@dataclass(frozen=True)
class _NextStep:
    action: str
    reason: str
    question: str
    original: str
    dimension: Dimension | None = None


def _bound(
    claim: Claim, opportunity: Opportunity, documents: Mapping[str, DocumentVersion]
) -> bool:
    if not scope_claims(opportunity, [claim], documents):
        return False
    quotes = tuple(cite.quote for cite in claim.citations)
    return all(
        not ref or util.citations_match_project_ref(quotes, ref)
        for ref in (opportunity.project_ref, opportunity.lot_ref)
    )


def _verified_claim(
    claim: Claim, documents: Mapping[str, DocumentVersion], run: Run, traceable: Collection[str]
) -> bool:
    doc = documents.get(claim.document_id)
    published = util.parse_date(doc.publish_date) if doc else None
    cutoff = util.parse_date(run.cutoff_date)
    return bool(
        claim.status is ClaimStatus.ACCEPTED
        and claim.claim_id in traceable
        and all(cite.quote.strip() and cite.locator.strip() for cite in claim.citations)
        and doc
        and (doc.run_id, doc.document_id) == (run.run_id, claim.document_id)
        and (not claim.source_id or claim.source_id == doc.source_id)
        and not (published and cutoff and published > cutoff)
        and not scoring_source_issue(claim, doc, run.cutoff_date)
    )


def _verified_axis(
    row: DimensionScore, weight: int, claims: Mapping[str, Claim]
) -> AssessmentAxis | None:
    anchor = row.anchor
    if type(anchor) is not int or anchor not in range(6) or not row.claim_ids:
        return None
    cited = []
    for key in row.claim_ids:
        claim = claims.get(key)
        if (
            not claim
            or claim.dimension != row.dimension
            or type(claim.validated_anchor) is not int
            or (claim.support, claim.validated_anchor) not in _ANCHOR_SIDES
        ):
            return None
        cited.append(claim)
    if any(c.support is Support.REBUTTAL for c in cited) != (anchor == 0):
        return None
    if not {c.fact_class for c in cited}.issuperset(row.fact_classes):
        return None
    return AssessmentAxis(
        row.dimension,
        weight,
        anchor,
        "verified",
        tuple(row.claim_ids),
        tuple(dict.fromkeys(c.document_id for c in cited)),
    )


def _lead_bound(
    lead: ReviewLead,
    opportunity: Opportunity,
    claims: Mapping[str, Claim],
    documents: Mapping[str, DocumentVersion],
    observations: Sequence[ToolObservation],
    sources: ReviewSources,
) -> bool:
    if (
        lead.separate
        or lead.level <= 0
        or not lead.locator.strip()
        or review_text(lead.excerpt) in {"", "内容已隐藏"}
        or review_text(lead.locator) in {"", "内容已隐藏"}
        or any(
            ref and not util.citations_match_project_ref([lead.excerpt], ref)
            for ref in (opportunity.project_ref, opportunity.lot_ref)
        )
    ):
        return False
    if lead.document_id:
        doc = documents.get(lead.document_id)
        if (
            not doc
            or doc.run_id != opportunity.run_id
            or doc.document_id != lead.document_id
            or (lead.url and lead.url != doc.url)
            or (lead.date or "") != (doc.publish_date or "")
            or doc.access_level in {AccessLevel.METADATA, AccessLevel.INDEX}
            or lead.source_kind not in {doc.access_level.value_cn, "论文资助索引"}
        ):
            return False
        if lead.claim_id:
            claim = claims.get(lead.claim_id)
            return bool(
                claim
                and claim.dimension == lead.dimension
                and claim.document_id == lead.document_id
                and claim.support is Support.SUPPORT
                and claim.status not in {ClaimStatus.CONFLICT, ClaimStatus.REJECTED}
                and _bound(claim, opportunity, documents)
                and lead.excerpt == " … ".join(c.quote for c in claim.citations)
                and lead.locator == " / ".join(c.locator for c in claim.citations)
            )
        return any(lead.document_id in obs.document_ids for obs in observations)
    if (
        not lead.observation_id
        or lead.claim_id
        or not sources.target(opportunity.opportunity_id, lead)
    ):
        return False
    return any(
        item.url == lead.url
        and (item.publish_date or "") == (lead.date or "")
        and util.norm_text(lead.excerpt) in util.norm_text(item.snippet or "")
        for obs in observations
        if obs.observation_id == lead.observation_id
        for item in obs.items
    )


def _axis_estimates(
    profile: InformationProfile | None,
    eligible: Sequence[ReviewLead],
    opportunity: Opportunity,
    claims: Mapping[str, Claim],
    score: OpportunityScore | None,
    conflicts: set[Dimension],
    config: Config,
    cutoff: date | None,
) -> dict[Dimension, ReviewEstimate]:
    if not profile or not cutoff:
        return {}
    proposals = estimate_leads(config, opportunity, eligible, claims, score, conflicts, cutoff)
    return {
        dim: estimate
        for dim, estimate in proposals.items()
        if profile.estimates.get(dim) == estimate
    }


def _next_step(
    opportunity: Opportunity,
    *,
    banned: bool,
    qualification: str,
    stopped: bool,
    scope_verified: bool,
    need_verified: bool,
    active: bool,
    has_intent: bool,
    compliance: str,
    stable: Tier | None,
    conflicts: Sequence[Dimension],
    open_conflict: bool,
    axes: Mapping[Dimension, AssessmentAxis],
    entity: Entity | None,
) -> _NextStep:
    window = opportunity.window_status
    if banned:
        return _NextStep(
            "do_not_contact", "已有适用于本机会的禁联依据。", "停止联系及销售推进。", ""
        )
    if qualification == "fail":
        return _NextStep("qualification_failed", "本机会现行资格门槛未通过。", "停止推进。", "")
    if window.closed or window is WindowStatus.CLOSED_PENDING_RESULT:
        return _NextStep(
            "window_closed",
            f"本机会的窗口状态为{window.value_cn}。",
            "结束此窗口的销售推进。",
            "如出现独立新任务，另查新立项或新采购公告。",
        )
    if stopped:
        return _NextStep("stopped", "本机会已有可回查的停止依据。", "登记停止原因。", "")
    if stable is Tier.PRIORITY:
        return _NextStep(
            "priority",
            "已核区间支持优先。",
            "核对一期样品、验收基线与实施责任。",
            "查本实验单元的一批样品流程记录和现行验收规程。",
            Dimension.PAIN,
        )
    if stable is Tier.EXCLUDED:
        return _NextStep("low_fit", "已核总分落在低匹配档。", "记录依据并停止当前推进。", "")
    action = "manual_check" if has_intent else "targeted_research"
    if has_intent and not active:
        reason = (
            "有项目线索，当前窗口待核。"
            if window is WindowStatus.UNKNOWN
            else "有项目线索，须复核窗口有效期。"
        )
        return _NextStep(
            action,
            reason,
            "确认最新窗口状态、截止时间及时区。",
            "查同项目最新原公告、变更公告及结果公告。",
            Dimension.WILLINGNESS,
        )
    if conflicts or open_conflict:
        dim = conflicts[0] if conflicts else None
        return _NextStep(
            action,
            f"{dim.value_cn if dim else '本机会'}存在未决冲突。",
            "核对双方原文的执行单位、期间和适用范围。",
            "调取冲突双方的原件及更正记录。",
            dim,
        )
    if not entity or entity.identity_status == "ambiguous" or not scope_verified:
        question, original = (
            ("核对同一作者、单位和本人实验分工。", "查单位主页、论文作者贡献声明和平台实验记录。")
            if opportunity.track is Track.ACADEMIC
            else (
                "核对法人、实际基地和设备使用部门。",
                "查具名项目原件及实施基地的实验或批次记录。",
            )
        )
        if not has_intent and (
            not entity or entity.identity_status == "ambiguous" or Dimension.DIRECTION not in axes
        ):
            action = "identify"
        return _NextStep(action, "执行主体仍待核实。", question, original, Dimension.DIRECTION)
    if not need_verified:
        question, original = review_guidance(Dimension.PAIN)
        return _NextStep(
            action, "同一执行单元的实际实验需要待核。", question, original, Dimension.PAIN
        )
    if qualification != "pass":
        return _NextStep(
            action,
            "现行资格门槛待核。",
            "核对本轨资格及其依据。",
            "查法人年度财务原件或学术单位与同人证明。",
            Dimension.PURCHASING_POWER,
        )
    if compliance != "verified":
        question, original = review_guidance(Dimension.COMPLIANCE)
        return _NextStep(
            action,
            f"合规{COMPLIANCE_LABELS[compliance]}。",
            question,
            original,
            Dimension.COMPLIANCE,
        )
    if not active:
        return _NextStep(
            action,
            "窗口尚未确认有效。",
            "核实当前实施或采购期限及截止时区。",
            "查在期立项、公告及后续变更。",
            Dimension.WILLINGNESS,
        )
    if stable is Tier.VERIFY:
        action = "verify"
    missing = next(
        (dim for dim in DIMENSIONS if dim not in axes or axes[dim].status != "verified"),
        None,
    )
    if missing:
        question, original = review_guidance(missing)
        return _NextStep(action, "已核证据尚需补查。", question, original, missing)
    return _NextStep(
        action,
        "现行推进条件待复核。",
        "核对适用条件与项目责任。",
        "查项目实施范围与最新变更原件。",
        Dimension.WILLINGNESS,
    )


def build_presales_assessments(
    run: Run,
    config: Config,
    views: Mapping[str, Any],
    *,
    traceable: Collection[str],
) -> dict[str, PresalesAssessment]:
    """Build independent assessments and track-local research orders.

    Args:
        run: Frozen batch and cutoff date.
        config: The batch's frozen rubric and thresholds.
        views: Frozen business records and optional snapshot-derived information profiles.
        traceable: Accepted claim IDs verified against their archived originals.

    Returns:
        One assessment per opportunity. Values and orders are local to each opportunity
        and track. Unknown dimensions remain out of the observed-value denominator.
    """
    documents = views["documents"]
    observations = defaultdict(list)
    claims = defaultdict(dict)
    open_conflicts = defaultdict(list)
    entities = {e.entity_id: e for e in views["entities"] if e.run_id == run.run_id}
    for obs in views.get("observations", ()):
        if obs.run_id == run.run_id and obs.status.usable:
            observations[obs.opportunity_id].append(obs)
    for claim in views.get("claims", ()):
        if claim.run_id == run.run_id:
            claims[claim.opportunity_id][claim.claim_id] = claim
    for conflict in views.get("conflicts", ()):
        if conflict.run_id == run.run_id and conflict.status == "open":
            open_conflicts[conflict.opportunity_id].append(conflict)
    sources = ReviewSources(documents.values(), views.get("observations", ()))
    result = {}
    queue = defaultdict(list)
    opportunities = [opp for opp in views["opportunities"] if opp.run_id == run.run_id]
    scores = {
        opp.opportunity_id: score
        for opp in opportunities
        if (score := views["scores"].get(opp.opportunity_id))
        and (score.run_id, score.opportunity_id, score.track)
        == (run.run_id, opp.opportunity_id, opp.track)
    }
    representatives = representative_scores(scores, opportunities)
    for opp in sorted(
        opportunities, key=lambda item: (bool(item.parent_opportunity_id), item.opportunity_id)
    ):
        representatives.setdefault(opp.entity_id, opp.opportunity_id)
    cutoff = util.parse_date(run.cutoff_date)
    for opp in opportunities:
        key = opp.opportunity_id
        local = {cid: c for cid, c in claims[key].items() if c.entity_id == opp.entity_id}
        score = scores.get(key)
        profile = (views.get("information_profiles") or {}).get(key)
        if not isinstance(profile, InformationProfile) or profile.opportunity_id != key:
            profile = None
        entity = entities.get(opp.entity_id)
        conflicts = {c.dimension for c in local.values() if c.status is ClaimStatus.CONFLICT}
        for conflict in open_conflicts[key]:
            rule = config.rubric.judgment_keys.get(conflict.judgment_key)
            if rule:
                conflicts.add(Dimension(rule.dimension))
            conflicts.update(local[cid].dimension for cid in conflict.claim_ids if cid in local)
        if score:
            conflicts.update(
                dim
                for dim in DIMENSIONS
                if f"CONFLICT:{dim.value}" in score.reasons
                or f"{RC.R_CONFLICT}:{dim.value}" in score.risk
                or RC.R_CONFLICT in getattr(score.dimensions.get(dim.value), "notes", ())
            )
        flagged = {lead.claim_id for lead in profile.leads if lead.level == 0} if profile else set()
        verified = {
            cid: c for cid, c in local.items() if _verified_claim(c, documents, run, traceable)
        }
        scoped = {
            cid: c
            for cid, c in verified.items()
            if cid not in flagged and _bound(c, opp, documents)
        }
        weights = {dim: config.rubric.weight(opp.track.value, dim.value) for dim in DIMENSIONS}
        eligible = (
            [
                lead
                for lead in profile.leads
                if lead.dimension not in conflicts
                and _lead_bound(lead, opp, local, documents, observations[key], sources)
            ]
            if profile
            else []
        )
        estimates = _axis_estimates(
            profile,
            eligible,
            opp,
            local,
            score,
            conflicts,
            config,
            cutoff,
        )
        axes = {}
        upgrades = []
        for dim in DIMENSIONS:
            if dim in conflicts:
                continue
            row = score.dimensions.get(dim.value) if score else None
            checked = (
                _verified_axis(row, weights[dim], scoped) if row and row.dimension is dim else None
            )
            estimate = estimates.get(dim)
            if checked:
                axes[dim] = checked
                if estimate:
                    upgrades.append(dim)
            elif estimate and (row is None or row.anchor is None):
                lead = estimate.lead
                axes[dim] = AssessmentAxis(
                    dim,
                    weights[dim],
                    estimate.anchor,
                    "estimated",
                    (lead.claim_id,) if lead.claim_id else (),
                    (lead.document_id,) if lead.document_id else (),
                    lead.observation_id,
                    sources.target(key, lead),
                    lead.locator,
                )

        assessment, sort_key = _assess(
            run,
            config,
            opp,
            entity,
            score,
            profile,
            axes,
            tuple(upgrades),
            tuple(dim for dim in DIMENSIONS if dim in conflicts),
            bool(open_conflicts[key]),
            verified,
            scoped,
            eligible,
            documents,
        )
        result[key] = replace(assessment, representative=representatives[opp.entity_id] == key)
        if sort_key is not None:
            queue[opp.track].append((*sort_key, key))
    for entries in queue.values():
        for index, (*_, key) in enumerate(sorted(entries), 1):
            result[key] = replace(result[key], research_order=index)
    return result


def _assess(
    run: Run,
    config: Config,
    opp: Opportunity,
    entity: Entity | None,
    score: OpportunityScore | None,
    profile: InformationProfile | None,
    axes: Mapping[Dimension, AssessmentAxis],
    upgrades: tuple[Dimension, ...],
    conflicts: tuple[Dimension, ...],
    open_conflict: bool,
    verified: Mapping[str, Claim],
    scoped: Mapping[str, Claim],
    eligible: Sequence[ReviewLead],
    documents: Mapping[str, DocumentVersion],
) -> tuple[PresalesAssessment, tuple[Any, ...] | None]:
    checked = [axis for axis in axes.values() if axis.status == "verified"]
    verified_weight = sum(axis.weight for axis in checked)
    available_weight = sum(axis.weight for axis in axes.values())
    lower = sum(axis.weight * axis.anchor for axis in checked) / 5
    upper = lower + 100 - verified_weight
    strength = (
        round(20 * sum(axis.weight * axis.anchor for axis in axes.values()) / available_weight, 4)
        if Dimension.DIRECTION in axes and len(axes) >= 2 and available_weight
        else None
    )
    all_verified = len(checked) == len(DIMENSIONS)
    workflow = score.business_workflow if score else None
    association_refs = {
        cid
        for cid, claim in verified.items()
        if (cid in scoped or claim.judgment_key == "DIR-IDENTITY")
        and claim.dimension not in conflicts
        and documents[claim.document_id].access_level in ORIGINAL_LEVELS
    }
    scope = bool(
        entity
        and entity.track == opp.track
        and entity.identity_status != "ambiguous"
        and execution_units(opp)
        and workflow
        and workflow.scope_bound is not False
        and workflow.association.status == "passed"
        and workflow.association.claim_ids
        and set(workflow.association.claim_ids) <= association_refs
    )
    need = bool(
        workflow
        and workflow.need.status == "passed"
        and workflow.need.claim_ids
        and set(workflow.need.claim_ids) <= scoped.keys()
        and all(scoped[cid].dimension not in conflicts for cid in workflow.need.claim_ids)
    )
    verified_intent = bool(
        workflow
        and workflow.intent.status == "passed"
        and workflow.intent.claim_ids
        and set(workflow.intent.claim_ids) <= scoped.keys()
        and Dimension.WILLINGNESS not in conflicts
    )
    has_intent = (
        verified_intent
        or (Dimension.WILLINGNESS in axes and axes[Dimension.WILLINGNESS].anchor > 0)
        or any(lead.dimension is Dimension.WILLINGNESS for lead in eligible)
        or bool(workflow and set(workflow.intent.claim_ids) & scoped.keys())
    )
    qualification = score.qualification.get("status", "pending") if score else "pending"
    revenue = score.qualification.get("revenue", {}) if score else {}
    basis = revenue.get("basis") if isinstance(revenue, Mapping) else None
    if basis and basis not in verified and basis != "entity.attrs":
        qualification = "pending"
    stopped = bool(
        workflow
        and any(
            step.status == "stopped" and step.claim_ids and set(step.claim_ids) <= scoped.keys()
            for step in (workflow.association, workflow.intent)
        )
    )
    applicable_bans = [
        c
        for c in scoped.values()
        if c.judgment_key == "COM-BLOCKED" or c.fact_class == "compliance.rebuttal_blocked"
    ]
    compliance_axis = next(
        (axis for axis in checked if axis.dimension is Dimension.COMPLIANCE),
        None,
    )
    if applicable_bans:
        compliance = "blocked"
    elif Dimension.COMPLIANCE in conflicts:
        compliance = "conflict"
    elif compliance_axis is None:
        compliance = "unknown"
    else:
        compliance = ("low", "low", "partial", "verified", "verified", "verified")[
            compliance_axis.anchor
        ]
    deadline = util.deadline_state(opp.window_deadline, run.cutoff_date)
    active = (
        opp.window_status in _ACTIVE_WINDOWS
        and (
            opp.window_status not in PROCUREMENT_DEADLINE_WINDOWS
            or deadline not in {"expired", "due_today"}
        )
        and (opp.window_status is not WindowStatus.OPEN_SOLICITATION or deadline == "upcoming")
    )
    stable = None
    if (
        score
        and scope
        and need
        and verified_intent
        and active
        and qualification == "pass"
        and compliance == "verified"
        and not applicable_bans
        and not conflicts
        and not open_conflict
        and not stopped
    ):
        projected = replace(score, s=lower, complete=all_verified)
        floor = tier_for(projected, opp, list(scoped.values()), config, cutoff=run.cutoff_date)
        ceiling = tier_for(
            replace(projected, s=upper), opp, list(scoped.values()), config, cutoff=run.cutoff_date
        )
        if floor == ceiling:
            stable = floor
    step = _next_step(
        opp,
        banned=bool(applicable_bans),
        qualification=qualification,
        stopped=stopped,
        scope_verified=scope,
        need_verified=need,
        active=active,
        has_intent=has_intent,
        compliance=compliance,
        stable=stable,
        conflicts=conflicts,
        open_conflict=open_conflict,
        axes=axes,
        entity=entity,
    )
    cost = None
    sort_key = None
    due = util.parse_date(opp.window_deadline)
    if step.action not in _STOP_ACTIONS:
        leads = [lead for lead in eligible if lead.dimension is step.dimension]
        original = any(lead.document_id for lead in leads) or any(
            c.dimension == step.dimension for c in scoped.values()
        )
        cost = 0 if original else 1 if leads else 2
        deadline_order = (
            due.toordinal()
            if due and deadline in {"upcoming", "due_today"}
            else date.max.toordinal()
        )
        sort_key = (
            deadline_order,
            step.dimension not in {Dimension.DIRECTION, Dimension.PAIN},
            not original,
            cost,
        )
    return PresalesAssessment(
        opp.opportunity_id,
        opp.track,
        tuple(axes.values()),
        verified_weight,
        available_weight,
        profile.coverage_percent if profile else None,
        strength,
        lower,
        upper,
        lower if all_verified else None,
        conflicts,
        upgrades,
        scope,
        compliance,
        opp.window_status,
        stable,
        step.action,
        step.reason,
        step.question,
        step.original,
        opp.window_deadline,
        opp.window_tz,
        cost,
    ), sort_key
