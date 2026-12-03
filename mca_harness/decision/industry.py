"""Legal entity and execution-unit evidence for industrial opportunities."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Mapping, Sequence

from .. import util
from ..domain import (
    AccessLevel, BusinessWorkflow, Claim, ClaimStatus, Dimension, DocType, Entity, Opportunity, OpportunityScore,
    Support, Track, WorkflowStep,
)
from .pilot import MATERIAL_TASK_FACTS
from .workflow import (
    accepted_scoped_originals, bound_procurement, evaluate_intent_and_need,
    execution_unit_in_original, execution_units, opportunity_claims, scope_claims,
)


_MATERIAL_USE = re.compile(
    r"(?:材料|配方|电池|电解液|高分子|催化剂|合金|粉体|涂层|陶瓷|半导体|浆料)"
    r"[^。；\n]{0,18}(?:研发|中试验证|小试|批次质控|质检|检验|检测|表征|实验)|"
    r"(?:研发|中试验证|批次质控|质检|检测|表征)[^。；\n]{0,12}(?:材料|配方)",
)


def _company_names(entity: Entity) -> set[str]:
    return {util.norm_for_match(name) for name in (entity.canonical_name, (entity.attrs or {}).get("legal_name")) if name}


def _material_use_lot(opportunity: Opportunity, claim: Claim, document: Any) -> bool:
    """A bound lot can show a planned material task when the purpose is stated in its original."""
    return (opportunity.opportunity_type == "procurement_lot" and bool(opportunity.buyer)
            and util.norm_for_match(claim.applicable_unit or "") in execution_units(opportunity)
            and claim.judgment_key in {"WIL-PROC-INTENT", "WIL-PROC-OPEN"}
            and bound_procurement(opportunity, claim)
            and getattr(document, "doc_type", None) == DocType.PROCUREMENT_NOTICE
            and getattr(document, "access_level", None) in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            and any(_MATERIAL_USE.search(util.nfkc(part.quote)) for part in claim.citations))


def _association(
    opportunity: Opportunity, entity: Entity | None, claims: Sequence[Claim], scoped: Sequence[Claim],
    documents: Mapping[str, Any],
) -> WorkflowStep:
    if (entity is None or entity.track != Track.INDUSTRY or entity.identity_status == "ambiguous"
            or (entity.run_id, entity.entity_id) != (opportunity.run_id, opportunity.entity_id)):
        return WorkflowStep("pending", "需核企业法人及其与执行基地的归属关系")
    company_names = _company_names(entity)
    if not company_names or not execution_units(opportunity):
        return WorkflowStep("pending", "需核企业全称和实际执行单元")
    accepted = accepted_scoped_originals(scoped, documents)
    excluded = tuple(claim.claim_id for claim in accepted if claim.support == Support.REBUTTAL
                     and claim.fact_class == "direction.excluded")
    if excluded:
        return WorkflowStep("stopped", "原件证实本执行单元的任务不涉及材料研发、中试或质控", excluded)

    scoped_ids = {claim.claim_id for claim in scoped}
    identities = [claim for claim in claims if claim.document_id in documents and claim.status == ClaimStatus.ACCEPTED
                  and claim.support == Support.SUPPORT
                  and claim.judgment_key == "DIR-IDENTITY"
                  and (claim.claim_id in scoped_ids or util.norm_for_match(claim.applicable_unit or "") in company_names)]
    tasks = [claim for claim in accepted if claim.support == Support.SUPPORT and (
        claim.fact_class in MATERIAL_TASK_FACTS or _material_use_lot(opportunity, claim, documents[claim.document_id])
    )]
    if entity.identity_status != "verified" and not identities:
        # A dated scoped original can bind an unlisted entity by its legal name.
        issuers = {util.norm_for_match(getattr(documents[claim.document_id], "publisher", "") or "") for claim in tasks}
        excerpts = [util.norm_for_match(part.quote) for claim in tasks for part in claim.citations]
        named = company_names & issuers or any(name in excerpt for name in company_names for excerpt in excerpts)
        if not named:
            return WorkflowStep("pending", "需补法人全称、证券标识或可核验的企业与基地归属原件")
    if not tasks:
        return WorkflowStep("pending", "需补本执行单元的材料配方研发、中试验证或批次质控任务原件",
                            tuple(claim.claim_id for claim in identities))
    ids = tuple(util.distinct_ordered(claim.claim_id for claim in [*identities, *tasks]))
    return WorkflowStep("passed", "已核企业、执行单元及其材料研发、中试或质控任务", ids)


def _bound_scope(opportunity: Opportunity, entity: Entity | None, scoped: Sequence[Claim],
                 documents: Mapping[str, Any], association: WorkflowStep) -> bool:
    if (entity is None or entity.identity_status == "ambiguous"
            or (entity.run_id, entity.entity_id, entity.track) != (opportunity.run_id, opportunity.entity_id, opportunity.track)):
        return False
    if association.status == "passed":
        return True
    names = _company_names(entity)
    units = execution_units(opportunity)
    if not names or not units:
        return False
    originals = accepted_scoped_originals(scoped, documents)
    if opportunity.opportunity_type == "procurement_lot":
        return any(claim.support == Support.SUPPORT and bound_procurement(opportunity, claim)
                   and getattr(documents[claim.document_id], "doc_type", None) == DocType.PROCUREMENT_NOTICE
                   for claim in originals)
    for claim in originals:
        if claim.support != Support.SUPPORT:
            continue
        document = documents[claim.document_id]
        if _traced_project_unit(opportunity, document):
            return True
        if not execution_unit_in_original(opportunity, document, claim):
            continue
        excerpt = util.norm_for_match(f"{document.title or ''} " + " ".join(part.quote for part in claim.citations))
        if util.norm_for_match(document.publisher or "") in names or any(name in excerpt for name in names):
            return True
    return False


def _traced_project_unit(opportunity: Opportunity, document: Any) -> bool:
    trace = (getattr(document, "identifiers", None) or {}).get("project_trace") or {}
    return bool(opportunity.opportunity_type == "project_research" and opportunity.origin_document_id
                and document.source_id == "S41" and trace.get("bound")
                and trace.get("origin_document_id") == opportunity.origin_document_id
                and util.norm_for_match(trace.get("subject") or "") in execution_units(opportunity))


def evaluate_industry_workflow(
    opportunity: Opportunity, entity: Entity | None, claims: Sequence[Claim], documents: Mapping[str, Any],
    score: OpportunityScore, *, cutoff: str | date | None, parallel: bool = False,
) -> BusinessWorkflow:
    same = opportunity_claims(opportunity, claims)
    scoped = scope_claims(opportunity, same, documents)
    association = _association(opportunity, entity, same, scoped, documents)
    scope_bound = _bound_scope(opportunity, entity, scoped, documents, association) if parallel else None
    if parallel and association.status != "passed":
        scoped = [claim for claim in scoped if claim.dimension != Dimension.WILLINGNESS
                  or bound_procurement(opportunity, claim) or _traced_project_unit(opportunity, documents[claim.document_id])
                  or execution_unit_in_original(opportunity, documents[claim.document_id], claim)]
    return evaluate_intent_and_need(
        opportunity, same, scoped, documents, score, association=association,
        waiting_intent="先核清法人、执行单元和材料研发/中试/质控任务", cutoff=cutoff,
        scope_bound=scope_bound,
    )
