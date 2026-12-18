"""Context assembly and budget enforcement for model-backed planning/reading.

The harness keeps the full evidence ledger; the model only ever receives a
budgeted, provenance-preserving projection of that state.  This module is the
single place that decides *what* is sent to a model and how it is trimmed:

* no conversational history is compressed (this product is single-turn);
* long tool observations / documents are selected and clipped, never rewritten;
* every document / claim reference keeps its ledger id so the host can
  re-validate quotes against the stored original;
* clipping is deterministic and explicitly marked.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..academic_papers import PAPER_NEED_LEAD, paper_identity
from ..config import Card, Config
from ..domain import (
    AccessLevel,
    Claim,
    ClaimStatus,
    DocType,
    DocumentVersion,
    ToolObservation,
    Track,
)
from ..runtime.context import PlanningContext, ReadingContext
from .affiliation_conflict import AFFILIATION_SCOPE, academic_affiliation_candidates
from .passage_ranking import rerank_passages
from .reading_passages import (
    Passage,
    academic_news_original,
    document_passages,
    rank_passages,
    select_academic_news_passages,
    select_paper_passages,
    select_passages,
    strong_field_passages,
)
from .research_profile import build_research_profile, search_vocabulary

TRUNCATION_MARKER = "\n…[上下文已裁剪]"
_PASSAGE_EMBEDDING_DOCUMENT_LIMIT = 3
_ORDINARY_PROSE_TYPES = {
    DocType.NEWS, DocType.OTHER, DocType.FACILITY_NOTICE, DocType.PRODUCT_MANUAL,
}


def estimate_tokens(text: str) -> int:
    """Cheap, dependency-free token estimate (CJK ~1 token/char; ASCII ~4:1)."""
    if not text:
        return 0
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    other_chars = len(text) - ascii_chars
    return max(1, other_chars + (ascii_chars + 3) // 4)


def clip_text(text: str, max_chars: int) -> tuple[str, bool]:
    raw = str(text or "")
    limit = max(0, int(max_chars))
    if limit <= 0:
        return "", bool(raw)
    if len(raw) <= limit:
        return raw, False
    if limit <= len(TRUNCATION_MARKER):
        return raw[:limit], True
    head = max(1, limit - len(TRUNCATION_MARKER))
    return raw[:head] + TRUNCATION_MARKER, True


def _clip(text: Any, limit: int) -> str:
    return clip_text(str(text or ""), limit)[0]


@dataclass(frozen=True)
class ContextBudget:
    max_chars: int = 24000
    max_documents: int = 12
    max_document_chars: int = 4000
    max_observations: int = 8
    max_observation_chars: int = 800
    max_known_facts: int = 20
    max_gap_items: int = 8
    max_claim_quote_chars: int = 240

    @classmethod
    def from_config(cls, config: Any) -> "ContextBudget":
        raw = {}
        try:
            raw = dict(config.thresholds.get("context", {}) or {})
        except Exception:
            raw = {}
        defaults = cls()
        return cls(
            max_chars=int(raw.get("max_chars", defaults.max_chars)),
            max_documents=int(raw.get("max_documents", defaults.max_documents)),
            max_document_chars=int(raw.get("max_document_chars", defaults.max_document_chars)),
            max_observations=int(raw.get("max_observations", defaults.max_observations)),
            max_observation_chars=int(raw.get("max_observation_chars", defaults.max_observation_chars)),
            max_known_facts=int(raw.get("max_known_facts", defaults.max_known_facts)),
            max_gap_items=int(raw.get("max_gap_items", defaults.max_gap_items)),
            max_claim_quote_chars=int(raw.get("max_claim_quote_chars",
                                               defaults.max_claim_quote_chars)),
        )

    def to_dict(self) -> dict:
        return {
            "max_chars": self.max_chars,
            "max_documents": self.max_documents,
            "max_document_chars": self.max_document_chars,
            "max_observations": self.max_observations,
            "max_observation_chars": self.max_observation_chars,
            "max_known_facts": self.max_known_facts,
            "max_gap_items": self.max_gap_items,
        }


def _accepted_claims(claims: Sequence[Claim]) -> list[Claim]:
    return [c for c in claims or () if c.status is ClaimStatus.ACCEPTED]


def _observation_digest(observation: ToolObservation, budget: ContextBudget) -> dict:
    items = list(observation.items or ())
    titles = [_clip(item.title, 120) for item in items[:3]]
    return {
        "observation_id": observation.observation_id,
        "task_id": observation.task_id,
        "tool": observation.tool,
        "status": observation.status.value,
        "item_count": len(items),
        "document_ids": list(observation.document_ids or ()),
        "per_source": {
            str(source): {
                "status": str((status or {}).get("status", "")),
                "count": int((status or {}).get("count", 0) or 0),
                "error": _clip((status or {}).get("error", ""), 160),
                "stop_reason": (status or {}).get("stop_reason") or (status or {}).get("reason_code"),
            }
            for source, status in (observation.per_source or {}).items()
        },
        "titles": titles,
        "read_candidates": [
            {"item_id": item.item_id, "title": _clip(item.title, 100), "source_id": item.source_id}
            for item in items[:3] if item.item_id and item.url
        ],
        "error": _clip(observation.error, budget.max_observation_chars // 2),
        "stop_reason": observation.stop_reason,
    }


def _known_fact_digest(claim: Claim, budget: ContextBudget, scored_claim_ids: set[str]) -> dict:
    return {
        "claim_id": claim.claim_id,
        "judgment_key": claim.judgment_key,
        "dimension": claim.dimension.value,
        "fact": _clip(claim.fact, budget.max_observation_chars),
        "quote": _clip(claim.quote, budget.max_claim_quote_chars),
        "document_id": claim.document_id,
        "fact_class": claim.fact_class,
        "status": claim.status.value,
        "support": claim.support.value,
        "validated_anchor": claim.validated_anchor,
        "counted_in_score": claim.claim_id in scored_claim_ids,
        "applicable_unit": _clip(claim.applicable_unit, 90),
        "claim_scope": claim.claim_scope,
    }


def _ledger_claim_state(claim: Claim, scored: bool = False) -> str:
    if claim.status is ClaimStatus.ACCEPTED:
        if claim.support.value == "background":
            return "background"
        if scored:
            return "scored"
        if claim.validated_anchor is not None:
            return "accepted_anchor_unscored"
        return "accepted_without_anchor"
    if claim.status in (ClaimStatus.GAP, ClaimStatus.PROPOSED):
        return "pending"
    return claim.status.value


def _unresolved_claim_states(claims: Sequence[Claim]) -> list[dict]:
    rows = {}
    for claim in reversed(claims):
        if claim.status is ClaimStatus.ACCEPTED:
            continue
        key = (claim.document_id, claim.judgment_key, claim.reason_code, claim.status)
        rows.setdefault(key, {
            "claim_id": claim.claim_id, "document_id": claim.document_id,
            "judgment_key": claim.judgment_key, "status": _ledger_claim_state(claim),
            "reason_code": claim.reason_code,
            "reason": _clip("；".join(claim.reasons), 130),
        })
        if len(rows) >= 4:
            break
    return list(rows.values())


def _source_failures(observations: Sequence[ToolObservation]) -> list[dict]:
    """Keep a compact endpoint-specific record of errors across planning rounds."""
    rows = {}
    for observation in reversed(observations):
        for source, state in observation.per_source.items():
            if not isinstance(state, Mapping):
                continue
            status = state.get("status")
            if status not in {"unknown_empty", "blocked", "degraded"}:
                continue
            reason = _clip(state.get("stop_reason") or state.get("reason_code"), 110) or None
            error = _clip(state.get("error"), 140)
            key = (source, status, reason or observation.stop_reason, error)
            rows.setdefault(key, {
                "source_id": source, "observation_id": observation.observation_id,
                "status": status, "source_reason": reason,
                "observation_stop_reason": observation.stop_reason, "error": error,
            })
    return sorted(rows.values(), key=lambda row: not (row["source_reason"] or row["observation_stop_reason"]))[:6]


def _trim_payload(payload: dict, budget: ContextBudget) -> tuple[dict, dict]:
    """Trim optional lists until the serialized payload fits the character budget."""
    import json

    omitted = {"observations": 0, "known_facts": 0, "gaps": 0, "cards": 0}
    for key, keep in (("original_reads", 3), ("recent_observations", 0), ("known_facts", 0), ("research_review", 1),
                      ("comparison_followups", 0), ("pending_originals", 1), ("gaps", 1),
                      ("unresolved_document_fields", 1),
                      ("unread_passages", 1), ("action_feedback", 1), ("affiliation_candidates", 1),
                      ("source_failures", 1), ("unresolved_claim_states", 1),
                      ("available_cards", 1), ("research_review", 0), ("pending_originals", 0),
                      ("original_reads", 0), ("unresolved_document_fields", 0),
                      ("gaps", 0), ("available_cards", 0), ("unread_passages", 0),
                      ("action_feedback", 0), ("affiliation_candidates", 0), ("source_failures", 0),
                      ("unresolved_claim_states", 0)):
        seq = payload.get(key)
        if not isinstance(seq, list):
            continue
        while len(seq) > keep and len(json.dumps(payload, ensure_ascii=False)) > budget.max_chars:
            seq.pop()
            omitted[key] = omitted.get(key, 0) + 1
    # still too large: clip long fields in place
    while len(json.dumps(payload, ensure_ascii=False)) > budget.max_chars:
        changed = False
        for key in ("known_facts", "recent_observations", "gaps"):
            seq = payload.get(key)
            if not isinstance(seq, list):
                continue
            for item in seq:
                if not isinstance(item, dict):
                    continue
                for field_name in ("fact", "quote", "description", "error"):
                    value = item.get(field_name)
                    if isinstance(value, str) and len(value) > 40:
                        item[field_name] = value[: max(20, len(value) // 2)] + "…"
                        changed = True
                        break
                if changed:
                    break
            if changed:
                break
        if not changed:
            break
    return payload, omitted


def _search_proposal_fields(ctx: PlanningContext, card: Card) -> dict[str, Any]:
    """Describe how an already selected card may be proposed to the host."""
    sources = list(card.source_ids or ())
    if card.card_id in ctx.coverage_revisit_cards:
        return {
            "sources": sources,
            "coverage_revisit": True,
            "search_mode": "coverage_revisit",
            "proposal_params": ["query", "sources", "revisit_basis"],
        }
    if card.card_id in ctx.coverage_due_cards:
        protected = (
            card.card_id == "Q02" and ctx.round_index == 0 and ctx.entity.track is Track.ACADEMIC
        )
        return {
            "declared_sources": sources,
            "search_mode": "protected_author_search" if protected else "rewrite_query",
            "proposal_params": [] if protected else ["query"],
        }
    return {"sources": sources}


def pack_planning_context(
    ctx: PlanningContext, budget: ContextBudget | None = None, *, config: Config | None = None,
) -> dict:
    """Build the bounded planning payload sent to a model-backed planner."""
    budget = budget or ContextBudget()
    entity = ctx.entity
    opportunity = ctx.opportunity
    accepted = _accepted_claims(ctx.claims)
    scored_claim_ids = set(ctx.current_scored_claim_ids)
    scoped = tuple(obs for obs in ctx.observations if obs.opportunity_id == opportunity.opportunity_id)
    today = ctx.run.cutoff_date or ""
    payload: dict[str, Any] = {
        "task": "继续一次单轮研究：根据缺口选择下一批受控动作，或结束并说明原因。",
        "run": {"run_id": ctx.run.run_id, "cutoff_date": today,
                "material_scope": list(ctx.run.material_scope or ())},
        "stage": ctx.stage,
        "round_index": ctx.round_index,
        "entity": {
            "entity_id": entity.entity_id,
            "name": entity.canonical_name,
            "unit": entity.primary_unit,
            "group": entity.group_name,
            "track": entity.track.value,
            "identity_status": entity.identity_status,
            "target_bound_by_input": ctx.has_supplied_academic_target,
            "material_direction": entity.material_direction,
            "title": entity.title_label,
        },
        "opportunity": {
            "opportunity_id": opportunity.opportunity_id,
            "execution_unit": opportunity.execution_unit,
            "site": opportunity.site,
            "site_title": opportunity.title if opportunity.origin_document_id else "",
            "unit_aliases": list(opportunity.unit_aliases),
            "experiment_stage": opportunity.experiment_stage,
            "opportunity_type": opportunity.opportunity_type,
            "buyer": opportunity.buyer,
            "project_ref": opportunity.project_ref,
            "window_status": opportunity.window_status.value,
            "window_deadline": opportunity.window_deadline,
            "stage": opportunity.stage,
        },
        "budget": ctx.budget.to_dict(),
        "tried_cards": list(ctx.tried_cards),
        "tried_tools": list(ctx.tried_tools),
        "gaps": [
            {
                "reason_code": gap.reason_code,
                "dimension": getattr(getattr(gap, "dimension", None), "value",
                                     str(getattr(gap, "dimension", "") or "")),
                "priority": gap.priority,
                "description": _clip(gap.description, 240),
                "suggested_cards": list(gap.suggested_cards or ()),
            }
            for gap in ctx.gaps[: budget.max_gap_items]
        ],
        "available_cards": [
            {
                "card_id": card.card_id,
                "task": card.task,
                "tool": (card.tool if isinstance(getattr(card, "tool", None), str) else ""),
                "target_gap": card.target_gap,
                "expected_facts": list(card.expected_facts or ())[:4],
                "query_terms": list(search_vocabulary(card))[:8],
                **_search_proposal_fields(ctx, card),
            }
            for card in ctx.available_cards
        ],
        "known_facts": [
            _known_fact_digest(claim, budget, scored_claim_ids)
            for claim in accepted[-budget.max_known_facts:]
        ],
        "recent_observations": [
            _observation_digest(observation, budget)
            for observation in list(ctx.observations or ())[-budget.max_observations:]
        ],
        **({"experiment_review": {
            **ctx.experiment_review,
            "decision_rule": ("围绕同一篇论文、样品形态和执行方比较待核环节。"
                              "工具成功只说明有返回。平台制度和同批次线索仍需原件验证。"
                              "若未核实，结合下一入口与其余缺口决定继续补查或提出现场核验问题。"),
        }} if ctx.experiment_review else {}),
        "card_state": [
            {
                "card_id": state.get("card_id"),
                "attempts": state.get("attempts"),
                "attempts_max": state.get("attempts_max"),
                "usable": state.get("usable"),
                "last_status": state.get("last_status"),
                "last_stop_reason": state.get("last_stop_reason"),
                "last_query": state.get("last_query"),
                "last_sources": list(state.get("last_sources") or ()),
                "retry": state.get("retry"),
                "hint": state.get("hint"),
            }
            for state in (ctx.card_states or ())
            if state.get("retry") or state.get("attempts")
        ],
        "evidence_counts": {
            "accepted_claims": len(accepted),
            "documents": len(ctx.documents),
            "conflicts": sum(1 for c in ctx.claims if c.status is ClaimStatus.CONFLICT),
        },
        "evidence_state": dict(Counter(_ledger_claim_state(claim, claim.claim_id in scored_claim_ids)
                                       for claim in ctx.claims)),
        "current_dimension_anchors": dict(ctx.current_dimension_anchors),
        "instructions": (
            "只输出结构化动作 JSON；不得编造事实或引用不存在的证据；"
            "工具错误或空结果时可换卡、读原件，或按已查卡的 card_state 使用允许的重试和来源；"
            "当前事实与采购窗口以 known_facts、evidence_state 和 opportunity 为准；"
            "已接纳的背景与仍待核的材料分别判断。"
            "无进展时 finish 并说明停止原因。"
        ),
    }
    profile = build_research_profile(ctx, config)
    if profile.inputs or profile.hypotheses or profile.anchors:
        payload["research_profile"] = profile.to_payload()
    if ctx.coverage_due_cards:
        payload["instructions"] += (
            "宿主按原计划发出必查卡。protected_author_search 的 Q02 由宿主完成作者首查，"
            "请把规划名额留给其他卡。若材料、适用锚点或卡内文种能提供更明确的查询，"
            "优先用本轮已有的动作名额为一张 rewrite_query 卡提出改词。"
            "该提案用于原定首查，params 内只填 query，并省略动作的 tool。"
            "declared_sources 只供了解卡片声明，宿主选择路线。缺少合适线索则沿用宿主模板。"
        )
    if ctx.coverage_revisit_cards:
        payload["instructions"] += (
            "仅对 search_mode=coverage_revisit 的旧卡，在有实质补证价值时最多提议一次 search。"
            "这类动作的 params 需要 query、只含一个声明来源的 sources，以及 revisit_basis。"
            "revisit_basis 中填原文或候选题名的 anchor，及已核 claim_id"
            "或同卡候选的 observation_id、item_id。query 须含该锚点。"
            "比较上次查询，只有增加新原文锚点或确实换入口才值得提议。"
        )
    if ctx.research_review:
        payload["research_review"] = list(ctx.research_review)
    if ctx.pending_originals:
        payload["pending_originals"] = list(ctx.pending_originals)
    if ctx.comparison_followups:
        payload["comparison_followups"] = list(ctx.comparison_followups)
    if ctx.evidence_review:
        payload["evidence_review"] = {
            "summary": _clip(ctx.evidence_review, 240), "status": "模型复核线索，待以账本状态核对",
        }
    if failures := _source_failures(scoped):
        payload["source_failures"] = failures
    if decisions := _unresolved_claim_states(ctx.claims):
        payload["unresolved_claim_states"] = decisions
    if ctx.unread_passages:
        payload["unread_passages"] = list(ctx.unread_passages[:5])
    if ctx.action_feedback:
        payload["action_feedback"] = list(ctx.action_feedback[:5])
    diagnosed = {doc.identifiers.get("affiliation_candidate_id"): doc.document_id
                 for doc in ctx.documents if doc.identifiers.get("candidate_scope") == AFFILIATION_SCOPE}
    if diagnosed:
        retained = [
            {**vars(candidate), "diagnostic_document_id": diagnosed.get(candidate.candidate_id),
             "scope": "历史任职核查记录，当前评估单位沿用输入"}
            for candidate in academic_affiliation_candidates(entity, scoped)
            if candidate.candidate_id in diagnosed
        ]
        if retained:
            payload["affiliation_candidates"] = retained
    if ctx.original_reads:
        states = ("read", "abstract", "index_only", "failed")
        open_cards = {card for gap in ctx.gaps for card in gap.suggested_cards}
        reads = sorted(reversed(ctx.original_reads), key=lambda item: item.get("card_id") not in open_cards)
        payload["original_read_counts"] = {state: sum(item["status"] == state for item in reads) for state in states}
        payload["original_reads"] = [
            {**item, "url": _clip(item.get("url"), 250), "title": _clip(item.get("title"), 115)}
            for item in reads[:10]
        ]
    if fields := _unresolved_document_fields(ctx):
        payload["unresolved_document_fields"] = fields
    payload, omitted = _trim_payload(payload, budget)
    navigation = {}
    for observation in reversed(ctx.observations[-max(1, budget.max_observations):]):
        for lead in observation.actual_params.get("relevance_rejected", ()):
            if not isinstance(lead, Mapping) or lead.get("reason") != "issuer_alias_navigation_only":
                continue
            query = _clip(lead.get("official_query"), 160)
            if query and len(navigation) < 3:
                navigation.setdefault(query, {"query": query, "observation_id": observation.observation_id})
    if navigation:
        payload["issuer_original_lookups"] = list(navigation.values())
        payload["instructions"] += "issuer_original_lookups 仅用于定位同代码官方披露，媒体线索不可当作事实。"
        while payload["issuer_original_lookups"] and len(json.dumps(payload, ensure_ascii=False)) > budget.max_chars:
            payload["issuer_original_lookups"].pop()
        if not payload["issuer_original_lookups"]:
            payload.pop("issuer_original_lookups")
    article_leads = _article_leads(ctx, budget)
    if article_leads:
        payload["article_leads"] = article_leads
        payload["instructions"] += "article_leads 是论文和网页正文给出的定向查询或回读入口，仅作补证线索。"
        while article_leads and len(json.dumps(payload, ensure_ascii=False)) > budget.max_chars:
            article_leads.pop()
        if not article_leads:
            payload.pop("article_leads")
    cot_insights = _recent_cot_insights(ctx)
    if cot_insights:
        payload["recent_cot_insights"] = cot_insights
        payload["instructions"] += (
            "recent_cot_insights 汇总近期原件阅读的 CoT 洞察与下一步建议，"
            "请优先将其中的具体核查入口转化为带锚点的检索或回读动作。"
        )
        while cot_insights and len(json.dumps(payload, ensure_ascii=False)) > budget.max_chars:
            cot_insights.pop()
        if not cot_insights:
            payload.pop("recent_cot_insights")
    from .retrieval_relevance import extract_anchored_departments

    anchored_depts = extract_anchored_departments(entity, ctx.claims)
    if anchored_depts:
        payload["anchored_departments"] = list(anchored_depts[:4])
        payload["instructions"] += (
            "anchored_departments 是已锚定的对象二级院系/研究单元，"
            "做校级外扩检索（采购、设备、平台）时优先带上该院系锚点，避免召回无关院系。"
        )
    if profile.gap_search:
        visible = {row["card_id"] for row in payload["available_cards"]}
        targets = []
        payload["gap_search"] = {"prefer_missing": profile.prefer_missing, "targets": targets}
        if profile.direction_basis:
            claim_id, document_id = profile.direction_basis
            payload["gap_search"]["direction_basis"] = {
                "claim_id": claim_id, "document_id": document_id,
            }
        if opportunity.project_ref:
            payload["gap_search"]["required_project_term"] = opportunity.project_ref
        for target in profile.gap_search:
            routes = [{"card_id": card_id, "sources": list(sources)}
                      for card_id, sources in target.routes if card_id in visible]
            if not routes:
                continue
            row = {"dimension": target.dimension.value, "goal": target.goal,
                   "terms": list(target.terms), "routes": routes}
            if target.basis:
                row["original_basis"] = dict(zip(("claim_id", "document_id"), target.basis))
            targets.append(row)
            if len(json.dumps(payload, ensure_ascii=False)) > budget.max_chars:
                targets.pop()
                break
        if not targets:
            payload.pop("gap_search")
    payload["context_meta"] = {
        "budget": budget.to_dict(),
        "estimated_tokens": estimate_tokens(__import__("json").dumps(payload, ensure_ascii=False)),
        "omitted": omitted,
    }
    return payload


def _unresolved_document_fields(ctx: PlanningContext) -> list[dict[str, str]]:
    """Attach ledger document identifiers and reading boundaries to open questions."""
    documents = {document.document_id: document for document in ctx.documents}
    fields = {}
    for observation in reversed(ctx.observations):
        for reported in (observation.article_reading or {}).get("missing_fields", ()):
            if not isinstance(reported, Mapping):
                continue
            document_id, field = reported.get("document_id"), reported.get("field")
            if (not isinstance(document_id, str) or document_id not in observation.document_ids
                    or document_id not in documents or not isinstance(field, str) or not field):
                continue
            key = (document_id, field)
            if key in fields:
                continue
            document = documents[document_id]
            row = {"document_id": document_id, "field": _clip(field, 80),
                   "reason": _clip(reported.get("reason"), 160),
                   "title": _clip(document.title, 120), "source_id": document.source_id,
                   "access_level": document.access_level.value}
            if document.doc_type == DocType.PAPER and (identifier := paper_identity(document)):
                if identifier.startswith("10.") and "/" in identifier:
                    row["doi"] = _clip(identifier, 200)
            if next_source := reported.get("verify_next"):
                row["verify_next"] = _clip(next_source, 140)
            fields[key] = row
            if len(fields) >= 6:
                return list(fields.values())
    return list(fields.values())


def _recent_cot_insights(ctx: PlanningContext) -> list[dict[str, Any]]:
    """Surface recent reading CoT summaries and verify_next hints to the planner."""
    insights: list[dict[str, Any]] = []
    seen: set[str] = set()
    for observation in reversed(ctx.observations):
        reading = getattr(observation, "article_reading", None) or {}
        summary = _clip(reading.get("decision_summary"), 240)
        verify_next = [
            _clip(field.get("verify_next"), 140)
            for field in reading.get("missing_fields", ())
            if isinstance(field, Mapping) and field.get("verify_next")
        ]
        if not summary and not verify_next:
            continue
        key = summary or "|".join(verify_next)
        if key in seen:
            continue
        seen.add(key)
        row: dict[str, Any] = {
            "observation_id": observation.observation_id,
            "document_ids": list(observation.document_ids[:3]),
        }
        if summary:
            row["summary"] = summary
        if verify_next:
            row["verify_next"] = verify_next[:3]
        insights.append(row)
        if len(insights) >= 4:
            break
    return insights


def _article_leads(ctx: PlanningContext, budget: ContextBudget) -> list[dict]:
    document_ids = {document.document_id for document in ctx.documents}
    seen = set()
    leads = []
    for observation in reversed(ctx.observations[-max(1, budget.max_observations):]):
        reading = getattr(observation, "article_reading", {}) or {}
        for lead in reading.get("leads", ()):
            if not isinstance(lead, Mapping):
                continue
            document_id = str(lead.get("document_id") or "")
            kind = str(lead.get("kind") or "")
            value = str(lead.get("value") or "")
            key = (document_id, kind, value)
            if document_id not in document_ids or not kind or not value or len(value) > 600 or key in seen:
                continue
            seen.add(key)
            leads.append({"document_id": document_id, "kind": kind[:60], "value": value,
                          "origin": "web" if lead.get("origin") == "web" else "article",
                          "quote": _clip(lead.get("quote"), budget.max_claim_quote_chars),
                          "locator": _clip(lead.get("locator"), 180),
                          "title": _clip(lead.get("title"), 200), "doi": str(lead.get("doi") or "")[:300],
                          **({"signal": _clip(lead.get("signal"), 160),
                              "verify_next": _clip(lead.get("verify_next"), 160),
                              "q_card": _clip(lead.get("q_card"), 12)} if kind == PAPER_NEED_LEAD else {})})
            if len(leads) >= 8:
                return leads
    return leads


def _select_documents(ctx: ReadingContext, budget: ContextBudget) -> list[DocumentVersion]:
    documents = list(ctx.documents.values())
    if getattr(ctx, "review_card", None) is not None:
        return documents[:budget.max_documents]
    order: dict[str, int] = {}
    for index, item in enumerate(ctx.items or ()):
        doc = ctx.doc_for_item(item)
        if doc is not None and doc.document_id not in order:
            order[doc.document_id] = index

    def sort_key(document: DocumentVersion):
        return (order.get(document.document_id, 10_000),
                _reverse_date(document.publish_date), document.document_id)

    documents.sort(key=sort_key)
    return documents[: budget.max_documents]


def _reverse_date(raw: str | None) -> int:
    # lower is better for newest date; invalid/empty dates go last
    if not raw:
        return 0
    try:
        digits = str(raw).replace("-", "")[:8]
        return -int(digits) if digits else 0
    except (TypeError, ValueError):
        return 0


def pack_reading_context(
    ctx: ReadingContext, budget: ContextBudget | None = None, *, question: str = "",
    requested_passages: Sequence[str] = (), seen_passages: Sequence[str] = (),
    diversify_passages: bool = True, preferred_passages: Sequence[str] = (),
) -> dict:
    """Build the bounded reading payload; quotes/document ids stay traceable."""
    budget = budget or ContextBudget()
    question = _clip(question, 400)
    requested = set(requested_passages or ctx.requested_passages)
    focused_reading = bool(question or requested or seen_passages or preferred_passages)
    seen = set(seen_passages)
    diversity_question = question if diversify_passages and not (requested or seen) else ""
    paper_question = " ".join((diversity_question, *(text for _, text in ctx.paper_questions)))
    selected = _select_documents(ctx, budget)
    documents: list[dict] = []
    directory: dict[str, list[Passage]] = {}
    passage_priorities: dict[str, int] = {}
    passage_embedding_attempts = 0
    passage_ranking_enabled = os.getenv("MCA_PASSAGE_RANKING", "hybrid").strip().lower() == "hybrid"
    for document in selected:
        text = ctx.text_for(document.document_id)
        identifiers = document.identifiers or {}
        budget_pages = identifiers.get("pdf_budget_pages", [])
        ranges = identifiers.get("pdf_page_ranges", [])
        procurement_ranges = identifiers.get("procurement_excerpt_ranges", [])
        excerpt_chars = budget.max_document_chars // 2 if budget_pages or procurement_ranges else 0
        document_chars = budget.max_document_chars - excerpt_chars
        clipped, truncated = clip_text(text, document_chars)
        entry = {
            "document_id": document.document_id,
            "title": _clip(document.title, 200),
            "publisher": _clip(document.publisher, 120),
            "source_id": document.source_id,
            "source_family": document.source_family,
            "doc_type": document.doc_type.value,
            "access_level": document.access_level.value,
            "publish_date": document.publish_date,
            "event_date": document.event_date,
            "url": document.url,
            "text": clipped,
            "text_truncated": truncated,
            "text_chars": len(text),
        }
        if focused_reading and document.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT} and text:
            spans = document_passages(document.document_id, text, identifiers, budget.max_document_chars)
            ranked = rank_passages(spans, text, question)
            required_prefix = 1
            if getattr(ctx, "review_card", None) is not None and document.doc_type is not DocType.PAPER:
                preferred_order = {ref: index for index, ref in enumerate(preferred_passages)}
                ranked.sort(key=lambda span: preferred_order.get(span.passage_id, len(preferred_order)))
                required_prefix = max(1, sum(span.passage_id in preferred_order for span in ranked))
            if not requested and not seen and spans and spans[0].section == "页首" and text.startswith("题名："):
                # The JATS preamble contains auditable author affiliation, not an abstract.
                ranked = [spans[0], *(span for span in ranked if span is not spans[0])]
                required_prefix = 2
            directory[document.document_id] = ranked
            if requested and not any(span.passage_id in requested for span in spans):
                continue
            if not requested and not seen and len(text) <= budget.max_document_chars:
                entry["text"], entry["text_truncated"] = text, False
                excerpt_chars = 0
            elif document_chars > 0:
                entry["text"] = ""
                entry["text_truncated"] = True
                eligible = [span for span in ranked if (span.passage_id in requested if requested
                                                        else span.passage_id not in seen)]
                if (document.doc_type is DocType.PAPER and not requested
                        and (diversity_question or preferred_passages)):
                    valid_ids = {span.passage_id for span in eligible}
                    picked = select_paper_passages(
                        eligible, text, paper_question if diversity_question else "", document_chars,
                        author_names=(ctx.entity.canonical_name, *ctx.entity.aliases),
                        preferred=tuple(ref for ref in preferred_passages if ref in valid_ids),
                        required_prefix=required_prefix,
                    )
                    passage_priorities.update((span.passage_id, rank)
                                              for rank, span in enumerate(picked))
                elif (diversity_question and not preferred_passages and ctx.review_card is None
                      and academic_news_original(document, ctx.opportunity.track)):
                    picked = select_academic_news_passages(
                        eligible, text, diversity_question, document_chars,
                        entity=ctx.entity, required_prefix=required_prefix,
                    )
                    passage_priorities.update((span.passage_id, rank)
                                              for rank, span in enumerate(picked))
                else:
                    picked = select_passages(eligible, text, diversity_question,
                                             document_chars, required_prefix=required_prefix)
                    if (
                        passage_ranking_enabled and diversity_question
                        and not (requested or preferred_passages or ctx.review_card)
                        and required_prefix == 1 and document.doc_type in _ORDINARY_PROSE_TYPES
                        and document.locator_kind not in {"page", "table_row"}
                        and not (ranges or budget_pages or procurement_ranges
                                 or identifiers.get("project_rows"))
                        and passage_embedding_attempts < _PASSAGE_EMBEDDING_DOCUMENT_LIMIT
                    ):
                        passage_embedding_attempts += 1
                        protected = strong_field_passages(picked, text, diversity_question)
                        reranked = rerank_passages(
                            eligible, text, diversity_question, document_chars,
                            document_id=document.document_id, protected=protected,
                        )
                        if reranked is not eligible:
                            picked = select_passages(
                                reranked, text, diversity_question, document_chars,
                                required_prefix=len({eligible[0], *protected}),
                            )
                            passage_priorities.update((span.passage_id, rank)
                                                      for rank, span in enumerate(picked))
                    if getattr(ctx, "review_card", None) is not None:
                        passage_priorities.update((span.passage_id, rank)
                                                  for rank, span in enumerate(picked))
                entry["passages"] = [
                    {
                        **span.reference(document.document_id), "text": text[span.start:span.end],
                    }
                    for span in sorted(picked, key=lambda span: span.start)
                ]
        elif requested:
            continue
        if excerpt_chars:
            focused = []
            for page in budget_pages:
                if not isinstance(page, int) or not 1 <= page <= len(ranges):
                    continue
                start, end = ranges[page - 1]
                if not 0 <= start < end <= len(text):
                    continue
                excerpt, _ = clip_text(text[start:end], excerpt_chars)
                focused.append({"pdf_page": page, "start": start,
                                "end": start + len(excerpt.removesuffix(TRUNCATION_MARKER)), "text": excerpt})
                excerpt_chars -= len(excerpt)
                if excerpt_chars <= 0:
                    break
            if focused:
                entry["project_budget_excerpts"] = focused
        if procurement_ranges and excerpt_chars > 0:
            focused_procurement = []
            for selected_range in procurement_ranges:
                if not isinstance(selected_range, dict):
                    continue
                start, end = selected_range.get("start"), selected_range.get("end")
                if not isinstance(start, int) or not isinstance(end, int) or not 0 <= start < end <= len(text):
                    continue
                excerpt, _ = clip_text(text[start:end], excerpt_chars)
                focused_procurement.append({"label": selected_range.get("label"), "start": start,
                                            "end": start + len(excerpt.removesuffix(TRUNCATION_MARKER)),
                                            "text": excerpt})
                excerpt_chars -= len(excerpt)
                if excerpt_chars <= 0:
                    break
            if focused_procurement:
                entry["procurement_attachment_excerpts"] = focused_procurement
        documents.append(entry)
    items = [
        {
            "item_id": item.item_id,
            "title": _clip(item.title, 200),
            "url": item.url,
            "source_id": item.source_id,
            "publish_date": item.publish_date,
            "doc_type": item.doc_type,
            "snippet": _clip(item.snippet, 300),
            "document_id": (ctx.doc_for_item(item).document_id
                            if ctx.doc_for_item(item) is not None else ""),
        }
        for item in list(ctx.items or ())[: budget.max_documents]
    ]
    accepted = _accepted_claims(ctx.claims)
    payload: dict[str, Any] = {
        "task": "从下列已读原件中提出可核事实；同一原件的多处依据分别摘录并定位。",
        "run": {"run_id": ctx.run.run_id, "cutoff_date": ctx.run.cutoff_date},
        "opportunity": {
            "opportunity_id": ctx.opportunity.opportunity_id,
            "execution_unit": ctx.opportunity.execution_unit,
            "named_research_group": _clip(getattr(ctx.entity, "group_name", None) or "", 120),
            "site": ctx.opportunity.site,
            "site_title": ctx.opportunity.title if ctx.opportunity.origin_document_id else "",
            "unit_aliases": list(ctx.opportunity.unit_aliases),
            "buyer": ctx.opportunity.buyer,
            "project_ref": ctx.opportunity.project_ref,
            "track": ctx.opportunity.track.value,
        },
        "entity": {
            "name": ctx.entity.canonical_name,
            "unit": ctx.entity.primary_unit,
            "material_direction": ctx.entity.material_direction,
        },
        "documents": documents,
        "items": items,
        "known_claims": [
            {
                "claim_id": claim.claim_id,
                "judgment_key": claim.judgment_key,
                "document_id": claim.document_id,
                "quote": _clip(claim.quote, budget.max_claim_quote_chars),
                "support": claim.support.value,
                "validated_anchor": claim.validated_anchor,
            }
            for claim in accepted[-budget.max_known_facts:]
        ],
        "instructions": (
            "quote 必须逐字来自对应 document.text、project_budget_excerpts 或 procurement_attachment_excerpts；"
            "同一原件的其他位置单列 additional_citations，无法定位的细节省略；"
            "文档被标记 truncated 时不要引用被裁剪掉的尾部内容；"
            "每个事实只写一条，事实与推断分开。"
        ),
    }
    if focused_reading:
        payload["question"] = question
        payload["unread_passages"] = []
        payload["instructions"] += (
            "document.passages 也是可引原文。按当前问题研读，"
            "可用 unread_passages 的 passage_id 继续回读同一份已保存原件。"
        )
    if ctx.rule_verified_facts:
        payload["rule_verified_facts"] = [
            {"document_id": claim.document_id, "judgment_key": claim.judgment_key,
             "fact": _clip(claim.fact, 160), "locator": _clip(claim.locator, 80),
             "validated_anchor": claim.validated_anchor, "claim_scope": claim.claim_scope}
            for claim in ctx.rule_verified_facts
            if any(document["document_id"] == claim.document_id for document in documents)
        ][:budget.max_known_facts]
        payload["instructions"] += (
            "rule_verified_facts 列出本次已按原件核验的字段。保留原报告期、披露口径和证据档位。"
            "优先找尚未核到、可以提高证据档位或构成反证的内容。"
            "如需补读这些年报，在 missing_fields 写明对应 document_id、待核字段和理由。"
        )

    reading_reserve = min(400, budget.max_chars // 10) if focused_reading else 0
    limit = budget.max_chars - reading_reserve

    def context_meta(serialized: str) -> dict[str, Any]:
        return {
            "budget": budget.to_dict(),
            "estimated_tokens": estimate_tokens(serialized),
            "documents_included": len(documents),
            "documents_seen": len(selected),
            "truncated_documents": [
                doc["document_id"] for doc in documents if doc["text_truncated"]
            ],
        }

    def within_budget() -> bool:
        serialized = json.dumps(payload, ensure_ascii=False)
        if len(serialized) > limit:
            return False
        meta = json.dumps({"context_meta": context_meta(serialized)}, ensure_ascii=False)
        return len(serialized) + len(meta) <= budget.max_chars

    while not within_budget() and documents:
        # shrink text tails deterministically before dropping documents
        changed = False
        if focused_reading and payload["items"]:
            payload["items"].pop()
            continue
        for document in documents:
            if document["text"] and len(document["text"]) > 400:
                document["text"] = document["text"][: max(200, len(document["text"]) // 2)] + TRUNCATION_MARKER
                document["text_truncated"] = True
                changed = True
                if within_budget():
                    break
        if not changed:
            if focused_reading:
                passage_document = next((doc for doc in reversed(documents) if len(doc.get("passages", ())) > 1), None)
                if passage_document is not None:
                    spans = passage_document["passages"]
                    last_priority = max(range(len(spans)), key=lambda pos: (
                        passage_priorities.get(spans[pos]["passage_id"], pos), pos,
                    ))
                    spans.pop(last_priority)
                    continue
            removed = documents.pop()
            payload["omitted_documents"] = payload.get("omitted_documents", 0) + 1
            payload["items"] = [item for item in items
                                if item.get("document_id") != removed.get("document_id")]
            if "rule_verified_facts" in payload:
                payload["rule_verified_facts"] = [fact for fact in payload["rule_verified_facts"]
                                                  if fact["document_id"] != removed["document_id"]]
    if focused_reading:
        unread = payload["unread_passages"]
        for document in documents:
            document_id = document["document_id"]
            prefix = document["text"].removesuffix(TRUNCATION_MARKER)
            inspected = seen | {span["passage_id"] for span in document.get("passages", ())}
            for span in directory.get(document_id, ()):
                if span.end <= len(prefix) or span.passage_id in inspected:
                    continue
                unread.append(span.reference(document_id))
                if not within_budget():
                    unread.pop()
                    break
                if len(unread) >= 16:
                    break
            if len(unread) >= 16:
                break
    payload["context_meta"] = context_meta(json.dumps(payload, ensure_ascii=False))
    return payload


__all__ = [
    "ContextBudget",
    "TRUNCATION_MARKER",
    "clip_text",
    "estimate_tokens",
    "pack_planning_context",
    "pack_reading_context",
]
