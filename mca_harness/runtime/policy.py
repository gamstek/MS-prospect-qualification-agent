"""Host-side policy, budget and stage-gate checks.

The model (or rule planner) only *proposes*.  This module is the host's veto:
tool allowlist, allowed domains, permissions, per-opportunity and per-batch
budgets, stage gates and structural validation of an action proposal.  A denied
proposal is recorded in the audit log with a reason code and never executed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, NamedTuple, Sequence

from .. import util
from ..academic_papers import (
    PAPER_NEED_LEAD,
    paper_identity,
    paper_task_material,
    paper_task_priority,
)
from ..config import Config
from ..domain import (
    RC, ActionName, ActionProposal, Opportunity, QueryTask, validate_action,
)
from ..errors import PolicyDenied
from ..errors import StoreError
from ..store import Store
from .planning_output import invalid_action_parameters
from .q_coverage import coverage_cards

#: actions allowed per outer stage
STAGE_ACTIONS: dict[str, set[str]] = {
    "intake": {"request_review", "finish"},
    "planning": {"search", "request_review", "finish"},
    "executing": {"search", "read", "finish"},
    "verifying": {"verify", "request_review", "finish"},
    "gap_check": {"search", "finish", "request_review"},
    "freezing": {"finish"},
}


def full_q_coverage(config: Config, opportunity: Opportunity) -> bool:
    return (bool(config.thresholds.get("budgets.complete_q_coverage", False))
            and not opportunity.parent_opportunity_id
            and opportunity.opportunity_type == "research_task")


@dataclass
class BudgetSnapshot:
    cards_used: int = 0
    cards_limit: int = 0
    rounds_used: int = 0
    rounds_limit: int = 0
    requests_used: int = 0
    requests_limit: int = 0
    run_requests_used: int = 0
    run_requests_limit: int = 0
    model_calls_used: int = 0

    @property
    def cards_remaining(self) -> int:
        return max(0, self.cards_limit - self.cards_used)

    @property
    def rounds_remaining(self) -> int:
        return max(0, self.rounds_limit - self.rounds_used)

    @property
    def requests_remaining(self) -> int:
        return max(0, min(self.requests_limit - self.requests_used,
                          self.run_requests_limit - self.run_requests_used))

    def to_dict(self) -> dict[str, Any]:
        return util.to_jsonable(self)


class PolicyEnforcer:
    def __init__(self, config: Config, store: Store) -> None:
        self.config = config
        self.store = store
        budgets = config.thresholds.budgets
        self.first_round_cards = int(budgets.get("cards_per_opportunity_first_round", 2))
        self.targeted_rounds = int(budgets.get("targeted_rounds_max", 2))
        self.requests_per_opportunity = int(budgets.get("requests_per_opportunity", 12))
        self.requests_per_run = int(budgets.get("requests_per_run", 600))
        self.concurrent_tasks = int(budgets.get("concurrent_tasks_max", 2))
        self.model_calls_per_opportunity = int(budgets.get("model_calls_per_opportunity", 12))
        self.cards_limit = self.first_round_cards + self.targeted_rounds
        #: 同一张卡最多发几次：首次 + 重试。重试只计请求，不再占卡。
        self.card_attempts_max = max(1, int(budgets.get("card_attempts_max", 2)))

    # -- budget ----------------------------------------------------------- #
    def budget(self, run_id: str, opportunity_id: str) -> BudgetSnapshot:
        used = self.store.budget_used(run_id, opportunity_id)
        run_used = self.store.budget_used(run_id)
        card_limit = self.cards_limit
        if self.config.thresholds.get("budgets.complete_q_coverage", False):
            try:
                opportunity = self.store.get_opportunity(opportunity_id, run_id)
            except StoreError:
                opportunity = None
            if opportunity is not None and full_q_coverage(self.config, opportunity):
                card_limit = max(card_limit, len(coverage_cards(self.config, opportunity.track)))
        return BudgetSnapshot(
            cards_used=int(used.get("cards", 0)),
            cards_limit=card_limit,
            rounds_used=int(used.get("rounds", 0)),
            rounds_limit=self.targeted_rounds,
            requests_used=int(used.get("requests", 0)),
            requests_limit=self.requests_per_opportunity,
            run_requests_used=int(run_used.get("requests", 0)),
            run_requests_limit=self.requests_per_run,
            model_calls_used=int(used.get("model_calls", 0)),
        )

    def record_card(self, run_id: str, opportunity_id: str) -> int:
        return self.store.add_budget(run_id, opportunity_id, "cards", 1)

    def record_round(self, run_id: str, opportunity_id: str) -> int:
        return self.store.add_budget(run_id, opportunity_id, "rounds", 1)

    # -- checks ----------------------------------------------------------- #
    def check_action(self, proposal: ActionProposal, *, stage: str,
                     opportunity: Opportunity, run_id: str,
                     card_attempts: Mapping[str, int] | None = None,
                     reserved_followup: bool = False) -> list[str]:
        if invalid_params := invalid_action_parameters(proposal.params):
            return [f"{RC.P_ACTION_INVALID}:{param}" for param in invalid_params]
        errors: list[str] = []
        allowed_actions = STAGE_ACTIONS.get(stage, {"finish"})
        if proposal.action.value not in allowed_actions:
            errors.append(f"{RC.P_STAGE_GATE}:{proposal.action.value}@{stage}")
        if proposal.action is ActionName.SEARCH and not self.config.policy.permitted("public_search"):
            errors.append(RC.P_POLICY_DENIED + ":public_search")
        errors.extend(validate_action(
            proposal,
            allowed_tools=self.config.policy.tool_allowlist,
            allowed_cards=self._allowed_cards(opportunity),
        ))
        budget = self.budget(run_id, opportunity.opportunity_id)
        if proposal.action is ActionName.SEARCH:
            attempts = (card_attempts or {}).get(proposal.card_id or "", 0)
            if not attempts and budget.cards_remaining <= 0:
                errors.append(RC.P_BUDGET_EXHAUSTED + ":cards")
            if budget.requests_remaining <= 0:
                errors.append(RC.P_BUDGET_EXHAUSTED + ":requests")
            if attempts >= self.card_attempts_max and not reserved_followup:
                errors.append(
                    f"{RC.P_BUDGET_EXHAUSTED}:card_attempts({proposal.card_id}={attempts})")
        params = proposal.params or {}
        sources = params.get("sources") or []
        if sources:
            unknown = [s for s in sources if s not in self.config.sources]
            if unknown:
                errors.append(RC.P_ACTION_INVALID + ":unknown_sources:" + ",".join(unknown))
        for source_id in sources:
            source = self.config.sources.get(source_id)
            if (source and source.url and source.connector not in ("manual", "offline")
                    and not self.config.policy.domain_allowed(source.url)):
                errors.append(RC.P_POLICY_DENIED + f":domain:{source_id}")
        url = str(params.get("url", ""))
        if url and not self.config.policy.domain_allowed(url):
            errors.append(RC.P_POLICY_DENIED + ":domain")
        return errors

    def _allowed_cards(self, opportunity: Opportunity) -> Iterable[str]:
        playbook = self.config.playbooks.get(opportunity.track.value)
        cards: set[str] = set(self.config.cards)
        if playbook:
            cards = set(playbook.first_round) | set(playbook.targeted_rounds)
            for stage in playbook.stages:
                cards |= set(stage.allowed_cards)
        return cards

    # -- tasks ------------------------------------------------------------ #
    def validate_task(self, task: QueryTask) -> list[str]:
        errors = []
        if task.tool not in self.config.policy.tool_allowlist:
            errors.append(RC.P_TOOL_NOT_ALLOWED)
        if not task.idempotency_key:
            errors.append(RC.P_ACTION_INVALID + ":idempotency_key")
        return errors

    def check_batch_limits(self, run_id: str) -> list[str]:
        errors: list[str] = []
        run_used = self.store.budget_used(run_id)
        if int(run_used.get("requests", 0)) >= self.requests_per_run:
            errors.append(RC.P_BUDGET_EXHAUSTED + ":run_requests")
        return errors

    def require(self, condition: bool, code: str, message: str) -> None:
        if not condition:
            raise PolicyDenied(message, detail={"reason": code})


# --------------------------------------------------------------------------- #
# stop rules (merged from stop_rules.py)
# --------------------------------------------------------------------------- #
class AcademicProgress(NamedTuple):
    anchors: frozenset[tuple[str, int]]
    passed: frozenset[str]
    leads: frozenset[str]


def academic_progress(score, observations, cutoff: str | None = None) -> AcademicProgress:
    """Snapshot scored anchors, passed workflow steps, and viable academic leads."""
    workflow = getattr(score, "business_workflow", None)
    qualification = getattr(score, "qualification", {})
    passed = {
        step for step in ("association", "intent", "need")
        if getattr(getattr(workflow, step, None), "status", None) == "passed"
    }
    if qualification.get("status") == "pass":
        passed.add("qualification")
    anchors = {
        (key, value.anchor)
        for key, value in getattr(score, "dimensions", {}).items()
        if value.anchor is not None
    }
    leads = set()
    lead_kinds = {"project_number", "instrument_model", "instrument_name",
                  "testing_lab", "test_method"}
    for observation in observations:
        for item in observation.items:
            if cutoff and item.publish_date and item.publish_date > cutoff:
                continue
            ids = item.identifiers or {}
            priority = (paper_task_priority(item)
                        if ids.get("author_affiliation_status") == "matched" else 0)
            if ((priority >= 2 or (priority == 1 and paper_task_material(item)))
                    and (ref := paper_identity(item))):
                leads.add(f"paper:{ref}")
            if ids.get("search_mode") == "academic_named_funding_program" and item.url:
                leads.add(f"funding:{item.url}")
        for lead in (observation.article_reading or {}).get("leads", ()):
            if lead.get("kind") in lead_kinds and lead.get("value"):
                leads.add(f'{lead["kind"]}:{str(lead["value"]).casefold()}')
            if (lead.get("kind") == PAPER_NEED_LEAD and lead.get("value")
                    and lead.get("verify_next")
                    and lead.get("document_id") in observation.document_ids):
                leads.add(f'{PAPER_NEED_LEAD}:{str(lead["value"]).casefold()}')
    return AcademicProgress(frozenset(anchors), frozenset(passed), frozenset(leads))


def academic_progress_delta(before: AcademicProgress, after: AcademicProgress) -> dict:
    """Compute dimension improvements, newly passed steps, and new lead count."""
    earlier = dict(before.anchors)
    improved = sorted(key for key, anchor in after.anchors if anchor > earlier.get(key, -1))
    return {
        "improved_dimensions": improved,
        "passed_steps": sorted(after.passed - before.passed),
        "relevant_new_leads": len(after.leads - before.leads),
    }


def made_progress(*, accepted_delta: int, new_leads: int) -> bool:
    """Return True when a round gained accepted facts or new deduplicated leads."""
    return accepted_delta > 0 or new_leads > 0


def stale_rounds_after(*, progress: bool, round_index: int, had_executions: bool,
                       stale_before: int, limit: int) -> int:
    """Return updated consecutive no-progress round count (round 0 never counts)."""
    if round_index < 1 or not had_executions:
        return 0 if progress else int(stale_before)
    return 0 if progress else int(stale_before) + 1


def reached_no_new_fact(stale_rounds: int, limit: int) -> bool:
    """Return True when consecutive no-progress rounds reach ``limit``."""
    return int(stale_rounds) >= max(1, int(limit))


# --------------------------------------------------------------------------- #
# VOI / Empirical-Bayes Beta-Bernoulli source scheduling
# --------------------------------------------------------------------------- #
@dataclass
class SourceBandit:
    """Empirical-Bayes source scheduler weighted by missing-dimension VOI.

    Uses a mildly conservative ``Beta(prior_alpha, prior_beta)`` posterior
    so a small number of zero-yield pulls quickly demotes empty sources
    while proven high-yield sources keep priority, with decaying exploration.
    """

    prior_alpha: float = 1.0
    prior_beta: float = 2.0
    exploration: float = 0.15
    _pulls: dict[tuple[str, str], int] = field(default_factory=dict)
    _rewards: dict[tuple[str, str], float] = field(default_factory=dict)

    def record(self, source_id: str, dimension: str, reward: float) -> None:
        key = (str(source_id), str(dimension))
        self._pulls[key] = self._pulls.get(key, 0) + 1
        self._rewards[key] = self._rewards.get(key, 0.0) + max(0.0, min(1.0, float(reward)))

    def score(self, source_id: str, dimension: str, *, weight: float = 1.0) -> float:
        key = (str(source_id), str(dimension))
        pulls = self._pulls.get(key, 0)
        rewards = self._rewards.get(key, 0.0)
        posterior = (rewards + self.prior_alpha) / (pulls + self.prior_alpha + self.prior_beta)
        bonus = self.exploration / math.sqrt(pulls + 1)
        return max(0.0, float(weight)) * (posterior + bonus)

    def rank_sources(
        self, sources: Iterable[str], dimension: str, *, weight: float = 1.0,
    ) -> list[str]:
        scored = [
            (self.score(sid, dimension, weight=weight), idx, sid)
            for idx, sid in enumerate(sources)
        ]
        scored.sort(key=lambda row: (-row[0], row[1]))
        return [sid for _, _, sid in scored]


def should_early_exit(
    coverage_history: Sequence[float], *, window: int = 2, min_delta: float = 1.0,
) -> bool:
    """Return True when the last ``window`` transitions each gained < ``min_delta``."""
    need = max(1, int(window)) + 1
    if len(coverage_history) < need:
        return False
    tail = coverage_history[-need:]
    return all((tail[i + 1] - tail[i]) < min_delta for i in range(need - 1))
