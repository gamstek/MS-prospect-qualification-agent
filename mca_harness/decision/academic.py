"""Association evidence for the academic track's three-step workflow."""

from __future__ import annotations

from datetime import date
from typing import Any, Mapping, Sequence

from .. import util
from ..academic_papers import COOPERATIVE_PAPER_TASK_REASON
from ..domain import (BusinessWorkflow, Claim, ClaimStatus, Dimension, Entity, Opportunity, OpportunityScore,
                      Support, WorkflowStep)
from .workflow import (
    ACADEMIC_WORKFLOW_FLAG as WORKFLOW_FLAG, accepted_scoped_originals, evaluate_intent_and_need,
    execution_unit_in_original, execution_units, opportunity_claims, scope_claims,
)


def _scholar_in_original(entity: Entity, claim: Claim, title: str = "") -> bool:
    excerpt = util.norm_for_match(title + " " + " ".join(part.quote for part in claim.citations)).casefold()
    return any(name and util.norm_for_match(name).casefold() in excerpt
               for name in (entity.canonical_name, *entity.aliases))


def _bound_scope(opportunity: Opportunity, entity: Entity | None, scoped: Sequence[Claim],
                 documents: Mapping[str, Any], score: OpportunityScore, task_classes: Sequence[str]) -> bool:
    if (entity is None or (entity.run_id, entity.entity_id, entity.track) !=
            (opportunity.run_id, opportunity.entity_id, opportunity.track)
            or score.qualification.get("status") != "pass"):
        return False
    if (entity.identity_status != "ambiguous"
            and util.norm_for_match(entity.primary_unit or "") in execution_units(opportunity)):
        return True
    for claim in accepted_scoped_originals(scoped, documents):
        if (claim.support != Support.SUPPORT or
                COOPERATIVE_PAPER_TASK_REASON in claim.reasons or
                (claim.judgment_key != "DIR-IDENTITY" and claim.fact_class not in task_classes)):
            continue
        document = documents[claim.document_id]
        if execution_unit_in_original(opportunity, document, claim) and _scholar_in_original(entity, claim, document.title or ""):
            return True
    return False


def evaluate_academic_workflow(
    opportunity: Opportunity, claims: Sequence[Claim], documents: Mapping[str, Any],
    score: OpportunityScore, *, task_classes: Sequence[str], cutoff: str | date | None,
    entity: Entity | None = None, parallel: bool = False,
) -> BusinessWorkflow:
    same = opportunity_claims(opportunity, claims)
    scoped = scope_claims(opportunity, same, documents)
    tasks = tuple(claim.claim_id for claim in scoped if claim.status == ClaimStatus.ACCEPTED
                  and claim.support == Support.SUPPORT and claim.fact_class in task_classes
                  and COOPERATIVE_PAPER_TASK_REASON not in claim.reasons)
    scope_bound = _bound_scope(opportunity, entity, scoped, documents, score, task_classes) if parallel else None
    if score.qualification.get("status") != "pass":
        association = WorkflowStep("pending", "学者身份待消歧，需核姓名、单位或正式任职原件")
    elif scope_bound is False:
        association = WorkflowStep("pending", "已定位学者，需核实材料任务实际由哪个执行团队承担")
    elif not tasks:
        association = WorkflowStep("pending", "需用可定位原件把材料实物实验或平台任务对应到本人及执行单元")
    else:
        association = WorkflowStep("passed", "已确认学者、执行单元与材料任务的关联", tasks)
    if parallel and association.status != "passed" and entity is not None:
        # Before material work binds the scope, a claim's unit label is only an index into its original.
        named_teams = tuple(unit for unit in execution_units(opportunity)
                            if any(unit.endswith(suffix) and len(unit) >= len(suffix) + 2
                                   for suffix in ("课题组", "研究组", "实验组", "团队")))
        scoped = [claim for claim in scoped if claim.dimension != Dimension.WILLINGNESS
                  or _scholar_in_original(entity, claim)
                  or any(unit in util.norm_for_match(part.quote) for unit in named_teams for part in claim.citations)]
    return evaluate_intent_and_need(
        opportunity, same, scoped, documents, score, association=association,
        waiting_intent="先确认学者、执行单元和材料任务的关联", cutoff=cutoff,
        scope_bound=scope_bound,
    )
