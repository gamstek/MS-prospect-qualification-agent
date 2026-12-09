"""Host-side policy, budget and stage-gate checks.

The model (or rule planner) only *proposes*.  This module is the host's veto:
tool allowlist, allowed domains, permissions, per-opportunity and per-batch
budgets, stage gates and structural validation of an action proposal.  A denied
proposal is recorded in the audit log with a reason code and never executed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .. import util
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
