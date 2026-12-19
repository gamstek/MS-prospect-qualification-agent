"""Project frozen originals into a human queue without changing the evidence ledger.

A traceable passage can be useful before it is a scoring fact. Information levels
express what has been checked, not how attractive an opportunity is. No output
from this module is supplied to the research planner, verifier or scoring engine.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import replace
from datetime import date
from typing import Any

from .. import util
from ..academic_papers import (
    indexed_author_affiliation_matches,
    is_indexed_paper,
    topic_only_abstract,
)
from ..config import Config
from ..domain import (
    DIMENSIONS,
    RC,
    REASON_LABELS,
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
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
from ..errors import StoreError
from ..evidence.automation_scope import (
    AUTOMATION_CONTEXT_REASON,
    PUBLIC_TRAINING_NEXT_STEP,
    PUBLIC_TRAINING_REASON,
    public_instrument_training,
)
from ..evidence.independence import distinct_source_families, independent_source_count
from ..evidence.automation_scope import PAIN_PRODUCTION_CAPACITY
from ..evidence.verifier import citation_issue, scoring_source_issue, window_months_for
from ..runtime.academic_seeds import paper_funding_seeds
from .estimates import estimate_leads
from .information_signals import document_scope, extract_signals, review_guidance
from .information_types import InformationProfile, ReviewLead
from .review_queue import ReviewSources, review_text

_SEPARATE = {RC.R_GROUP_SCOPE_NOT_ALLOWED, RC.R_UNIT_MISMATCH, RC.R_SCOPE_UNCLEAR}
_RECOVERABLE = _SEPARATE | {
    RC.R_DATE_MISSING,
    RC.R_DATE_OUT_OF_WINDOW,
    RC.R_REVIEW_REQUIRED,
    RC.R_CONFLICT,
    RC.R_SOURCE_NOT_INDEPENDENT,
    RC.R_ACCESS_LEVEL_INSUFFICIENT,
    RC.R_DEVICE_TABLE_REQUIRED,
    RC.R_DEVICE_ROW_MISSING,
    RC.R_JOINT_VALIDATION_REQUIRED,
    RC.R_ANCHOR_UNSUPPORTED,
}
_ORIGINAL = {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
_CAPACITY = re.compile(r"设计产能|产能利用率|在建产能|吨\s*/\s*年")


def _maturity(score: OpportunityScore | None) -> str:
    """Describe existing decisions. A lead is never a reason to open a window."""
    if score is None:
        return "未评估"
    flow = score.business_workflow
    if score.tier is Tier.EXCLUDED or (flow and flow.stopped):
        return "已排除或停止推进"
    try:
        window = WindowStatus(score.window_status)
    except ValueError:
        window = WindowStatus.UNKNOWN
    if window.closed:
        return f"原窗口已结束（{window.value_cn}）"
    if score.tier is Tier.PRIORITY:
        return f"已入优先名单，窗口{window.value_cn}"
    steps = []
    if flow:
        for label, step in zip(
            ("执行方", "意愿", "需求"), (flow.association, flow.intent, flow.need), strict=True
        ):
            if step.status != "passed":
                steps.append(f"{label}待核")
                break
    if not steps:
        steps.append("待验证" if score.s is not None else "待补证")
    return "，".join([*steps, f"窗口{window.value_cn}"])


def _different_scope(opp: Opportunity, quote: str) -> bool:
    """Keep other lots and projects on their own review list, even on the same page."""
    return any(
        ref and not util.citations_match_project_ref([quote], ref)
        for ref in (opp.project_ref, opp.lot_ref)
    )


def _time_note(published: date | None, cutoff: date, months: int) -> str:
    if not published:
        return "公开日期待核。"
    if not util.in_window(published, cutoff, months):
        return "历史资料，不能证明当前状态。"
    return ""


def _claim_lead(
    claim: Claim,
    doc: DocumentVersion,
    opp: Opportunity,
    text: str,
    config: Config,
    cutoff: date,
    traceable: AbstractSet[str],
    conflict: bool,
    document_bound: bool,
) -> ReviewLead | None:
    """Retain only locatable passages, never rejected model prose or invented facts."""
    accepted = claim.status is ClaimStatus.ACCEPTED and claim.claim_id in traceable
    if not accepted:
        if claim.status is not ClaimStatus.CONFLICT and claim.reason_code not in _RECOVERABLE:
            return None
        minimum = int(config.thresholds.get("report.min_quote_chars", 8))
        if citation_issue(doc, text, claim.citations, minimum)[0]:
            return None
    rule = config.rubric.judgment_keys.get(claim.judgment_key)
    if (
        not rule
        or rule.dimension != claim.dimension.value
        or (claim.source_id and claim.source_id != doc.source_id)
        or claim.judgment_key in {"DIR-IDENTITY", "PUR-GROUP-REVENUE"}
    ):
        return None
    separate = (
        claim.reason_code in _SEPARATE
        or (not document_bound and not (accepted and claim.validated_anchor is not None))
        or claim.claim_scope in {"group", "institution", "unknown"}
        or (
            bool(claim.applicable_unit)
            and claim.applicable_unit not in {opp.execution_unit, *opp.unit_aliases}
        )
        or (not accepted and _different_scope(opp, claim.quote))
        or topic_only_abstract(doc)
    )
    dubious = claim.dimension is Dimension.PAIN and (
        PAIN_PRODUCTION_CAPACITY in claim.reasons or bool(_CAPACITY.search(claim.quote))
    )
    next_step = review_guidance(claim.dimension)[1]
    automation_context = ""
    if claim.dimension is Dimension.AUTOMATION and not accepted:
        if opp.track is Track.ACADEMIC and public_instrument_training(
            f"{doc.title}\n{claim.quote}"
        ):
            automation_context = PUBLIC_TRAINING_REASON
            next_step = PUBLIC_TRAINING_NEXT_STEP
            separate = True
        elif AUTOMATION_CONTEXT_REASON in claim.reasons:
            index = claim.reasons.index(AUTOMATION_CONTEXT_REASON)
            automation_context = next(iter(claim.reasons[index + 1 :]), "")
    age = _time_note(
        util.parse_date(doc.publish_date),
        cutoff,
        window_months_for(claim.fact_class, config, support=claim.support),
    )
    level = 1
    if dubious:
        level = 0
        why = "产能表不能证明实验负担，本条只供复查，不计信息覆盖。"
    elif conflict:
        why = "证据存在冲突，需核对双方原文。"
    elif automation_context:
        why = automation_context
    elif separate:
        why = "主体、项目或范围不同，须另行核对。"
    elif not accepted:
        why = REASON_LABELS.get(claim.reason_code, "尚须核查") + "。仅供查证。"
    elif claim.support is Support.BACKGROUND or claim.validated_anchor is None:
        why = "已定位的背景资料，尚不能独立证明该维度。"
        if not age and doc.access_level in _ORIGINAL:
            level = 2
    else:
        why = (
            "已核反证，不能解释为正向支持。"
            if claim.support is Support.REBUTTAL
            else ("已有相关依据，仍须核对实际应用范围。")
        )
        if not age and not scoring_source_issue(claim, doc, cutoff):
            level = 2
            if doc.access_level in _ORIGINAL and claim.validated_anchor != 1:
                level = 3
    return ReviewLead(
        dimension=claim.dimension,
        level=level,
        excerpt=" … ".join(citation.quote for citation in claim.citations),
        locator=" / ".join(c.locator for c in claim.citations),
        reason=age + why,
        next_step=next_step,
        source_kind=doc.access_level.value_cn,
        title=doc.title,
        url=doc.url,
        document_id=doc.document_id,
        claim_id=claim.claim_id,
        date=doc.publish_date or "",
        separate=separate,
    )


def _strengthen(
    leads: list[ReviewLead],
    claims: Mapping[str, Claim],
    documents: Mapping[str, DocumentVersion],
    score: OpportunityScore | None,
) -> list[ReviewLead]:
    """Require independent originals for the same fact before using L4 or L5."""
    groups = defaultdict(list)
    for item in leads:
        if item.level == 3 and item.claim_id:
            c = claims[item.claim_id]
            groups[c.judgment_key, c.support, util.norm_for_match(c.fact)].append(c)
    promoted = {}
    for (_, side, fact), group in groups.items():
        if not fact or len(group) < 2 or distinct_source_families(group, documents) < 2:
            continue
        if independent_source_count(group, documents) < 2:
            continue
        for c in group:
            level = 4
            if score and score.tier is Tier.PRIORITY and side is Support.SUPPORT:
                flow = score.business_workflow
                row = score.dimensions.get(c.dimension.value)
                if (
                    score.complete
                    and score.s is not None
                    and score.window_status in {"in_research", "intent", "open_solicitation"}
                    and flow
                    and all(
                        s.status == "passed" for s in (flow.association, flow.intent, flow.need)
                    )
                    and row
                    and c.claim_id in row.claim_ids
                ):
                    level = 5
            promoted[c.claim_id] = level
    return [
        replace(item, level=promoted[item.claim_id]) if item.claim_id in promoted else item
        for item in leads
    ]


def _passages(
    text: str,
    entity: Entity,
    opp: Opportunity,
    config: Config,
    cutoff: date,
    *,
    doc: DocumentVersion | None = None,
    observation_id: str = "",
    url: str = "",
    title: str = "",
    published: str = "",
) -> Iterable[ReviewLead]:
    """Search results are leads only. A title by itself is not evidence."""
    published = doc.publish_date if doc else published
    day = util.parse_date(published)
    if day and day > cutoff:
        return
    age = _time_note(day, cutoff, int(config.thresholds.default_window_months))
    for part in extract_signals(
        text, entity=entity, opportunity=opp, document=doc, snippet=doc is None
    ):
        if not part.excerpt or part.excerpt not in text:
            continue
        separate = (
            part.separate
            or _different_scope(opp, part.excerpt)
            or bool(doc and topic_only_abstract(doc))
        )
        scope = "先确认所属项目和执行单位。" if separate else ""
        source = "仅有检索摘要，需查原件。" if not doc else "原文线索，尚未核定。"
        yield ReviewLead(
            dimension=part.dimension,
            level=1,
            excerpt=part.excerpt,
            locator=part.locator,
            reason=age + scope + source + part.reason,
            next_step=part.next_step,
            source_kind=doc.access_level.value_cn if doc else "检索摘要",
            title=doc.title if doc else title,
            url=doc.url if doc else url,
            document_id=doc.document_id if doc else "",
            date=published or "",
            separate=separate,
            observation_id=observation_id,
        )


def _distinct(leads: Iterable[ReviewLead], sources: ReviewSources, key: str) -> list[ReviewLead]:
    """Prefer verified passages over a duplicate extraction or search hit."""
    result = {}
    for item in leads:
        if not item.document_id and not sources.target(key, item):
            continue
        if review_text(item.excerpt) in {"", "内容已隐藏"}:
            continue
        source = util.url_key(item.url) if item.url else item.document_id
        identity = (item.dimension, source, util.norm_for_match(item.excerpt))
        current = result.get(identity)
        if current is None or (item.level, bool(item.claim_id), bool(item.document_id)) > (
            current.level,
            bool(current.claim_id),
            bool(current.document_id),
        ):
            result[identity] = item
    return sorted(
        result.values(),
        key=lambda r: (
            r.separate,
            -r.level,
            not r.document_id,
            r.dimension.value,
            r.document_id,
            r.locator,
            r.observation_id,
        ),
    )


def _funding_lines(
    doc: DocumentVersion,
    text: str,
    opp: Opportunity,
    cutoff: date,
    config: Config,
) -> Iterable[ReviewLead]:
    """Expose a cited paper's exact registry numbers, not an inferred budget."""
    age = _time_note(
        util.parse_date(doc.publish_date), cutoff, int(config.thresholds.project_window_months)
    )
    for seed in paper_funding_seeds(doc, text):
        if seed.quote not in text:
            continue
        yield ReviewLead(
            dimension=Dimension.PURCHASING_POWER,
            level=1,
            excerpt=seed.quote,
            locator=seed.locator,
            source_kind="论文资助索引",
            title=doc.title,
            document_id=doc.document_id,
            url=doc.url,
            date=doc.publish_date or "",
            separate=_different_scope(opp, seed.quote),
            reason=age + "署名及单位已核，资助编号不能证明本人获款或当前余额。",
            next_step="用该编号查立项表，核对负责人、经费归属、执行期限和设备用途。",
        )


