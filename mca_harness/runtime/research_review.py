"""Summarize what a round established and what remains testable."""

from __future__ import annotations

from collections import defaultdict
from typing import Mapping, Sequence

from .. import util
from ..domain import AccessLevel, Claim, ClaimStatus, DocumentVersion, Gap, ObsStatus, QueryTask, Support, ToolObservation
from .retrieval_routes import OUTCOMES


_NEXT_EVIDENCE = {
    "accepted_evidence_gap_open": "保留已核字段，另查能提供剩余字段或能排除替代解释的原件。",
    "original_without_matching_evidence": "该原件未解决缺口，沿可对应的项目、标包、论文或执行方改查另一种原件。",
    "access_or_tool_failure": "保留原件标识，换有权限的独立发布入口或开放副本。",
    "candidate_only": "择一回读与待核字段最匹配的原件。候选仍是导航线索。",
    "relevance_filtered": "返回被关联性筛掉。用已核主体、编号或原文名称缩小到同一任务。",
    "retrieval_unconfirmed": "未能确认入口已穷尽，换独立来源核对同一标识。",
    "no_matching_result": "保持对象和原文锚点，把长查询拆为一类文种或一个可核字段再查。",
}


def research_review(gaps: Sequence[Gap], claims: Sequence[Claim], documents: Mapping[str, DocumentVersion],
                    tasks: Sequence[QueryTask], observations: Sequence[ToolObservation]) -> list[dict]:
    """Keep open questions distinct from successful calls and accepted context."""
    by_task = {task.task_id: task for task in tasks}
    by_card = defaultdict(list)
    accepted_by_doc = defaultdict(list)
    for claim in claims:
        if claim.status is ClaimStatus.ACCEPTED:
            accepted_by_doc[claim.document_id].append(claim)

    for observation in observations:
        task = by_task.get(observation.task_id)
        if task is None:
            continue
        origin = (task.params.get("evidence_followup_search_task_id") or task.params.get("search_task_id")
                  or task.params.get("article_search_task_id"))
        parent = by_task.get(origin, task)
        card = parent.card_id or task.params.get("parent_card_id")
        if card and card != "READ":
            by_card[card].append((task, observation))

    result = []
    for gap in sorted(gaps, key=lambda candidate: -candidate.priority):
        if gap.status != "open" or not gap.suggested_cards:
            continue
        history = []
        seen = set()
        for card in gap.suggested_cards:
            for task, observation in reversed(by_card[card]):
                originals = [doc for document_id in observation.document_ids
                             if (doc := documents.get(document_id)) is not None
                             and doc.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)]
                scoped = [claim for doc in originals for claim in accepted_by_doc[doc.document_id]
                          if claim.opportunity_id == gap.opportunity_id and claim.support is not Support.BACKGROUND
                          and (not gap.dimension or claim.dimension == gap.dimension)
                          and (not gap.judgment_key or claim.judgment_key == gap.judgment_key)]
                if scoped:
                    state = "accepted_evidence_gap_open"
                elif originals:
                    state = "original_without_matching_evidence"
                elif observation.status in (ObsStatus.BLOCKED, ObsStatus.DEGRADED):
                    state = "access_or_tool_failure"
                elif observation.items or observation.document_ids:
                    state = "candidate_only"
                elif (observation.actual_params.get("relevance_filtered")
                      or any(isinstance(source, Mapping) and "relevance_filtered=" in str(source.get("error") or "")
                             for source in observation.per_source.values())):
                    state = "relevance_filtered"
                elif observation.status is ObsStatus.UNKNOWN_EMPTY:
                    state = "retrieval_unconfirmed"
                else:
                    state = "no_matching_result"
                sources = tuple(observation.per_source or task.sources)
                raw_query = observation.actual_params.get("query") or task.params.get("query") or task.params.get("url") or ""
                key = (card, task.tool, sources, state, util.norm_for_match(str(raw_query)).casefold())
                if key in seen:
                    continue
                seen.add(key)
                history.append({"card_id": card, "tool": task.tool, "sources": list(sources), "state": state,
                                "observation_id": observation.observation_id,
                                "target": util.public_event_text(raw_query, 100),
                                "stop_reason": observation.stop_reason or "",
                                "next_evidence": _NEXT_EVIDENCE[state],
                                "claim_ids": [claim.claim_id for claim in scoped[:2]],
                                **({"route_outcomes": [
                                    {"source": row["source"], "state": row["state"],
                                        "sent": row["sent"]}
                                    for row in observation.actual_params[OUTCOMES][:4]
                                ]} if observation.actual_params.get(OUTCOMES) else {})})
                if len(history) >= 2:
                    break
            if len(history) >= 2:
                break
        if history:
            result.append({"gap_id": gap.gap_id, "reason_code": gap.reason_code,
                           "question": util.public_event_text(gap.description, 130), "attempts": history})
        if len(result) >= 4:
            break
    return result


def comparison_followups(tasks: Sequence[QueryTask], observations: Sequence[ToolObservation],
                         claims: Sequence[Claim], documents: Mapping[str, DocumentVersion]) -> list[dict]:
    """Carry tested alternatives forward with actual outcomes, independent of model prose."""
    by_parent = defaultdict(list)
    task_map = {task.task_id: task for task in tasks}
    for observation in observations:
        task = task_map.get(observation.task_id)
        if task:
            origin = (task.params.get("evidence_followup_search_task_id") or task.params.get("search_task_id")
                      or task.params.get("article_search_task_id") or task.task_id)
            by_parent[origin].append(observation)
    accepted = {claim.claim_id: claim for claim in claims if claim.status is ClaimStatus.ACCEPTED}
    result = []
    seen = set()
    for task in reversed(tasks):
        decision = task.params.get("evidence_decision") or {}
        comparison = decision.get("comparison")
        if not comparison or decision["decision_id"] in seen:
            continue
        basis = comparison.get("claim_ids") or ()
        if not basis or any(ref not in accepted for ref in basis):
            continue
        observed = by_parent[task.task_id]
        original_ids = {doc_id for observation in observed for doc_id in observation.document_ids
                        if (doc := documents.get(doc_id)) is not None
                        and doc.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)}
        dimensions = set(comparison.get("target_dimensions", ()))
        relevant = [claim for claim in accepted.values() if claim.document_id in original_ids
                    and claim.claim_id not in basis and claim.dimension.value in dimensions
                    and claim.support.value in {"support", "rebuttal"}]
        state = ("related_verified_evidence" if relevant else "original_without_matching_evidence" if original_ids
                 else "awaiting_review_or_alternate" if observed else "awaiting_attempt")
        kinds = sorted({obs.stop_reason for obs in observed if obs.stop_reason})
        result.append({"hypotheses": comparison["hypotheses"], "discriminator": comparison["discriminator"],
                       "if_present": comparison["if_present"], "if_conflicting": comparison["if_conflicting"],
                       "outcome": state, "stop_reasons": kinds[:3], "basis_claim_ids": list(basis),
                       "related_claim_ids": [claim.claim_id for claim in relevant[:3]]})
        seen.add(decision["decision_id"])
        if len(result) >= 2:
            break
    return result
