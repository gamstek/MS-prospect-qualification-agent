"""Round context assembly.

The host rebuilds the context every round (technical design §7.1).  The model /
rule planner only receives the current opportunity, the approved tool surface,
a few evidence snippets with ids, the open gaps and the budget summary -- never
the whole ledger.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..config import Card, Config
from ..domain import (
    AccessLevel, ActionProposal, Claim, ClaimStatus, DocumentVersion, Entity, Gap, ObservationItem, Opportunity,
    OpportunityScore, QueryTask, Run, ToolObservation,
)
from .. import util
from .evidence_recovery import prior_original_reads
from .retry_policy import build_card_states
from .research_review import comparison_followups, research_review


@dataclass
class BudgetView:
    """Integer counters the planner may spend."""

    round_index: int = 0
    cards_used: int = 0
    cards_remaining: int = 0
    rounds_remaining: int = 0
    requests_used: int = 0
    requests_remaining: int = 0
    model_calls_used: int = 0

    def to_dict(self) -> dict:
        return util.to_jsonable(self)


@dataclass
class PlanningContext:
    run: Run
    opportunity: Opportunity
    entity: Entity
    stage: str
    round_index: int
    gaps: tuple[Gap, ...] = ()
    tried_cards: tuple[str, ...] = ()
    tried_tools: tuple[str, ...] = ()
    available_cards: tuple[Card, ...] = ()
    card_states: tuple[dict, ...] = ()
    budget: BudgetView = field(default_factory=BudgetView)
    claims: tuple[Claim, ...] = ()
    documents: tuple[DocumentVersion, ...] = ()
    observations: tuple[ToolObservation, ...] = ()
    previous_actions: tuple[ActionProposal, ...] = ()
    experiment_review: Mapping[str, Any] = field(default_factory=dict)
    research_review: tuple[dict, ...] = ()
    pending_originals: tuple[dict, ...] = ()
    comparison_followups: tuple[dict, ...] = ()
    evidence_review: str = ""
    original_reads: tuple[dict, ...] = ()
    unread_passages: tuple[dict, ...] = ()
    action_feedback: tuple[dict, ...] = ()
    current_scored_claim_ids: tuple[str, ...] = ()
    current_dimension_anchors: Mapping[str, int | None] = field(default_factory=dict)
    coverage_revisit_cards: tuple[str, ...] = ()
    coverage_due_cards: tuple[str, ...] = ()

    def card_ids(self) -> list[str]:
        return [c.card_id for c in self.available_cards]

    def gap_keys(self) -> list[str]:
        return [g.judgment_key or g.reason_code for g in self.gaps]

    @property
    def has_supplied_academic_target(self) -> bool:
        return (self.opportunity.track.value == "academic" and self.entity.identity_status != "ambiguous"
                and bool(self.entity.canonical_name and self.entity.primary_unit))

    def evidence_refs(self) -> tuple[str, ...]:
        claims = tuple(dict.fromkeys(claim.claim_id for claim in self.claims if claim.status is ClaimStatus.ACCEPTED))[-4:]
        if claims:
            return claims
        if self.opportunity.origin_document_id:
            return (self.opportunity.origin_document_id,)
        documents = tuple(dict.fromkeys(doc_id for obs in self.observations for doc_id in obs.document_ids))[-3:]
        return documents or tuple(obs.observation_id for obs in self.observations[-3:])


@dataclass
class ReadingContext:
    run: Run
    opportunity: Opportunity
    entity: Entity
    observation: ToolObservation
    items: tuple[ObservationItem, ...]
    documents: Mapping[str, DocumentVersion]
    texts: Mapping[str, str]
    claims: tuple[Claim, ...] = ()
    already_seen: frozenset[str] = frozenset()
    question: str = ""
    paper_questions: tuple[tuple[str, str], ...] = ()
    requested_passages: tuple[str, ...] = ()
    preferred_passages: tuple[str, ...] = ()
    review_card: Card | None = None
    review_judgment_keys: tuple[str, ...] = ()
    review_attributed_papers: tuple[str, ...] = ()
    review_direction_card_id: str = ""
    review_role: Mapping[str, str] = field(default_factory=dict)
    rule_verified_facts: tuple[Claim, ...] = ()

    def doc_for_item(self, item: ObservationItem) -> DocumentVersion | None:
        explicit = item.raw.get("document_id") if isinstance(item.raw, dict) else None
        if explicit and explicit in self.documents:
            return self.documents[explicit]
        for doc in self.documents.values():
            if doc.url and item.url and util.url_key(doc.url) == util.url_key(item.url):
                return doc
        if len(self.documents) == 1:
            return next(iter(self.documents.values()))
        return None

    def text_for(self, document_id: str) -> str:
        return self.texts.get(document_id, "")


def first_round_issue_limit(config: Config) -> int:
    """首轮最多发几张卡：为定向补查轮预留卡池。

    首轮把 ``cards_per_opportunity_first_round`` 张卡一次发完时，补查轮的
    ``available_cards`` 只剩缺口卡，"定向补查"退化成"一张卡一次机会"。
    ``first_round_reserve_cards`` 让首轮少发几张，剩余卡在后续轮次继续可用。
    """
    budgets = config.thresholds.budgets
    cards = int(budgets.get("cards_per_opportunity_first_round", 6))
    reserve = int(budgets.get("first_round_reserve_cards", 0) or 0)
    return max(1, cards - max(0, reserve))


def build_planning_context(
    *, run: Run, opportunity: Opportunity, entity: Entity, stage: str, round_index: int,
    gaps: Sequence[Gap], claims: Sequence[Claim], documents: Sequence[DocumentVersion],
    observations: Sequence[ToolObservation], tasks: Sequence[QueryTask], config: Config,
    cards_remaining: int, rounds_remaining: int, requests_remaining: int,
    requests_used: int, model_calls_used: int = 0,
    experiment_review: Mapping[str, Any] | None = None,
    pending_originals: Sequence[dict] = (),
) -> PlanningContext:
    playbook = config.playbooks.get(opportunity.track.value)
    tried_cards = tuple(dict.fromkeys(t.card_id for t in tasks))
    tried_tools = tuple(dict.fromkeys(t.tool for t in tasks))
    available: list[Card] = []
    if playbook:
        candidates: list[str] = []
        if round_index == 0:
            if opportunity.track.value == "academic":
                # Person-first round 0: anchor identity (Q01) and author methods/papers (Q02)
                # before broadening to shared instruments, funding, and campus-wide cards (Q03-Q06).
                person_anchor = [cid for cid in playbook.first_round if cid in ("Q01", "Q02")]
                candidates.extend(person_anchor or playbook.first_round)
            else:
                candidates.extend(playbook.first_round)
        else:
            if opportunity.track.value == "academic":
                # A first-round reserve defers coverage, even when a gap card
                # happens to occupy the remaining slots in the next plan.
                candidates.extend(playbook.first_round)
            for gap in gaps:
                candidates.extend(gap.suggested_cards)
            if opportunity.track.value != "academic":
                candidates.extend(playbook.first_round)
            candidates.extend(playbook.targeted_rounds)
        seen: set[str] = set()
        for card_id in candidates:
            if card_id in seen or card_id in tried_cards:
                continue
            card = config.cards.get(card_id)
            if card is None:
                continue
            if card.track not in (opportunity.track.value, "both"):
                continue
            seen.add(card_id)
            available.append(card)
    limit = max(0, cards_remaining)
    if round_index == 0:
        limit = min(limit, first_round_issue_limit(config))
    available = available[:limit]
    budget = BudgetView(
        round_index=round_index,
        cards_used=sum(card_id in config.cards for card_id in tried_cards),
        cards_remaining=max(0, cards_remaining),
        rounds_remaining=max(0, rounds_remaining),
        requests_used=requests_used,
        requests_remaining=max(0, requests_remaining),
        model_calls_used=model_calls_used,
    )
    document_map = {doc.document_id: doc for doc in documents}
    return PlanningContext(
        run=run, opportunity=opportunity, entity=entity, stage=stage,
        round_index=round_index, gaps=tuple(gaps), tried_cards=tried_cards,
        tried_tools=tried_tools, available_cards=tuple(available), budget=budget,
        claims=tuple(claims), documents=tuple(documents), observations=tuple(observations),
        experiment_review=experiment_review or {},
        research_review=tuple(research_review(gaps, claims, document_map, tasks, observations)),
        pending_originals=tuple(pending_originals),
        comparison_followups=tuple(comparison_followups(tasks, observations, claims, document_map)),
        original_reads=prior_original_reads(observations, tasks, document_map, claims, config.policy),
        card_states=tuple(build_card_states(
            tasks, observations,
            original_ids={doc.document_id for doc in documents
                          if doc.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)},
            attempts_max=int(config.thresholds.budgets.get("card_attempts_max", 2) or 2))),
    )


def build_reading_context(
    *, run: Run, opportunity: Opportunity, entity: Entity,
    observation: ToolObservation, documents: Mapping[str, DocumentVersion],
    texts: Mapping[str, str], claims: Sequence[Claim], question: str = "",
    paper_questions: tuple[tuple[str, str], ...] = (),
    requested_passages: tuple[str, ...] = (),
    preferred_passages: tuple[str, ...] = (),
    rule_verified_facts: tuple[Claim, ...] = (),
) -> ReadingContext:
    seen = frozenset(
        f"{c.judgment_key}|{c.document_id}|{c.quote}" for c in claims
    )
    return ReadingContext(
        run=run, opportunity=opportunity, entity=entity, observation=observation,
        items=tuple(observation.items), documents=documents, texts=texts,
        claims=tuple(claims), already_seen=seen, question=question, paper_questions=paper_questions,
        requested_passages=requested_passages,
        preferred_passages=preferred_passages,
        rule_verified_facts=rule_verified_facts,
    )


def context_summary(ctx: PlanningContext) -> dict[str, Any]:
    """Compact, PII-free summary stored in the audit log for replay/debugging."""
    summary = {
        "stage": ctx.stage,
        "round_index": ctx.round_index,
        "gaps": [g.reason_code for g in ctx.gaps],
        "tried_cards": list(ctx.tried_cards),
        "tried_tools": list(ctx.tried_tools),
        "available_cards": ctx.card_ids(),
        "card_state": [state for state in ctx.card_states if state.get("retry")],
        "budget": ctx.budget.to_dict(),
        "claims_accepted": sum(1 for c in ctx.claims if c.status.value == "accepted"),
        "subject_given": ctx.has_supplied_academic_target,
        "documents": len(ctx.documents),
        "observations": len(ctx.observations),
    }
    if review := ctx.experiment_review:
        summary["experiment_probe"] = {
            key: review[key] for key in ("document_id", "observations", "next_phase", "verified_claim_ids")
        }
    if ctx.comparison_followups:
        summary["comparison_followups"] = list(ctx.comparison_followups)
    if ctx.coverage_revisit_cards:
        summary["coverage_revisit_cards"] = list(ctx.coverage_revisit_cards)
    return summary


def days_between(start: _dt.date, end: _dt.date) -> int:
    return (end - start).days


def score_summary(score: OpportunityScore | None) -> dict[str, Any]:
    if score is None:
        return {}
    return {
        "s": score.s, "l": score.l, "u": score.u, "coverage": score.coverage,
        "tier": score.tier.value if score.tier else None,
        "dimensions": {
            key: {"anchor": dim.anchor, "claims": list(dim.claim_ids)}
            for key, dim in score.dimensions.items()
        },
    }