def _collect(
    run: Run,
    config: Config,
    entity: Entity,
    opp: Opportunity,
    cutoff: date,
    documents: Mapping[str, DocumentVersion],
    claims: list[Claim],
    observations: list[ToolObservation],
    traceable: AbstractSet[str],
    read_text: Callable[[str], str],
    conflicts: set[Dimension],
) -> Iterable[ReviewLead]:
    by_doc = defaultdict(list)
    for c in claims:
        if c.entity_id == entity.entity_id:
            by_doc[c.document_id].append(c)
    seen = {key for obs in observations for key in obs.document_ids}
    # Derived opportunities can have a frozen claim on the parent's original.
    # Only the scoped passage is inherited, never the entire parent document.
    for doc_id in sorted(seen | set(by_doc)):
        doc = documents.get(doc_id)
        if not doc or doc.run_id != run.run_id or doc.document_id != doc_id:
            continue
        day = util.parse_date(doc.publish_date)
        if day and day > cutoff:
            continue
        try:
            text = read_text(doc_id)
        except StoreError:
            # Optional, unscored originals may be unavailable after retention.
            # Accepted evidence has its own mandatory publication check.
            continue
        local = by_doc[doc_id]
        if any(c.reason_code == RC.R_ENTITY_MISMATCH for c in local):
            continue
        bound = (
            bool(local)
            and document_scope(text, entity=entity, opportunity=opp, document=doc) == "main"
        )
        for c in local:
            lead = _claim_lead(
                c, doc, opp, text, config, cutoff, traceable, c.dimension in conflicts, bound
            )
            if lead:
                yield lead
        if doc_id not in seen:
            continue
        other_unit = any(c.reason_code == RC.R_UNIT_MISMATCH for c in local)
        if (
            entity.track is Track.ACADEMIC
            and is_indexed_paper(doc)
            and not (other_unit or topic_only_abstract(doc))
            and any(
                c.judgment_key == "DIR-IDENTITY"
                and c.claim_id in traceable
                and c.status is ClaimStatus.ACCEPTED
                and indexed_author_affiliation_matches(
                    doc, c.citations, entity, opp, observations, config
                )
                for c in local
            )
        ):
            yield from _funding_lines(doc, text, opp, cutoff, config)
        for lead in _passages(text, entity, opp, config, cutoff, doc=doc):
            if other_unit:
                lead = replace(lead, separate=True, reason="原件有单位归属疑点。" + lead.reason)
            yield lead
    for obs in observations:
        for item in obs.items:
            if not item.url or not (item.snippet or "").strip():
                continue
            yield from _passages(
                item.title + "\n" + item.snippet,
                entity,
                opp,
                config,
                cutoff,
                observation_id=obs.observation_id,
                url=item.url,
                title=item.title,
                published=item.publish_date or "",
            )


def build_information_profiles(
    run: Run,
    config: Config,
    views: Mapping[str, Any],
    *,
    traceable: AbstractSet[str],
    read_text: Callable[[str], str],
) -> dict[str, InformationProfile]:
    """Build independent review queues for the frozen opportunities.

    Args:
        run: Frozen batch defining the observation boundary.
        config: Same scoring weights and windows as in the frozen publication.
        views: Snapshot-checked entities, opportunities, observations and claims.
        traceable: Identifiers of accepted claims rechecked by the publication gate.
        read_text: Batch-local reader which verifies the original fingerprint.

    Returns:
        Profiles keyed by opportunity. A separate project, an empty tool response
        or an unavailable original cannot add a dimension to this opportunity.
    """
    cutoff = util.parse_date(run.cutoff_date)
    if not cutoff:
        return {}
    documents = views["documents"]
    entities = {e.entity_id: e for e in views["entities"] if e.run_id == run.run_id}
    obs = defaultdict(list)
    claims = defaultdict(list)
    conflicts = defaultdict(set)
    for item in views["observations"]:
        if item.run_id == run.run_id and item.status.usable:
            obs[item.opportunity_id].append(item)
    for claim in views["claims"]:
        if claim.run_id == run.run_id:
            claims[claim.opportunity_id].append(claim)
            if claim.status is ClaimStatus.CONFLICT:
                conflicts[claim.opportunity_id].add(claim.dimension)
    for conflict in views.get("conflicts", ()):
        if conflict.status == "open" and conflict.run_id == run.run_id:
            rule = config.rubric.judgment_keys.get(conflict.judgment_key)
            if rule:
                conflicts[conflict.opportunity_id].add(Dimension(rule.dimension))
    sources = ReviewSources(documents.values(), views["observations"])
    profiles = {}
    for opp in views["opportunities"]:
        key = opp.opportunity_id
        entity = entities.get(opp.entity_id)
        if not entity or opp.run_id != run.run_id or opp.track != entity.track:
            continue
        score = views["scores"].get(key)
        if score and (score.run_id, score.opportunity_id, score.track) != (
            run.run_id,
            key,
            opp.track,
        ):
            score = None
        if score:
            for dim, row in score.dimensions.items():
                if RC.R_CONFLICT in row.notes or f"{RC.R_CONFLICT}:{dim}" in score.risk:
                    conflicts[key].add(row.dimension)
        candidates = _collect(
            run,
            config,
            entity,
            opp,
            cutoff,
            documents,
            claims[key],
            obs[key],
            traceable,
            read_text,
            conflicts[key],
        )
        claim_map = {c.claim_id: c for c in claims[key]}
        leads = _strengthen(_distinct(candidates, sources, key), claim_map, documents, score)
        levels = dict.fromkeys(DIMENSIONS, 0)
        for item in leads:
            if not item.separate:
                levels[item.dimension] = max(levels[item.dimension], item.level)
        coverage = sum(
            config.rubric.weight(opp.track.value, dim.value)
            for dim, level in levels.items()
            if level
        )
        estimates = estimate_leads(config, opp, leads, claim_map, score, conflicts[key], cutoff)
        profiles[key] = InformationProfile(
            key, levels, coverage, _maturity(score), tuple(leads), estimates
        )
    return profiles
