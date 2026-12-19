"""Single-opportunity research loop and batch orchestration.

Responsibilities (technical design §3.1, §5.2, §7.2):

* fixed outer stages (attribution -> planning -> executing -> verifying ->
  gap_check -> freezing) with the playbook's stage gates applied;
* an inner loop that re-plans from the observations it just received;
* a deterministic ``read`` step: live search hits are turned into read tasks so
  an online source can actually produce verifiable evidence;
* observation + original versions + evidence + checkpoint committed in **one
  transaction**;
* resume recovery: re-queues failed tasks and re-reads committed-but-unread
  observations before continuing;
* budget/deadline/repeat-source/ban/closed-window stop conditions;
* procurement/research window lifecycle with deadlines, same-day ambiguity and
  independent follow-up opportunities;
* append-only audit events with ids and reason codes (never chain-of-thought).
"""

from __future__ import annotations

import datetime as _dt
import json
import marshal
import os
import re
import sys
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Literal, Mapping, Sequence, TypedDict
from urllib.parse import urlsplit

from .. import util
from ..academic_papers import COOPERATIVE_PAPER_TASK_REASON
from ..academic_papers import (
    PAPER_NEED_LEAD, indexed_paper_method_fact, joint_paper_evidence, paper_need_quote,
    paper_task_material, paper_task_priority, topic_only_abstract,
)
from ..config import Card, Config
from ..decision.workflow import academic_construction_background, industry_construction_scope, parallel_workflow_enabled, workflow_enabled
from ..domain import (
    PROCUREMENT_DEADLINE_WINDOWS, RC, AccessLevel, ActionName, ActionProposal, Checkpoint, Claim, ClaimDecision, ClaimProposal,
    ClaimStatus, Conflict, Dimension, DocType, DocumentVersion, Entity, Gap,
    ObsStatus, ObservationItem, Opportunity, OpportunityScore, QueryTask,
    ResearchStatus, Run, RunStatus, Snapshot, Support, TaskStatus, Track,
    ToolObservation, WindowStatus,
)
from ..errors import McaError, StoreError
from ..evidence.gap import G_WINDOW_UNKNOWN
from ..evidence.procurement import academic_procurement_followup_stages, official_academic_lot_event, official_lot_event
from ..evidence.verifier import (
    PERSONAL_DIRECTION_REASON,
    WORKFLOW_EQUIVALENCE_SUPPORTED,
    ExperimentReview,
    VerifyContext,
    detect_conflicts,
    procurement_attachment_facts,
    public_grant_facts,
    requires_experiment_evidence,
    shared_inventory_facts,
    verified_grant_award_fact,
    verify_batch,
    verify_claim,
)
from ..events import Event, EventType
from ..experiment_review import PROBE_CARD, experiment_review, find_experiment_focus, new_timeline_stages, probe_item_state
from ..store import Store
from ..tools.academic_identity import discovery_pinyin_name, extract_bilingual_author_name
from ..tools.academic_institution import (
    campus_team_basis, indexed_paper_author_matches, recorded_institution_campus,
    verified_institution_domains,
)
from ..tools.base import ExecutionResult
from ..tools.connectors.grant_directory import supports_grant_program
from ..tools.connectors.open_paper_methods import normal_doi, normal_pmcid
from ..tools.connectors.procurement import (
    institution_procurement_anchor, labelled_lot_refs, notice_anchor, procurement_attachment_binding,
)
from .academic_seeds import (
    academic_funding_programs, academic_material_topics, academic_team_profile_query,
    academic_work_seeds, funded_research_owner,
    faculty_candidate_roots, funding_program_lookup_query, grant_campus_entry_url, grant_lead_priority,
    paper_funding_seeds,
    paper_grant_publisher, profile_funding_seeds,
    paper_instrument_topic, paper_reference_seeds, procurement_original_leads, project_procurement_query,
    unrelated_faculty_candidate, verified_faculty_campuses, verified_grant_campuses,
)
from .async_runtime import CancellationToken, ModelBudgetExceeded, RunCancelled
from .author_retry import choose_author_retry, choose_institution_retry
from .context import (PlanningContext, ReadingContext, build_planning_context, build_reading_context,
                      context_summary, first_round_issue_limit)
from .context_budget import ContextBudget
from .evidence_decision import (EvidenceOption, business_gaps_by_option, choose_evidence_next, comparison_evidence,
                                infer_performing_role)
from .evidence_history import collect_evidence_history, evidence_route
from .evidence_recovery import (PAPER_EXECUTION_FOCUS, OriginalRecovery, certificate_failed_originals,
                                covered_read_urls, original_recoveries, original_url_key,
                                paper_recovery_dimensions, retained_paper_dois)
from .lead_followup import (
    disclosure_period,
    exhausted_grant_routes,
    grant_followup_budget,
    same_period_disclosure,
)
from .original_followup import ARCHIVE_KIND, archive_followups, archive_read_rejection
from .research_review import research_review
from .planner import HeuristicPlanner, Planner, academic_connectors
from .policy import (
    AcademicProgress,
    PolicyEnforcer,
    SourceBandit,
    academic_progress,
    academic_progress_delta,
    full_q_coverage,
    made_progress,
    reached_no_new_fact,
    stale_rounds_after,
)
from .q_coverage import (
    card_lineage, coverage_blocker, coverage_cards, coverage_receipt, coverage_revisit_sources,
    task_question_card,
)
from .q_review import plan_q_review, q_review_passages, rejection_passages
from .query_guard import sanitize_search_query
from . import retrieval_relevance
from .read_ranking import ReadCandidate, faculty_profile_rank, reorder_read_candidates
from .reading_passages import (
    execution_reread_passages,
    observed_candidate,
    owned_documents,
    select_retained_passages,
    unseen_passages,
)
from .retrieval_depth import RetrievalCandidate, RetrievalDepthPlan, RetrievalRoute, route_retrieval_depth
from .retrieval_routes import (
    ALIAS_ROUTE,
    OUTCOMES,
    RouteHistory,
    official_byline_route,
    route_outcomes,
)
from .research_profile import (
    QueryAction, QueryAudit, build_research_profile, public_rewrite_summary, query_fingerprint,
    validate_query_rewrite,
)
from .retry_policy import RETRY_SAME, attempts_by_card, classify_failure, unavailable_search_sources
from .scheduling import DispatchDeadlineReached, RequestScope, Scheduling, request_scope
from .scheduling import timestamp as dispatch_timestamp
from .scheduling import release_unsent_request, unsent_request
from .semantic_review import SemanticReview, needs_semantic_review, review_high_impact
from .verification_recovery import (
    CONTEXT,
    RECHECK_KIND,
    WORDING,
    apply_recovery,
    hard_rejection,
    matches_recheck,
    reader_rejection_kind,
    recovery_plan,
    rejection_kind,
    rejection_recovery,
    review_instruction,
)

TERMINAL_WINDOWS = {"awarded", "terminated", "accepted", "operational"}
_PLANNER_FINISH_REASONS = (
    RC.S_REVIEWABLE, RC.S_NO_NEW_FACT, RC.S_REPEAT_SOURCE, RC.S_ACCESS_BLOCKED,
)
_Q_SWEEP_STOPS = (*_PLANNER_FINISH_REASONS, RC.S_MAX_ROUNDS, RC.S_NO_VIABLE_EVIDENCE_ROUTE,
                  RC.S_ACADEMIC_INTENT_STOPPED, RC.S_INDUSTRY_INTENT_STOPPED,
                  RC.S_INDUSTRY_SCOPE_EXCLUDED)
_BUSINESS_STOPS = (RC.S_ACADEMIC_INTENT_STOPPED, RC.S_INDUSTRY_INTENT_STOPPED,
                   RC.S_INDUSTRY_SCOPE_EXCLUDED)
STAGE_SEQUENCE = ("attribution", "planning", "executing", "verifying", "gap_check", "freezing")
#: source connector types that expose a proper read() adapter
READABLE_CONNECTORS = {
    "openalex", "crossref", "paper_mcp", "http_html", "offline", "bocha", "cninfo",
    "institution_directory", "procurement_publisher", "chengezhao_procurement", "company_site_directory",
    "guangdong_public_trading", "grant_directory", "open_paper_methods", "shared_instrument", "lab_operations",
    "project_trace", "cnbm_procurement", "regional_projects",
}
#: default caps for the deterministic read step
DEFAULT_READS_PER_OBSERVATION = 2
DEFAULT_READS_PER_ROUND = 4
MAX_SITE_OPPORTUNITIES_PER_GROUP = 2
MAX_BUDGET_PROJECTS_PER_ISSUER = 2
EVIDENCE_FOLLOWUPS_PER_ROUND = 2
_PAPER_ORIGINAL_MAX_ESTIMATE = 3  # One publisher read, including DOI and document fetches.
_PAPER_INDEX_EXTRA_REQUESTS = 1  # The OpenAlex institution lookup precedes the works request.
_ACADEMIC_WINDOW_ROUTES = frozenset({"project_procurement", "procurement_original"})
_PAPER_SEARCH_ROUTES = frozenset({
    "paper_gap_lead", "paper_method_original", ARCHIVE_KIND, ALIAS_ROUTE,
})
_PAPER_METHOD_FIELDS = frozenset({"sample", "role", "site", "actual_activity"})
_DEPTH_ORIGINAL_LEVELS = {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT,
                          AccessLevel.MANUAL_TRANSCRIPTION}
_PAPER_FIELD_CARDS = {"sample": "Q02", "test_method": "Q02", "role": "Q03",
                      "site": "Q03", "actual_activity": "Q03", "funding": "Q05"}
FollowupSpec = tuple[str, str, str, str, dict[str, Any], dict[str, Any], str]


class RoundPlan(TypedDict):
    accepted_before: int
    prior_leads: list[str]
    academic_anchors: list[tuple[str, int]]
    academic_steps: list[str]
    academic_leads: list[str]
    track_academic_progress: bool
    had_focus: bool
    experiment: dict[str, Any]
    proposed_probe: bool
    finish_reason: str


@dataclass
class OpportunityRunResult:
    opportunity_id: str
    research_status: str
    stop_reason: str
    rounds: int = 0
    claims_accepted: int = 0
    observations: int = 0
    score: OpportunityScore | None = None
    gap_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    followup_opportunity_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "opportunity_id": self.opportunity_id,
            "research_status": self.research_status,
            "stop_reason": self.stop_reason,
            "rounds": self.rounds,
            "claims_accepted": self.claims_accepted,
            "observations": self.observations,
            "gap_ids": list(self.gap_ids),
            "errors": list(self.errors),
            "followup_opportunity_id": self.followup_opportunity_id,
            "score": self.score.to_dict() if self.score else None,
        }


@dataclass
class BatchRunResult:
    run_id: str
    status: str
    started_at: str
    finished_at: str = ""
    opportunities: tuple[OpportunityRunResult, ...] = ()
    scores: dict[str, OpportunityScore] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    snapshot_id: str = ""
    stop_reasons: dict[str, str] = field(default_factory=dict)
    pending_opportunities: tuple[str, ...] = ()
    failed_opportunities: tuple[str, ...] = ()
    cancelled: bool = False

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "opportunities": [o.to_dict() for o in self.opportunities],
            "scores": {k: v.to_dict() for k, v in self.scores.items()},
            "counts": self.counts,
            "snapshot_id": self.snapshot_id,
            "stop_reasons": self.stop_reasons,
            "pending_opportunities": list(self.pending_opportunities),
            "failed_opportunities": list(self.failed_opportunities),
            "cancelled": self.cancelled,
        }


class ResearchRunner:
    def __init__(self, *, config: Config, store: Store, registry: Any,
                 planner: Planner | None = None, enforcer: PolicyEnforcer | None = None,
                 clock: Callable[[], str] | None = None, max_rounds: int | None = None,
                 max_workers: int | None = None,
                 cancel_token: CancellationToken | None = None,
                 read_ranking: str = "rules",
                 academic_engine: Literal["native", "langgraph"] = "native",
                 scheduling: Scheduling | None = None,
                 low_yield_routing: bool | None = None) -> None:
        if read_ranking not in ("baseline", "rules"):
            raise ValueError(f"Unknown original read ranking: {read_ranking}")
        if academic_engine not in ("native", "langgraph"):
            raise ValueError(f"Unknown academic execution engine: {academic_engine}")
        self.academic_engine = academic_engine
        self.read_ranking = read_ranking
        self.config = config
        self.store = store
        self.registry = registry
        self.planner = planner or HeuristicPlanner(config)
        self.enforcer = enforcer or PolicyEnforcer(config, store)
        self.clock = clock or util.utc_now_iso
        self.cancel_token = cancel_token or CancellationToken()
        self.max_rounds = max_rounds or (self.enforcer.targeted_rounds + 1)
        self.max_workers = max_workers or max(1, int(self.enforcer.concurrent_tasks))
        self.scheduling = scheduling or Scheduling.load(config.thresholds.get("scheduling"))
        budgets = config.thresholds.budgets
        self.adaptive_retrieval_depth = budgets.get("adaptive_retrieval_depth", False) is True
        self.low_yield_routing = (
            self.adaptive_retrieval_depth if low_yield_routing is None else low_yield_routing
        )
        self.reads_per_observation = int(budgets.get("read_tasks_per_observation",
                                                     DEFAULT_READS_PER_OBSERVATION))
        self.reads_per_round = int(budgets.get("read_tasks_per_round",
                                              DEFAULT_READS_PER_ROUND))
        self._batch_started_at: str | None = None
        self._evidence_model_rounds: set[tuple[str, str, int, str]] = set()
        self._semantic_reviews: dict[tuple[str, str, str], Any] = {}
        #: 连续"本轮无任何新增可用线索"的轮数；由 stop_conditions.no_new_fact_rounds 决定上限
        self._stale_rounds = 0
        # source-level resilience state for the current process/batch
        resilience = config.thresholds.get("tool_resilience", {}) or {}
        self._max_tool_attempts = max(1, int(resilience.get("max_attempts", 2)))
        self._circuit_threshold = max(1, int(resilience.get("circuit_breaker_failures", 2)))
        self._source_failures: dict[tuple[str, str], int] = {}
        self._circuit_sources: set[tuple[str, str]] = set()
        self._circuit_lock = threading.Lock()

    def cancel(self, reason: str = "cancelled by host") -> None:
        """Ask the current runner to stop at the next host boundary."""
        self.cancel_token.cancel(reason)

    @contextmanager
    def _model_stream(self, run_id: str, opportunity_id: str, stage: str, *,
                      kind: str, task_id: str | None = None):
        bus = getattr(self.store, "event_bus", None)
        set_hook = getattr(self.planner, "set_stream_hook", None)
        if bus is None or set_hook is None:
            yield
            return

        def publish(frames: int, characters: int) -> None:
            bus.publish(Event("", run_id, stage, EventType.MODEL_STREAM,
                              {"kind": kind, "frames": frames, "characters": characters},
                              self.clock(), opportunity_id, task_id))

        set_hook(publish)
        try:
            yield
        finally:
            set_hook(None)

    # ------------------------------------------------------------------ #
    # batch
    # ------------------------------------------------------------------ #
    def run_batch(self, run_id: str, *, resume: bool = False,
                  max_opportunities: int | None = None) -> BatchRunResult:
        run = self.store.get_run(run_id)
        if (self.academic_engine == "langgraph" and Track.ACADEMIC.value in run.tracks
                and run.status is not RunStatus.INITIALIZED and not resume):
            raise McaError("该 LangGraph 批次已启动，请使用 --resume 续跑或创建新批次。")
        started = self.clock()
        self._batch_started_at = started
        run.status = RunStatus.RUNNING
        self.store.update_run(run)
        reserve_first = bool(self.scheduling and self.scheduling.reserve_first_probes)
        if reserve_first:
            self.store.release_first_requests(run_id)
        if self.cancel_token.cancelled:
            self.store.log_event(run_id, "batch", "run_cancelled", {
                "reason": self.cancel_token.reason, "phase": "before_start",
            }, now=started)
        self.store.log_event(run_id, "batch", "batch_start", {
            "resume": resume, "cutoff_date": run.cutoff_date,
            **({"scheduling": asdict(self.scheduling)} if self.scheduling else {}),
            "tracks": list(run.tracks), "config_digest": run.config_digest, "read_ranking": self.read_ranking,
            "runtime": {"python": sys.executable, "runner": __file__,
                        "academic_engine": self.academic_engine,
                        "low_yield_routing": self.low_yield_routing,
                        "decision_digest": util.sha256_bytes(b"".join(marshal.dumps(method.__code__) for method in (
                            self._round, self._check_round, self._restore_queued_round,
                            self._plan_round, self._collect_round, self._review_round,
                            self._evidence_followup_specs, self._run_evidence_followups,
                            self._select_evidence_step, original_recoveries, research_review, comparison_evidence,
                            route_retrieval_depth, route_outcomes, official_byline_route)))},
        }, now=started)

        opportunities = self.store.list_opportunities(run_id)
        if max_opportunities:
            opportunities = opportunities[:max_opportunities]
        try:
            results, errors = self._run_batch_queue(
                run, opportunities, resume=resume, max_opportunities=max_opportunities,
            )
        finally:
            if reserve_first:
                self.store.release_first_requests(run_id)

        # rank all scores per track/tier once the whole batch is frozen
        scores = {s.opportunity_id: s for s in self.store.list_scores(run_id)}
        opportunities_now = {o.opportunity_id: o for o in self.store.list_opportunities(run_id)}
        try:
            from ..decision.tiers import rank_scores
            ranked = rank_scores(list(scores.values()), opportunities_now, self.config,
                                 cutoff=run.cutoff_date)
            for score in ranked:
                self.store.save_score(score)
                scores[score.opportunity_id] = score
        except Exception as exc:  # ranking must not lose the frozen scores
            self.store.log_event(run_id, "freezing", "ranking_error", {
                "error": str(exc)[:300]}, now=self.clock())

        if self.cancel_token.cancelled:
            self.store.log_event(run_id, "batch", "run_cancelled", {
                "reason": self.cancel_token.reason, "phase": "batch_end",
            }, now=self.clock())
        counts = self.store.counts(run_id)
        processed = {r.opportunity_id for r in results}
        pending = tuple(o.opportunity_id for o in opportunities_now.values()
                        if o.opportunity_id not in processed
                        and (o.research_status is not ResearchStatus.FROZEN or o.opportunity_id not in scores))
        failed = tuple(r.opportunity_id for r in results if r.stop_reason == "S_ERROR")
        any_partial = any(r.research_status != "frozen" for r in results)
        final_status = (RunStatus.PARTIAL if pending or any_partial or errors or self.cancel_token.cancelled
                        else RunStatus.FROZEN)
        run = self.store.get_run(run_id)
        run.status = final_status
        self.store.update_run(run)
        finished = self.clock()
        snapshot = self._freeze_snapshot(run_id, now=finished)
        stop_reasons = {r.opportunity_id: r.stop_reason for r in results}
        self.store.log_event(run_id, "batch", "batch_end", {
            "status": final_status.value,
            "opportunities": len(results),
            "claims_accepted": counts.get("accepted_claims", 0),
            "snapshot_id": snapshot.snapshot_id,
            "errors": errors[:5],
            "pending_opportunities": list(pending),
            "failed_opportunities": list(failed),
            "cancelled": self.cancel_token.cancelled,
        }, now=finished)
        return BatchRunResult(
            run_id=run_id, status=final_status.value, started_at=started,
            finished_at=finished, opportunities=tuple(results), scores=scores,
            counts=counts, snapshot_id=snapshot.snapshot_id, stop_reasons=stop_reasons,
            pending_opportunities=pending, failed_opportunities=failed, cancelled=self.cancel_token.cancelled)

    def _run_batch_queue(
        self, run: Run, opportunities: Sequence[Opportunity], *, resume: bool,
        max_opportunities: int | None,
    ) -> tuple[list[OpportunityRunResult], list[str]]:
        """Run a bounded rolling batch, with one writer scope per entity and a final join."""
        run_id = run.run_id
        width = self.scheduling.active_opportunities if self.scheduling else 1
        fork = getattr(self.planner, "fork_for_opportunity", None)
        if width > 1 and type(self.planner) is not HeuristicPlanner and not callable(fork):
            width = 1
        queued = list(opportunities)
        scheduled = {op.opportunity_id: index for index, op in enumerate(queued)}
        results: list[OpportunityRunResult] = []
        errors: list[str] = []
        active: dict[Future, Opportunity] = {}

        def settle(opportunity: Opportunity, execute: Callable[[], OpportunityRunResult]) -> None:
            oid = opportunity.opportunity_id
            try:
                result = execute()
            except Exception as exc:  # one opportunity must not abort the batch
                errors.append(f"{oid}: {exc}")
                self.store.log_event(run_id, "batch", "opportunity_error", {
                    "error": str(exc)[:400], "error_type": type(exc).__name__,
                    "traceback": traceback.format_exc(limit=2)[-800:],
                }, opportunity_id=oid, now=self.clock())
                broken = self.store.get_opportunity(oid, run_id)
                broken.research_status = ResearchStatus.PARTIAL
                broken.stage = "failed"
                broken.updated_at = self.clock()
                self.store.update_opportunity(broken)
                result = OpportunityRunResult(
                    opportunity_id=oid, research_status="partial", stop_reason="S_ERROR",
                    errors=(str(exc)[:200],),
                )
            finally:
                if self.scheduling and self.scheduling.reserve_first_probes:
                    self.store.release_first_requests(run_id, oid)
            results.append(result)
            if self.scheduling:
                self.store.log_event(run_id, "batch", EventType.OPPORTUNITY_FINISHED, {
                    "status": result.research_status, "stop_reason": result.stop_reason,
                }, opportunity_id=oid, now=dispatch_timestamp())
            if result.stop_reason != "S_RESUME_SKIPPED":
                for child in self._new_batch_children(run_id, opportunity, scheduled):
                    if max_opportunities and len(scheduled) >= max_opportunities:
                        break
                    queued.append(child)
                    scheduled[child.opportunity_id] = len(scheduled)

        with ThreadPoolExecutor(max_workers=width) as pool:
            while queued or active:
                blocked = self.cancel_token.cancelled or (
                    self.scheduling is not None and self._deadline_reached(run, self.clock())
                )
                to_start: list[Opportunity] = []
                if not blocked:
                    busy = {op.entity_id for op in active.values()}
                    pending_parents = {op.opportunity_id for op in (*queued, *active.values())}
                    ordered = (sorted(queued, key=self._opportunity_queue_key)
                               if width > 1 else queued[:])
                    for op in ordered:
                        if len(active) + len(to_start) >= width:
                            break
                        if width > 1 and (op.entity_id in busy
                                          or op.parent_opportunity_id in pending_parents):
                            continue
                        queued.remove(op)
                        busy.add(op.entity_id)
                        to_start.append(self.store.get_opportunity(op.opportunity_id, run_id))
                self._reserve_first_probes(run_id, to_start)
                for op in to_start:
                    oid = op.opportunity_id
                    if self.scheduling:
                        self.store.log_event(run_id, "batch", EventType.OPPORTUNITY_ADMITTED, {
                            "active_limit": width, "track": op.track.value,
                        }, opportunity_id=oid, now=dispatch_timestamp())
                    if width == 1:
                        settle(op, lambda: self._run_or_resume_opportunity(op, resume=resume))
                    else:
                        active[pool.submit(self._run_isolated_opportunity, op, resume)] = op
                if active:
                    done, _ = wait(active, return_when=FIRST_COMPLETED)
                    for future in sorted(
                        done, key=lambda work: scheduled[active[work].opportunity_id],
                    ):
                        settle(active.pop(future), future.result)
                elif not to_start:
                    if self.cancel_token.cancelled and queued:
                        self.store.log_event(run_id, "batch", "run_cancelled", {
                            "reason": self.cancel_token.reason, "phase": "between_opportunities",
                        }, opportunity_id=queued[0].opportunity_id, now=self.clock())
                    break
        return sorted(results, key=lambda result: scheduled[result.opportunity_id]), errors

    @staticmethod
    def _opportunity_queue_key(opportunity: Opportunity) -> tuple[bool, str]:
        deadline = (util.parse_date(opportunity.window_deadline)
                    if opportunity.window_status in PROCUREMENT_DEADLINE_WINDOWS else None)
        return deadline is None, deadline.isoformat() if deadline else ""

    def _run_or_resume_opportunity(
        self, opportunity: Opportunity, *, resume: bool,
    ) -> OpportunityRunResult:
        run_id, oid = opportunity.run_id, opportunity.opportunity_id
        if resume and opportunity.research_status is ResearchStatus.FROZEN:
            existing = self.store.get_score(oid, run_id)
            checkpoint = self.store.get_last_checkpoint(run_id, oid)
            reason = (checkpoint or {}).get("state", {}).get("stop_reason")
            resume_first_probes = False
            if reason in _Q_SWEEP_STOPS and full_q_coverage(self.config, opportunity):
                run = self.store.get_run(run_id)
                entity = self.store.get_entity(opportunity.entity_id, run_id)
                resume_first_probes = self._q_coverage_pending(
                    run, opportunity, entity, self.store.list_claims(oid, run_id),
                )
            if (existing is not None and not resume_first_probes
                    and reason not in (RC.S_CANCELLED, RC.S_CUTOFF_REACHED)):
                return OpportunityRunResult(
                    opportunity_id=oid, research_status="frozen",
                    stop_reason="S_RESUME_SKIPPED", score=existing,
                )
        return self.run_opportunity(oid, resume=resume)

    def _run_isolated_opportunity(
        self, opportunity: Opportunity, resume: bool,
    ) -> OpportunityRunResult:
        fork = getattr(self.planner, "fork_for_opportunity", None)
        planner = fork() if callable(fork) else self.planner
        try:
            with Store(self.store.path) as peer:
                peer.event_bus = self.store.event_bus
                worker = ResearchRunner(
                    config=self.config, store=peer, registry=self.registry, planner=planner,
                    clock=self.clock, max_rounds=self.max_rounds, max_workers=self.max_workers,
                    cancel_token=self.cancel_token, read_ranking=self.read_ranking,
                    academic_engine=self.academic_engine, scheduling=self.scheduling,
                    low_yield_routing=self.low_yield_routing,
                )
                worker._batch_started_at = self._batch_started_at
                worker._circuit_sources = self._circuit_sources
                worker._source_failures = self._source_failures
                worker._circuit_lock = self._circuit_lock
                return worker._run_or_resume_opportunity(opportunity, resume=resume)
        finally:
            close = getattr(planner, "close", None)
            if planner is not self.planner and callable(close):
                close()

    def _new_batch_children(
        self, run_id: str, opportunity: Opportunity, scheduled: Mapping[str, int],
    ) -> list[Opportunity]:
        if opportunity.track is not Track.INDUSTRY:
            return []
        owners = {opportunity.opportunity_id}
        if opportunity.opportunity_type in {"project_research", "procurement_lot"}:
            owners.add(opportunity.parent_opportunity_id)
        types = {"site_research", "project_research", "procurement_lot"}
        return [child for child in self.store.list_opportunities(run_id, track="industry")
                if child.parent_opportunity_id in owners and child.opportunity_type in types
                and child.opportunity_id not in scheduled]

    def _reserve_first_probes(self, run_id: str, opportunities: Sequence[Opportunity]) -> None:
        reserve = getattr(self.registry, "reserve_first_requests", None)
        if not (opportunities and self.scheduling and self.scheduling.reserve_first_probes
                and callable(reserve)):
            return
        run = self.store.get_run(run_id)
        candidates = {}
        for opportunity in opportunities:
            oid = opportunity.opportunity_id
            if not full_q_coverage(self.config, opportunity):
                continue
            entity = self.store.get_entity(opportunity.entity_id, run_id)
            tasks = self.store.list_tasks(oid, run_id)
            claims = self.store.list_claims(oid, run_id)
            options = self._q_first_options(run, opportunity, entity, tasks, claims)
            candidates[oid] = [card_id for card_id, sources in options.items() if sources]
        reserve(run_id, candidates)

    # ------------------------------------------------------------------ #
    # one opportunity
    # ------------------------------------------------------------------ #
    def _run_lot_followup(self, run: Run, opportunity: Opportunity, entity: Entity, claims: Sequence[Claim], *,
                          now: str, errors: list[str]) -> None:
        if (getattr(self.registry, "offline_only", False) or not self.config.policy.permitted("public_search")
                or self.cancel_token.cancelled):
            return
        origin = self.store.find_document(opportunity.origin_document_id or "")
        if origin is None or origin.source_id not in {"S34", "S35", "S37", "S42"}:
            return
        if not any(cl.document_id == origin.document_id and cl.status is ClaimStatus.ACCEPTED
                   and cl.fact_class == "willingness.procurement_event" for cl in claims):
            return
        routes = [(origin.source_id, "成交 更正 续采 验收")]
        if origin.source_id == "S42":
            routes.append(("S29", "成交 预算 技术规格 接口"))
        else:
            routes.extend((("S29", "交付验收 履约验收 验收报告"),
                           ("S29", "计量检定 校准证书 校验记录"),
                           ("S29", "联动调试 运行台账 试运行报告")))
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if budget.requests_remaining <= 0:
            return
        searches = []
        for source, query in routes:
            if source not in self.config.sources:
                continue
            key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                                   "lot": origin.document_id, "source": source, "query": query})
            task = self.store.find_task_by_key(run.run_id, key)
            if task is None:
                if self.enforcer.budget(run.run_id, opportunity.opportunity_id).cards_remaining <= 0:
                    continue
                task = QueryTask(
                    task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id, "LOT_TRACE", source, query),
                    run_id=run.run_id, opportunity_id=opportunity.opportunity_id, card_id="Q15", tool="search_records",
                    target_gap="核对同标包结果、续采、实际验收、计量或运行原件", sources=(source,),
                    params={"query": query, "max_results": 10, "lot_origin_document_id": origin.document_id},
                    idempotency_key=key, query_version=1, status=TaskStatus.QUEUED, created_at=now, updated_at=now,
                )
                self.store.add_task(task)
                self._record_card_once(run.run_id, opportunity.opportunity_id, card_id=task.card_id)
                self.store.log_event(run.run_id, "planning", EventType.PROCUREMENT_FOLLOWUP_PLANNED, {
                    "task_id": task.task_id, "buyer": opportunity.buyer, "project_ref": opportunity.project_ref,
                    "source": source, "query": query, "document_id": origin.document_id,
                }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
            searches.append(task)
        if not searches:
            return
        self._set_stage(opportunity, "executing", now=now)
        executions = self._execute_tasks([t for t in searches if t.status is TaskStatus.QUEUED],
                                         run, opportunity, entity, 0, now=now, errors=errors)
        for result in executions:
            self._persist_execution(result, (), run, opportunity, 0, now=now)
        task_ids = {task.task_id for task in searches}
        observations = [obs for obs in self.store.list_observations(run.run_id, opportunity.opportunity_id)
                        if obs.task_id in task_ids]
        queued_reads = [task for task in self.store.list_tasks(opportunity.opportunity_id, run.run_id)
                        if task.status is TaskStatus.QUEUED and task.params.get("lot_search_task_id") in task_ids]
        reads = self._auto_read_tasks([SimpleNamespace(observation=obs, documents=()) for obs in observations],
                                      run, opportunity, entity, now=now)
        self._set_stage(opportunity, "verifying", now=now)
        self._run_linked_reads([*queued_reads, *reads], run, opportunity, entity, 0, now=now, errors=errors)
        # Successor results go to their own opportunity under the same verified buyer.
        if origin.source_id == "S42" and opportunity.parent_opportunity_id:
            owner = self.store.get_opportunity(opportunity.parent_opportunity_id, run.run_id)
            self._bind_procurement_lots(run, owner, entity, now=now, discovered_from=opportunity)

    def _run_budget_project(self, run: Run, opportunity: Opportunity, entity: Entity, *,
                            now: str, errors: list[str], resume: bool) -> OpportunityRunResult:
        from ..tools.project_scope import project_scope

        if resume:
            self.store.reset_failed_tasks(run.run_id, opportunity.opportunity_id)
        if self.cancel_token.cancelled:
            return self._freeze(run, opportunity, entity, stop_reason=RC.S_CANCELLED, rounds=0, errors=errors)
        origin_id = opportunity.origin_document_id
        scope = project_scope(self.store, self.config, run, opportunity, entity, origin_id, opportunity.title)
        if scope is None:
            return self._freeze(run, opportunity, entity, stop_reason=RC.S_ACCESS_BLOCKED, rounds=0, errors=errors)
        if not self.enforcer.budget(run.run_id, opportunity.opportunity_id).rounds_used:
            self.enforcer.record_round(run.run_id, opportunity.opportunity_id)
        self._set_stage(opportunity, "planning", now=now)
        scoped = scope["kind"] in {"permit", "declared", "environmental_approval"}
        if scoped:
            self._set_stage(opportunity, "executing", now=now)
            for step in range(min(self.max_rounds, 2)):
                claims = self._verify_conflicts(opportunity, run.run_id, now=now)
                score = self._evaluate(opportunity, claims, self._documents(run.run_id), cutoff=run.cutoff_date)
                self._build_gaps(opportunity, score, claims, run.run_id, now=now)
                if self._has_ban(claims) or self.cancel_token.cancelled:
                    break
                attempted = self._run_evidence_followups(run, opportunity, entity, step, now=now, errors=errors)
                if attempted and self.enforcer.budget(run.run_id, opportunity.opportunity_id).rounds_used <= step:
                    self.enforcer.record_round(run.run_id, opportunity.opportunity_id)
        else:
            self._queue_project_trace(run, opportunity, entity, origin_id, opportunity.title, now=now)
            if scope.get("subject_relation_quote") and "S42" in self.config.sources:
                self._queue_project_trace(run, opportunity, entity, origin_id, opportunity.title, now=now, source="S42")
            self._set_stage(opportunity, "executing", now=now)
            executions = self._execute_ready_tasks(run, opportunity, entity, 0, now=now, errors=errors)
            # Persist search observations first so a resumed project can still read their originals.
            for result in executions:
                self._persist_execution(result, (), run, opportunity, 0, now=now)
            if resume:
                current_ids = {result.observation.task_id for result in executions}
                observations = self.store.list_observations(run.run_id, opportunity.opportunity_id)
                executions.extend(SimpleNamespace(observation=obs, documents=()) for obs in observations
                                  if obs.tool == "search_records" and obs.task_id not in current_ids)
            reads = self._auto_read_tasks(executions, run, opportunity, entity, now=now)
            self._set_stage(opportunity, "verifying", now=now)
            self._run_linked_reads(reads, run, opportunity, entity, 0, now=now, errors=errors)
        self._set_stage(opportunity, "verifying", now=now)
        ids = dict.fromkeys(document_id for obs in self.store.list_observations(run.run_id, opportunity.opportunity_id)
                            if obs.tool == "read_document" for document_id in obs.document_ids)
        current = [doc for doc_id in ids if (doc := self.store.find_document(doc_id)) is not None]
        linked = self._linked_read_tasks(run, opportunity, now=now, documents=current)
        self._run_linked_reads(linked, run, opportunity, entity, 0, now=now, errors=errors)
        self._bind_procurement_lots(run, opportunity, entity, now=now)
        claims = self._verify_conflicts(opportunity, run.run_id, now=now)
        self._update_window(opportunity, claims, now=now, cutoff=run.cutoff_date)
        if self.cancel_token.cancelled:
            reason = RC.S_CANCELLED
        elif self.scheduling and self._deadline_reached(run, self.clock()):
            reason = RC.S_CUTOFF_REACHED
        else:
            reason = RC.S_REVIEWABLE
        rounds = self.enforcer.budget(run.run_id, opportunity.opportunity_id).rounds_used
        return self._freeze(run, opportunity, entity, stop_reason=reason, rounds=rounds, errors=errors)

    def run_opportunity(self, opportunity_id: str, *, resume: bool = False) -> OpportunityRunResult:
        opportunity = self.store.get_opportunity(opportunity_id)
        run_id = opportunity.run_id
        run = self.store.get_run(run_id)
        entity = self.store.get_entity(opportunity.entity_id, run_id)
        now = self.clock()
        errors: list[str] = []
        use_graph = self.academic_engine == "langgraph" and opportunity.track is Track.ACADEMIC
        self._install_model_budget_hook(run_id, opportunity_id)
        if resume and not self.cancel_token.cancelled:
            tool_work = self.store.recover_tool_work(run_id, opportunity_id, now=now)
            if tool_work:
                self.store.log_event(
                    run_id, "attribution", EventType.RESUME_RECOVERY, {"tool_work": tool_work},
                    opportunity_id=opportunity_id, now=now,
                )
        if use_graph or (resume and self.scheduling is not None):
            from .langgraph_flow import check_unconfirmed_requests
            check_unconfirmed_requests(
                self.store, run_id, opportunity_id, transport_only=not use_graph,
            )

        if opportunity.opportunity_type == "procurement_lot":
            claims = self.store.list_claims(opportunity_id, run_id)
            self._update_window(opportunity, claims, now=now, cutoff=run.cutoff_date)
            if resume and not self.cancel_token.cancelled:
                self.store.reset_failed_tasks(run_id, opportunity_id)
            self._run_lot_followup(run, opportunity, entity, claims, now=now, errors=errors)
            claims = self.store.list_claims(opportunity_id, run_id)
            reads = self._linked_read_tasks(run, opportunity, now=now, lot_claims=claims)
            if reads and not self.cancel_token.cancelled:
                self._run_linked_reads(reads, run, opportunity, entity, 0, now=now, errors=errors)
            self._verify_retained_lot_dossier(run, opportunity, entity, now=now)
            claims = self._verify_conflicts(opportunity, run_id, now=now)
            self._update_window(opportunity, claims, now=now, cutoff=run.cutoff_date)
            if opportunity.window_status.terminal_for_new_purchase:
                reason = RC.S_WINDOW_CLOSED
            elif opportunity.window_status is WindowStatus.CLOSED_PENDING_RESULT:
                reason = RC.S_WINDOW_DEADLINE
            elif self.cancel_token.cancelled:
                reason = RC.S_CANCELLED
            elif self.scheduling and self._deadline_reached(run, self.clock()):
                reason = RC.S_CUTOFF_REACHED
            else:
                reason = RC.S_REVIEWABLE
            return self._freeze(run, opportunity, entity, stop_reason=reason, rounds=0, errors=errors)

        if opportunity.opportunity_type == "project_research":
            return self._run_budget_project(run, opportunity, entity, now=now, errors=errors, resume=resume)

        checkpoint = self.store.get_last_checkpoint(run_id, opportunity_id) if resume else None
        state = checkpoint.get("state", {}) if checkpoint else {}
        # A task checkpoint records the in-progress round. A round boundary
        # already records the next round. Both use a zero-based resume cursor.
        round_index = int(state.get("round_index", state.get("rounds", 0)))
        stop_reason = str(state.get("stop_reason", "")) if state else ""
        if (resume and stop_reason in (RC.S_CANCELLED, RC.S_CUTOFF_REACHED)
                and not self.cancel_token.cancelled):
            # Older native runs advanced the cursor even when the round was cancelled.
            if not use_graph and round_index:
                boundary = self.store.get_checkpoint(
                    run_id, util.make_id("CP", run_id, opportunity_id, round_index),
                )
                if (boundary or {}).get("state", {}).get("stop_reason") == RC.S_CANCELLED:
                    round_index -= 1
            if not use_graph:
                round_index = min(round_index, self.max_rounds - 1)
            stop_reason = ""
        self._stale_rounds = int(state.get("stale_rounds", 0) or 0)
        followup_id: str | None = None
        recovery_stop = False

        if use_graph and not resume and opportunity.research_status not in (
            ResearchStatus.QUEUED, ResearchStatus.CLARIFY_PENDING,
        ):
            raise McaError("该 LangGraph 对象已启动，请使用 --resume 续跑。")

        if resume:
            retried = self.store.reset_failed_tasks(run_id, opportunity_id)
            try:
                recovered = self._recover_pending_observations(run, opportunity, entity,
                                                               now=self.clock(), round_index=round_index)
            except ModelBudgetExceeded:
                recovered = 0
                stop_reason = RC.S_BUDGET
                recovery_stop = True
            except RunCancelled:
                recovered = 0
                stop_reason = RC.S_CANCELLED
                recovery_stop = True
            if retried or recovered:
                self.store.log_event(run_id, "attribution", "resume_recovery", {
                    "retried_failed_tasks": retried,
                    "recovered_observations": recovered,
                }, opportunity_id=opportunity_id, now=self.clock())
            self.enforcer.record_round(run_id, opportunity_id)
            self._discover_site_opportunities(run, opportunity, entity, now=now)
            self._discover_budget_projects(run, opportunity, entity, now=now)
            self._bind_procurement_lots(run, opportunity, entity, now=now)
        else:
            opportunity.research_status = ResearchStatus.RUNNING
            opportunity.updated_at = now
            self.store.update_opportunity(opportunity)
            self._set_stage(opportunity, "attribution", now=now)
            self.enforcer.record_round(run_id, opportunity_id)

        if self.cancel_token.cancelled:
            self.store.log_event(run_id, "attribution", "run_cancelled", {
                "reason": self.cancel_token.reason, "phase": "before_opportunity",
            }, opportunity_id=opportunity_id, now=now)
        self.store.log_event(run_id, "attribution", "opportunity_start", {
            "track": opportunity.track.value,
            "execution_unit": opportunity.execution_unit,
            "round_index": round_index,
            "resume": resume,
        }, opportunity_id=opportunity_id, now=now)

        prior_claims = self.store.list_claims(opportunity_id, run_id)
        if prior_claims:
            followup = self._update_window(opportunity, prior_claims, now=now, cutoff=run.cutoff_date)
            if followup is not None:
                followup_id = followup.opportunity_id
        if use_graph and (recovery_stop or (
            checkpoint and checkpoint.get("stage") == "freezing" and stop_reason
        )):
            rounds = round_index
        elif use_graph:
            from .langgraph_flow import run_academic_graph
            rounds, stop_reason = run_academic_graph(
                self, run, opportunity, entity, prior_claims, errors,
                round_index=round_index, stop_reason=stop_reason, resume=resume,
            )
        else:
            rounds = round_index
            while not stop_reason and rounds < self.max_rounds:
                stop_reason = self._check_round(run, opportunity, prior_claims)
                if stop_reason:
                    break
                if rounds > 0:
                    self.enforcer.record_round(run_id, opportunity_id)
                try:
                    stop_reason = self._round(
                        run, opportunity, entity, rounds, now=self.clock(), errors=errors,
                    )
                except RunCancelled:
                    stop_reason = RC.S_CANCELLED
                    errors.append(f"cancelled: {self.cancel_token.reason}")
                except ModelBudgetExceeded:
                    stop_reason = RC.S_BUDGET
                if stop_reason in (RC.S_CANCELLED, RC.S_CUTOFF_REACHED):
                    break
                rounds += 1
                self._save_round_boundary(run, opportunity, rounds, stop_reason)
        stop_reason = stop_reason or RC.S_MAX_ROUNDS
        recover_first = stop_reason == RC.S_BUDGET and self._q_coverage_pending(
            run, opportunity, entity, self.store.list_claims(opportunity_id, run_id),
        )
        if ((stop_reason in _Q_SWEEP_STOPS or recover_first)
                and full_q_coverage(self.config, opportunity)
                and not getattr(self.registry, "offline_only", False)):
            try:
                rounds, stop_reason = self._continue_gap_routes(
                    run, opportunity, entity, rounds, stop_reason, errors,
                )
            except RunCancelled:
                stop_reason = RC.S_CANCELLED
            except ModelBudgetExceeded:
                stop_reason = RC.S_BUDGET
        if not followup_id:
            try:
                followup_id = getattr(opportunity, "_followup_opportunity_id", None)
            except Exception:
                followup_id = None

        result = self._freeze(run, opportunity, entity, stop_reason=stop_reason,
                              rounds=rounds, errors=errors)
        result.followup_opportunity_id = followup_id
        return result

    def _check_round(
        self, run: Run, opportunity: Opportunity, prior_claims: Sequence[Claim],
    ) -> str:
        if self.cancel_token.cancelled:
            return RC.S_CANCELLED
        if self._has_ban(prior_claims):
            return RC.S_BAN_STOP
        if opportunity.window_status.terminal_for_new_purchase:
            return RC.S_WINDOW_CLOSED
        if self._procurement_deadline_expired(run, opportunity):
            return RC.S_WINDOW_DEADLINE
        if self._deadline_reached(run, self.clock()):
            return RC.S_CUTOFF_REACHED
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if (getattr(self.planner, "name", "") not in ("", "heuristic")
                and budget.model_calls_used >= self.enforcer.model_calls_per_opportunity
                and not full_q_coverage(self.config, opportunity)):
            return RC.S_BUDGET
        return ""

    def _unavailable_search_sources(self, run: Run, opportunity_id: str) -> set[str]:
        sources = run.tool_capability_snapshot.get("runtime", {}).get("sources", {})
        _, refused = self.store.external_request_activity(run.run_id, opportunity_id)
        return unavailable_search_sources(refused, sources)

    def _route_original_text(self, document_id: str) -> str:
        try:
            return self.store.get_verified_document_text(document_id)
        except StoreError:
            return ""

    def _route_sent_counts(self, task: QueryTask) -> Counter[str]:
        """Count distinct external starts, including sends with a failed response."""
        requests = {}
        for event in self.store.list_events(
            task.run_id, opportunity_id=task.opportunity_id,
            event_type=EventType.UPSTREAM_REQUEST_STARTED.value,
        ):
            if event.get("task_id") != task.task_id:
                continue
            payload = event["payload"]
            if payload.get("resource") == "external" and payload.get("request_id"):
                source = payload.get("source_id") or (
                    task.sources[0] if len(task.sources) == 1 else ""
                )
                requests[payload["request_id"]] = source
        return Counter(source for source in requests.values() if source)

    def _continue_gap_routes(
        self, run: Run, opportunity: Opportunity, entity: Entity, rounds: int,
        stop_reason: str, errors: list[str],
    ) -> tuple[int, str]:
        """Finish incomplete first probes and actionable gaps under the original budgets."""
        run_id, oid = run.run_id, opportunity.opportunity_id
        next_index = max(rounds, self.max_rounds)
        while True:
            claims = self.store.list_claims(oid, run_id)
            if reason := self._check_round(run, opportunity, claims):
                return rounds, reason
            now = self.clock()
            observations = self.store.list_observations(run_id, oid)
            tasks = self.store.list_tasks(oid, run_id)
            budget = self.enforcer.budget(run_id, oid)
            gaps = self.store.list_gaps(oid, run_id, status="open")
            options = self._q_first_options(run, opportunity, entity, tasks, claims, observations)
            first_task = self._queue_q_first_probe(
                run, opportunity, entity, tasks, options, now=now,
            ) if budget.requests_remaining else None
            if first_task is None and (stop_reason in (*_BUSINESS_STOPS, RC.S_BUDGET) or not gaps):
                if stop_reason in (*_BUSINESS_STOPS, RC.S_BUDGET):
                    return rounds, stop_reason
                if options:
                    return rounds, (RC.S_NO_VIABLE_EVIDENCE_ROUTE if budget.requests_remaining
                                    else RC.S_BUDGET)
                return rounds, RC.S_REVIEWABLE
            pending_rounds = {
                t.params["evidence_followup"]["round_index"] for t in tasks
                if t.status is TaskStatus.QUEUED
                and "round_index" in (t.params.get("evidence_followup") or {})
            }
            if pending_rounds:
                index = min(pending_rounds)
            else:
                index = max(next_index, 1 + max(
                    (int((t.params.get("evidence_followup") or {}).get("round_index", -1))
                     for t in tasks), default=-1,
                ))
            continued_searches = {t.task_id for t in tasks if t.params.get("gap_source_followup")
                or (t.params.get("academic_discovery") or {}).get("kind") == "team_campus"
            }
            queued = next((t for t in tasks if t.status is TaskStatus.QUEUED and (
                t.task_id in continued_searches
                or t.params.get("evidence_followup_search_task_id") in continued_searches
            )), None)
            if first_task is not None:
                self._execute_gap_search(run, opportunity, entity, first_task, index, now=now,
                                         errors=errors)
                attempted = True
            else:
                attempted = self._run_evidence_followups(
                    run, opportunity, entity, index, now=now, errors=errors, open_gaps_only=True,
                    allow_new=not pending_rounds,
                )
            if not attempted:
                task = queued or self._queue_campus_team(
                    run, opportunity, entity, observations, tasks, gaps, now=now,
                )
                if task is None:
                    task = self._queue_gap_source(
                        run, opportunity, entity, observations, tasks, gaps, now=now,
                    )
                if task:
                    self._execute_gap_search(run, opportunity, entity, task, index, now=now,
                                             errors=errors)
                    attempted = True
            new_tasks = self.store.list_tasks(oid, run_id)
            if not attempted and len(new_tasks) == len(tasks):
                reason = (RC.S_BUDGET if not budget.requests_remaining
                          else RC.S_NO_VIABLE_EVIDENCE_ROUTE)
                self.store.log_event(run_id, "gap_check", EventType.GAP_CONTINUATION, {
                    "after_planning_stop": stop_reason, "reason": reason,
                    "gap_ids": [gap.gap_id for gap in gaps],
                    "requests_remaining": budget.requests_remaining,
                }, opportunity_id=oid, now=now)
                return rounds, reason
            if self.cancel_token.cancelled:
                return rounds, RC.S_CANCELLED
            if ([(t.task_id, t.status) for t in new_tasks] == [(t.task_id, t.status) for t in tasks]
                    and self.store.count_observations(run_id, oid) == len(observations)
                    and self.enforcer.budget(run_id, oid) == budget):
                return rounds, RC.S_NO_VIABLE_EVIDENCE_ROUTE
            next_index = max(next_index, index + 1)
            claims = self._verify_conflicts(opportunity, run_id, now=now)
            self._discover_site_opportunities(run, opportunity, entity, now=now)
            self._discover_budget_projects(run, opportunity, entity, now=now)
            self._bind_procurement_lots(run, opportunity, entity, now=now)
            followup = self._update_window(opportunity, claims, now=now, cutoff=run.cutoff_date)
            if followup:
                setattr(opportunity, "_followup_opportunity_id", followup.opportunity_id)
            score = self._evaluate(
                opportunity, claims, self._documents(run_id), cutoff=run.cutoff_date,
            )
            self._build_gaps(opportunity, score, claims, run_id, now=now)
            remaining = self.enforcer.budget(run_id, oid)
            prior_task_ids = {task.task_id for task in tasks}
            self.store.log_event(run_id, "gap_check", EventType.GAP_CONTINUATION, {
                "after_planning_stop": stop_reason, "task_ids": [
                    task.task_id for task in new_tasks if task.task_id not in prior_task_ids
                ],
                "requests_used": remaining.requests_used - budget.requests_used,
                "requests_remaining": remaining.requests_remaining,
            }, opportunity_id=oid, now=now)
            workflow = score.business_workflow if score else None
            if workflow and workflow.stopped:
                if opportunity.track == Track.ACADEMIC:
                    stop_reason = RC.S_ACADEMIC_INTENT_STOPPED
                else:
                    stop_reason = (RC.S_INDUSTRY_SCOPE_EXCLUDED
                                   if workflow.association.status == "stopped"
                                   else RC.S_INDUSTRY_INTENT_STOPPED)
            if reason := self._check_round(run, opportunity, claims):
                return rounds, reason

    def _queue_q_first_probe(
        self, run: Run, opportunity: Opportunity, entity: Entity, tasks: Sequence[QueryTask],
        options: Mapping[str, tuple[str, ...]], *, now: str, retries_only: bool = False,
    ) -> QueryTask | None:
        task = next(self._q_first_probe_tasks(run, opportunity, entity, tasks, options,
                                             now=now, retries_only=retries_only), None)
        if task is not None and not any(existing.task_id == task.task_id for existing in tasks):
            self.store.add_tasks((task,), count_first_cards=True)
        return task

    def _q_first_probe_tasks(
        self, run: Run, opportunity: Opportunity, entity: Entity, tasks: Sequence[QueryTask],
        options: Mapping[str, tuple[str, ...]], *, now: str, retries_only: bool = False,
    ) -> Iterator[QueryTask]:
        """Find one admissible first request per card without consuming a request or card quota."""
        ready_by_card = {
            task.card_id: task for task in reversed(tasks)
            if task.status is TaskStatus.QUEUED and "q_coverage_rank" in task.params
            and task.tool.startswith("search_") and not task.depends_on
        }
        issued = {task.card_id for task in tasks if task.tool.startswith("search_")}
        task_ids = {task.task_id for task in tasks}
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        plan_search = getattr(self.registry, "_plan", None)
        context = PlanningContext(
            run=run, opportunity=opportunity, entity=entity, stage="gap_check", round_index=0,
        )
        planner = HeuristicPlanner(self.config)
        attempts = attempts_by_card(tasks)
        for rank, card in enumerate(coverage_cards(self.config, opportunity.track)):
            card_id = card.card_id
            sources = options.get(card_id)
            if not sources or (retries_only and card_id not in issued):
                continue
            if card_id in ready_by_card:
                if not retries_only:
                    yield ready_by_card[card_id]
                continue
            if not callable(plan_search) or (
                card_id not in attempts and not budget.cards_remaining
            ):
                continue
            proposal = planner.search_for_card(card, context)
            if proposal is None:
                continue
            for source in sources:
                tool = self.registry.resolve_tool(card_id, (source,))
                action = replace(
                    proposal, tool=tool, params={**proposal.params, "sources": [source]},
                )
                if self.enforcer.check_action(
                    action, stage="gap_check", opportunity=opportunity, run_id=run.run_id,
                    card_attempts=attempts, reserved_followup=True,
                ):
                    continue
                key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                                       "first_q_card": card_id, "source": source})
                task_id = util.make_id("QT", key)
                if task_id in task_ids:
                    continue
                sanitized = self._sanitize_query(
                    dict(action.params), action, run, opportunity, entity, card_id, now=now,
                )
                if sanitized is None:
                    continue
                action = replace(action, params=sanitized)
                task = QueryTask(
                    task_id=task_id, run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
                    card_id=card_id, target_gap=card.target_gap, tool=tool, sources=(source,),
                    idempotency_key=key, created_at=now, updated_at=now,
                    params={**action.params, "q_first_source": source, "q_coverage_rank": rank},
                )
                try:
                    plan = plan_search(task, opportunity, entity)
                except McaError:
                    continue
                if [sid for sid, _ in plan.calls] != [source]:
                    continue
                yield task
                break

    def _queue_gap_source(
        self, run: Run, opportunity: Opportunity, entity: Entity,
        observations: Sequence[ToolObservation], tasks: Sequence[QueryTask], gaps: Sequence[Gap],
        *, now: str,
    ) -> QueryTask | None:
        """Use an untried registered search source for an open, actionable card."""
        if not self.config.policy.permitted("public_search"):
            return None
        plan_search = getattr(self.registry, "_plan", None)
        if not callable(plan_search):
            return None
        run_id, oid = run.run_id, opportunity.opportunity_id
        budget = self.enforcer.budget(run_id, oid)
        claims = self.store.list_claims(oid, run_id)
        if self._q_spare_requests(run, opportunity, entity, claims) < 2:
            return None
        by_task = {task.task_id: task for task in tasks if task.tool.startswith("search_")}
        tried = {(by_task[obs.task_id].card_id, source) for obs in observations
                 if obs.task_id in by_task for source in obs.per_source}
        tried.update((task.card_id, source) for task in by_task.values()
                     if task.params.get("gap_source_followup") for source in task.sources)
        unavailable = self._unavailable_search_sources(run, oid)
        runtime = run.tool_capability_snapshot.get("runtime", {}).get("sources", {})
        counts = attempts_by_card(tasks)
        context = build_planning_context(
            run=run, opportunity=opportunity, entity=entity, stage="gap_check",
            round_index=self.max_rounds, gaps=gaps, claims=claims, documents=(),
            observations=observations, tasks=tasks, config=self.config,
            cards_remaining=budget.cards_remaining, rounds_remaining=0,
            requests_remaining=budget.requests_remaining, requests_used=budget.requests_used,
            model_calls_used=budget.model_calls_used,
        )
        heuristic = HeuristicPlanner(self.config)
        paper_connectors = academic_connectors(self.config)
        company_entities = {"issuer", "company", "legal_entity", "subsidiary"}
        company_scope = company_entities | {"execution_unit", "security"}
        has_accepted_identity = any(
            c.status is ClaimStatus.ACCEPTED and c.judgment_key == "DIR-IDENTITY"
            for c in claims
        )
        covered_dims = {
            c.dimension for c in claims
            if c.status is ClaimStatus.ACCEPTED and c.support is Support.SUPPORT
            and c.validated_anchor is not None
        }
        ordered_gaps = sorted(
            gaps,
            key=lambda item: (
                0 if (item.dimension is not None and item.dimension not in covered_dims) else 1,
                -item.priority,
            ),
        )
        # Reward sources by real information gain (accepted claims + full-text docs),
        # not HTTP ok, so zero-yield sources yield priority automatically.
        bandit = SourceBandit()
        doc_claims: dict[str, int] = {}
        for claim in claims:
            if claim.status is ClaimStatus.ACCEPTED and claim.document_id:
                doc_claims[claim.document_id] = doc_claims.get(claim.document_id, 0) + 1
        for obs in observations:
            if obs.task_id not in by_task:
                continue
            gain = 0.0
            for doc_id in obs.document_ids:
                gain += 0.5 if doc_claims.get(doc_id) else 0.15
                gain += 0.5 * min(1, doc_claims.get(doc_id, 0))
            if obs.status is ObsStatus.OK and obs.items and gain == 0.0:
                gain = 0.25
            for sid in obs.per_source:
                bandit.record(sid, "gap", min(1.0, gain))
        for gap in ordered_gaps:
            missing_dim = gap.dimension is not None and gap.dimension not in covered_dims
            dim_weight = 1.0 if missing_dim else 0.5
            for card_id in gap.suggested_cards:
                if (opportunity.track is Track.ACADEMIC and card_id == "Q01"
                        and has_accepted_identity and counts.get("Q01", 0) >= 1):
                    continue
                card = self.config.cards.get(card_id)
                if (not card or coverage_blocker(
                    card, entity, opportunity, self.config, claims=claims,
                )):
                    continue
                proposal = heuristic.search_for_card(card, context)
                if proposal is None:
                    continue
                for source in bandit.rank_sources(card.source_ids, "gap", weight=dim_weight):
                    declaration = self.config.sources.get(source)
                    meta = runtime.get(source, {})
                    if (not declaration or not declaration.enabled_by_default
                            or (card_id, source) in tried or source in unavailable
                            or self._sources_open(run_id, (source,))
                            or meta.get("credential_configured") is False):
                        continue
                    if meta.get("connector", declaration.connector) in {"manual", "offline"}:
                        continue
                    supported_entities = set(declaration.supports.get("entities", ()))
                    if (opportunity.track is Track.ACADEMIC
                            and supported_entities & company_entities
                            and supported_entities <= company_scope):
                        continue
                    tool = ("search_papers" if declaration.connector in paper_connectors
                            else proposal.tool)
                    action = replace(proposal, tool=tool,
                                     params={**proposal.params, "sources": [source]})
                    if self.enforcer.check_action(
                        action, stage="gap_check", opportunity=opportunity, run_id=run_id,
                        card_attempts=counts, reserved_followup=True,
                    ):
                        continue
                    key = util.digest_obj({"run": run_id, "opportunity": oid,
                                           "gap_source_card": card_id, "source": source})
                    sanitized = self._sanitize_query(
                        dict(action.params), action, run, opportunity, entity, card_id, now=now,
                    )
                    if sanitized is None:
                        continue
                    action = replace(action, params=sanitized)
                    task = QueryTask(
                        task_id=util.make_id("QT", key), run_id=run_id, opportunity_id=oid,
                        card_id=card_id, target_gap=gap.description, tool=tool,
                        sources=(source,), idempotency_key=key, created_at=now, updated_at=now,
                        params={**action.params, "gap_source_followup": gap.gap_id},
                    )
                    try:
                        plan = plan_search(task, opportunity, entity)
                    except McaError:
                        continue
                    if [sid for sid, _ in plan.calls] != [source]:
                        continue
                    self.store.add_tasks([task], count_first_cards=True)
                    return task
        return None

    def _execute_gap_search(
        self, run: Run, opportunity: Opportunity, entity: Entity, task: QueryTask,
        index: int, *, now: str, errors: list[str], read: bool = True,
    ) -> ToolObservation | None:
        self._reserve_first_probes(run.run_id, (opportunity,))
        executions = self._execute_tasks([task], run, opportunity, entity, index,
                                         now=now, errors=errors)
        if not executions:
            return None
        settled = self._settle_executions(run, opportunity, entity, executions, index, now=now)
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        remaining = self._q_spare_requests(run, opportunity, entity, claims)
        observation = executions[0].observation
        if settled is not None and read and observation.items and remaining:
            originals = self._auto_read_tasks(
                executions, run, opportunity, entity, now=now, followup_search=task,
                max_reads=remaining,
            )
            if originals:
                self._run_linked_reads(originals, run, opportunity, entity, index,
                                       now=now, errors=errors)
        return observation

    def _save_round_boundary(
        self, run: Run, opportunity: Opportunity, rounds: int, stop_reason: str,
    ) -> None:
        self.store.save_checkpoint(Checkpoint(
            checkpoint_id=util.make_id("CP", run.run_id, opportunity.opportunity_id, rounds),
            run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
            stage=opportunity.stage or "round",
            state={"round_index": rounds, "stop_reason": stop_reason,
                   "stale_rounds": self._stale_rounds},
            created_at=self.clock(),
        ))

    # ------------------------------------------------------------------ #
    # resume recovery
    # ------------------------------------------------------------------ #
    def _ensure_first_round_coverage(self, run_id: str, opportunity: Opportunity,
                                     ctx: PlanningContext, proposals: list[ActionProposal],
                                     *, round_index: int, now: str) -> list[ActionProposal]:
        """Host-enforced first-round baseline: Q01–Q06 (academic) must be attempted.

        The model may propose only papers (or only two cards).  The design requires
        identity, methods, high-throughput, shared instruments, project funding and
        team/student status in the first round.  Merge the deterministic baseline
        instead of silently accepting a narrow model plan.
        """
        if round_index != 0:
            return proposals
        fallback = getattr(self.planner, "fallback", None)
        if fallback is None:
            return proposals
        playbook = self.config.playbooks.get(opportunity.track.value)
        required = list(playbook.first_round) if playbook is not None else []
        if not required:
            return proposals
        available = {c.card_id for c in ctx.available_cards}
        required = [card_id for card_id in required if card_id in available]
        deferred = [card_id for card_id in (playbook.first_round if playbook else [])
                    if card_id not in available]
        if not required:
            return proposals
        existing = {p.card_id for p in proposals if p.card_id}
        missing = [card_id for card_id in required if card_id not in existing]
        if not missing:
            return proposals
        try:
            baseline = fallback.propose_actions(ctx)
        except Exception:
            baseline = []
        by_card = {p.card_id: p for p in baseline
                   if getattr(p, "action", None) is not None
                   and p.card_id in missing}
        added = [by_card[card_id] for card_id in missing if card_id in by_card]
        if not added:
            return proposals
        # Keep the model's required-card proposals and fill the missing cards.
        capacity = max(0, int(ctx.budget.cards_remaining))
        required_proposals = {p.card_id: p for p in added}
        required_proposals.update((p.card_id, p) for p in proposals if p.card_id in required)
        merged = [required_proposals[card_id] for card_id in required if card_id in required_proposals]
        merged.extend(p for p in proposals if p.card_id not in required)
        merged = merged[:capacity] if capacity else merged
        self.store.log_event(run_id, "planning", "plan_coverage_merged", {
            "required": required,
            "deferred_to_followup": deferred,
            "added": [p.card_id for p in added],
            "model_cards": [p.card_id for p in proposals if p.card_id],
        }, opportunity_id=opportunity.opportunity_id, now=now)
        return merged

    def _ensure_deferred_academic_coverage(self, ctx: PlanningContext, proposals: list[ActionProposal],
                                          *, now: str) -> list[ActionProposal]:
        if (ctx.round_index == 0 or ctx.opportunity.track is not Track.ACADEMIC
                or ctx.entity.identity_status == "ambiguous"
                or any(p.action is ActionName.REQUEST_REVIEW for p in proposals)):
            return proposals
        playbook = self.config.playbooks.get(Track.ACADEMIC.value)
        if playbook is None:
            return proposals
        required = [card for card in ctx.available_cards if card.card_id in playbook.first_round]
        procurement = self._academic_procurement_card(ctx)
        if procurement is not None:
            required.append(procurement)
        if not required:
            return proposals
        proposed = {p.card_id: p for p in reversed(proposals) if p.action is ActionName.SEARCH}
        fallback = getattr(self.planner, "fallback", None)
        if not isinstance(fallback, HeuristicPlanner):
            fallback = HeuristicPlanner(self.config)
        baseline = []
        added = []
        for card in required:
            action = proposed.get(card.card_id)
            if action is None:
                action = fallback.search_for_card(card, ctx)
                if action is None:
                    continue
                if card is procurement:
                    instrument = (ctx.entity.attrs or {}).get("instrument") or "仪器设备"
                    institution = ctx.entity.primary_unit
                    action = replace(action, params={**action.params, "sources": ["S29"],
                                                    "query": f'"{institution}" {instrument} 招标公告'},
                                     decision_summary="采购窗口尚待核实，先沿已知采购单位查仪器设备正式公告。")
                added.append(card.card_id)
            baseline.append(action)
        if added:
            self.store.log_event(ctx.run.run_id, "gap_check", EventType.PLAN_COVERAGE_MERGED, {
                "required": [card.card_id for card in required], "added": added,
                "round_index": ctx.round_index,
            }, opportunity_id=ctx.opportunity.opportunity_id, now=now)
        issued = {action.card_id for action in baseline}
        return baseline + [p for p in proposals if p.action is not ActionName.SEARCH or p.card_id not in issued]

    def _academic_procurement_card(self, ctx: PlanningContext):
        if (ctx.opportunity.track is not Track.ACADEMIC or not ctx.entity.primary_unit
                or ctx.opportunity.window_status is not WindowStatus.UNKNOWN or ctx.opportunity.project_ref
                or ctx.budget.requests_remaining < 2 or getattr(self.registry, "offline_only", False)
                or not ("Q05" in ctx.tried_cards or any(card.card_id == "Q05" for card in ctx.available_cards))):
            return None
        card = next((item for item in ctx.available_cards if item.card_id == "Q14" and "S29" in item.source_ids), None)
        if card and not any(proof["kind"] == "project_procurement" for _, _, _, _, proof, _ in
                            self._evidence_followup_specs(ctx.run, ctx.opportunity, ctx.entity, ctx.observations)):
            return card
        return None

    def _q_first_options(
        self, run: Run, opportunity: Opportunity, entity: Entity, tasks: Sequence[QueryTask],
        claims: Sequence[Claim], observations: Sequence[ToolObservation] | None = None,
    ) -> dict[str, tuple[str, ...]]:
        """Return permitted, untried search lanes for cards with no request receipt yet."""
        if not full_q_coverage(self.config, opportunity):
            return {}
        oid = opportunity.opportunity_id
        if observations is None:
            observations = self.store.list_observations(run.run_id, oid)
        lineage = card_lineage(tasks)
        sent_by_task, refused = self.store.external_request_activity(run.run_id, oid)
        fixture_by_task = self._fixture_request_counts(run.run_id, oid, observations)
        received = sent_by_task.keys() | fixture_by_task.keys()
        completed = {lineage[task_id] for task_id in received if task_id in lineage}
        searches = {task.task_id: task for task in tasks if task.tool.startswith("search_")}
        rejected = {
            (searches[obs.task_id].card_id, source)
            for obs in observations if obs.task_id in searches
            and obs.stop_reason not in {RC.P_BUDGET_EXHAUSTED, RC.P_DUPLICATE_TASK}
            for source, detail in obs.per_source.items()
            if not isinstance(detail, Mapping) or "预算耗尽" not in str(detail.get("error", ""))
        }
        # A pinned replacement has one bounded attempt, even if it returned no per-source details.
        rejected.update((task.card_id, task.sources[0]) for task in searches.values()
                        if task.params.get("q_first_source") and task.sources
                        and task.stop_reason != RC.P_BUDGET_EXHAUSTED
                        and task.status not in {TaskStatus.QUEUED, TaskStatus.RUNNING})
        runtime = run.tool_capability_snapshot.get("runtime", {}).get("sources", {})
        unavailable = unavailable_search_sources(refused, runtime)
        permitted = self.config.policy.permitted("public_search")
        offline = getattr(self.registry, "offline_only", False)
        # These adapters can reach publishers directly when their web provider fails.
        direct = {"institution_directory", "shared_instrument", "regional_projects",
                  "project_trace"}
        options = {}
        for card in coverage_cards(self.config, opportunity.track):
            if card.card_id in completed or coverage_blocker(
                card, entity, opportunity, self.config, claims=claims,
            ):
                continue
            sources = []
            for source_id in card.source_ids if permitted else ():
                source = self.config.sources.get(source_id)
                meta = runtime.get(source_id, {})
                connector = meta.get("connector") or (source.connector if source else "")
                if (source is None or not source.enabled_by_default
                        or (card.card_id, source_id) in rejected
                        or self._sources_open(run.run_id, (source_id,))
                        or (connector == "manual" and not offline)
                        or (source.url and not self.config.policy.domain_allowed(source.url))):
                    continue
                if (not offline and connector not in direct and (
                    source_id in unavailable or meta.get("credential_configured") is False
                )):
                    continue
                sources.append(source_id)
            options[card.card_id] = tuple(sources)
        return options

    def _fixture_request_counts(
        self, run_id: str, opportunity_id: str, observations: Sequence[ToolObservation],
    ) -> dict[str, int]:
        if not getattr(self.registry, "offline_only", False):
            return {}
        requests = self.store.staged_fixture_requests(run_id, opportunity_id)
        for obs in observations:
            count = obs.actual_params.get("fixture_requests")
            if type(count) is int and count > 0:
                requests[obs.task_id] = count
        return requests

    def _q_coverage_pending(self, run: Run, opportunity: Opportunity, entity: Entity,
                            claims: Sequence[Claim]) -> bool:
        if not full_q_coverage(self.config, opportunity):
            return False
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if budget.requests_remaining <= 0:
            return False
        tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        registered = {task.card_id for task in tasks}
        return any(sources and (card_id in registered or budget.cards_remaining)
                   for card_id, sources in self._q_first_options(
                       run, opportunity, entity, tasks, claims,
                   ).items())

    def _q_spare_requests(self, run: Run, opportunity: Opportunity, entity: Entity,
                          claims: Sequence[Claim]) -> int:
        remaining = self.enforcer.budget(run.run_id, opportunity.opportunity_id).requests_remaining
        if not full_q_coverage(self.config, opportunity):
            return remaining
        tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        options = self._q_first_options(run, opportunity, entity, tasks, claims)
        return max(0, remaining - sum(bool(sources) for sources in options.values()))

    @staticmethod
    def _coverage_rewrite_params(
        proposed: Mapping[str, Any], host: Mapping[str, Any],
    ) -> tuple[str, tuple[str, ...]]:
        """Check redundant proposal fields without copying them into a first search."""
        normalizations = []
        if "sources" in proposed:
            sources = proposed["sources"]
            if sources is None or (isinstance(sources, (list, tuple)) and not sources):
                normalizations.append("sources_unspecified")
            elif not isinstance(sources, (list, tuple)) or not all(
                isinstance(source, str) for source in sources
            ):
                return "different_sources", ()
            else:
                expected = list(host.get("sources") or ())
                if sorted(sources) != sorted(expected):
                    return "different_sources", ()
                normalizations.append(
                    "redundant_sources" if list(sources) == expected else "source_order"
                )
        redundant = proposed.keys() - {"query", "sources"}
        for key in redundant:
            if (key not in {"filters", "year", "max_results"}
                    or type(proposed[key]) is not type(host.get(key))
                    or proposed[key] != host.get(key)):
                return "different_search_params", ()
        if redundant:
            normalizations.append("redundant_host_params")
        return "", tuple(normalizations)

    def _q_coverage_actions(
        self, ctx: PlanningContext, proposals: Sequence[ActionProposal], due: Sequence[Card], *,
        template_reason: str = "no_agent_proposal",
    ) -> list[ActionProposal]:
        """Give each due Q card one search before optional investigation on the same round."""
        heuristic = HeuristicPlanner(self.config)
        candidates = {item.card_id: item for item in reversed(proposals)
                      if item.action is ActionName.SEARCH}
        baseline: list[ActionProposal] = []
        profile = build_research_profile(ctx, self.config)
        for card in due:
            action = heuristic.search_for_card(card, ctx)
            if action is None:
                continue
            if (card.card_id == "Q14" and ctx.opportunity.track is Track.ACADEMIC
                    and "S29" in card.source_ids):
                action = replace(action, params={**action.params, "sources": ["S29"]})
            audit = QueryAudit("template", template_reason, ("card_template",))
            candidate = (candidates.get(card.card_id)
                         if template_reason == "no_agent_proposal" else None)
            if candidate:
                params = candidate.params or {}
                query = params.get("query")
                normalizations = ()
                if (card.card_id == "Q02" and ctx.round_index == 0
                        and ctx.entity.track is Track.ACADEMIC):
                    reason = "protected_author_search"
                elif candidate.tool and candidate.tool != action.tool:
                    reason = "different_tool"
                else:
                    reason, normalizations = self._coverage_rewrite_params(params, action.params)
                if not reason and isinstance(query, str) and query == action.params.get("query"):
                    reason = "same_as_template"
                if reason:
                    mode = "template" if reason == "same_as_template" else "template_fallback"
                    audit = QueryAudit(mode, reason, ("card_template",), query_fingerprint(query))
                else:
                    rewritten, audit = validate_query_rewrite(query, ctx, card, profile)
                    if rewritten:
                        action.params["query"] = rewritten
                if normalizations:
                    audit = replace(audit, normalizations=(*normalizations, *audit.normalizations))
                action.decision_summary = public_rewrite_summary(
                    candidate.decision_summary, (query,),
                )
                if not action.decision_summary and audit.reason == "protected_author_search":
                    action.decision_summary = "先沿已知作者和单位定位论文。"
            baseline.append(QueryAction(**vars(action), query_audit=audit))
        others = [item for item in proposals if item.action is not ActionName.SEARCH]
        if not due:
            others += [item for item in proposals if item.action is ActionName.SEARCH
                       and item.card_id in ctx.tried_cards]
        return baseline + others

    def _card_dimensions(self, card_id: str) -> tuple[str, ...]:
        card = self.config.cards.get(card_id)
        if not card:
            return ()
        return tuple(dict.fromkeys(self.config.rubric.judgment_keys[key].dimension for key in card.judgment_keys))

    def _coverage_revisit(
        self, ctx: PlanningContext, proposals: Sequence[ActionProposal], tasks: Sequence[QueryTask],
    ) -> tuple[ActionProposal, dict[str, str | int]] | None:
        """Select one model-proposed alternate route grounded in this opportunity's ledger.

        Args:
            ctx: Current planning context with the revisit-eligible question cards.
            proposals: Ordered planner actions for this wave.
            tasks: Search history used to check route novelty.

        Returns:
            A single-source search and its verified reference, if one qualifies.
        """
        if not ctx.coverage_revisit_cards or any(
                proposal.action is ActionName.REQUEST_REVIEW for proposal in proposals):
            return None
        observations = {obs.task_id: obs for obs in ctx.observations
                        if obs.opportunity_id == ctx.opportunity.opportunity_id}
        names = (ctx.entity.canonical_name, *ctx.entity.aliases, *ctx.opportunity.unit_aliases,
                 ctx.entity.primary_unit, ctx.opportunity.execution_unit)
        subject = [util.norm_for_match(value).casefold() for value in names if value]
        card_attempts = {state["card_id"]: state["attempts"] for state in ctx.card_states}
        for proposal in proposals:
            if (proposal.action is not ActionName.SEARCH
                    or proposal.card_id not in ctx.coverage_revisit_cards
                    or proposal.tool not in {"search_records", "search_papers"}):
                continue
            params = proposal.params or {}
            basis, sources = params.get("revisit_basis"), params.get("sources")
            query = params.get("query")
            if (not isinstance(basis, dict) or not isinstance(query, str)
                    or not isinstance(sources, (list, tuple)) or len(sources) != 1
                    or not isinstance(sources[0], str)):
                continue
            card = self.config.cards[proposal.card_id]
            source = sources[0]
            if source not in coverage_revisit_sources(self.config, card):
                continue
            raw_anchor = basis.get("anchor")
            if not isinstance(raw_anchor, str) or len(raw_anchor) > 160:
                continue
            anchor = util.norm_for_match(raw_anchor).casefold()
            query, _ = sanitize_search_query(
                query, names=(ctx.entity.canonical_name, *ctx.entity.aliases),
                unit=ctx.entity.primary_unit or ctx.opportunity.execution_unit,
            )
            query_key = util.norm_for_match(query).casefold()
            if (not 4 <= len(anchor) <= 120 or not re.search(r"\w", anchor)
                    or anchor not in query_key
                    or any(anchor in value for value in subject)):
                continue
            claim_id = basis.get("claim_id")
            reference: dict[str, str]
            if claim_id:
                claim = next((c for c in ctx.claims if c.claim_id == claim_id
                              and c.status is ClaimStatus.ACCEPTED
                              and c.opportunity_id == ctx.opportunity.opportunity_id
                              and c.entity_id == ctx.entity.entity_id), None)
                if not claim or not any(anchor in util.norm_for_match(citation.quote).casefold()
                                        for citation in claim.citations):
                    continue
                reference = {"claim_id": claim.claim_id, "document_id": claim.document_id}
            else:
                if not (basis.get("observation_id") and basis.get("item_id")):
                    continue
                candidate = observed_candidate(basis, tuple(observations.values()))
                if candidate is None:
                    continue
                observation, item = candidate
                if (not any(task.task_id == observation.task_id and task.card_id == card.card_id
                            for task in tasks)
                        or anchor not in util.norm_for_match(item.title).casefold()):
                    continue
                reference = {"observation_id": observation.observation_id, "item_id": item.item_id}
            repeated = False
            for task in tasks:
                if not task.tool.startswith("search_"):
                    continue
                obs = observations.get(task.task_id)
                if source not in ((obs.per_source if obs else {}) or task.sources):
                    continue
                actual = obs.actual_params if obs else {}
                source_queries = actual.get("source_queries") or {}
                route = (actual.get("discovery_routes") or {}).get(source) or {}
                prior = str(route.get("query") or source_queries.get(source) or actual.get("query")
                            or task.params.get("query") or "")
                prior_key = util.norm_for_match(prior).casefold()
                if query_key == prior_key or (task.card_id == card.card_id and anchor in prior_key):
                    repeated = True
                    break
            if repeated:
                continue
            action = replace(proposal, params={"query": query, "sources": [source]}, depends_on=())
            if self.enforcer.check_action(action, stage=ctx.stage, opportunity=ctx.opportunity,
                                          run_id=ctx.run.run_id, card_attempts=card_attempts):
                continue
            return action, {**reference, "anchor": raw_anchor, "round_index": ctx.round_index}
        return None

    def _evidence_options_with_history(self, run: Run, opportunity: Opportunity,
                                       options: Sequence[EvidenceOption],
                                       claims: Sequence[Claim]) -> Sequence[EvidenceOption]:
        """Use the same observed cost for admission, selection, and continuation."""
        if self.config.thresholds.get("budgets.evidence_history_ranking", False) and any(o.route for o in options):
            history = collect_evidence_history(self.store.list_tasks(opportunity.opportunity_id, run.run_id),
                self.store.list_observations(run.run_id, opportunity.opportunity_id), claims,
                documents=self._documents(run.run_id), config=self.config, cutoff=run.cutoff_date)
            return [replace(option, history=history[option.route]) if option.route in history else option
                    for option in options]
        return options

    def _select_evidence_step(self, run: Run, opportunity: Opportunity, round_index: int,
                              options: Sequence[EvidenceOption], claims: Sequence[Claim],
                              gaps: Sequence[Gap], *, phase: str, max_choices: int, now: str,
                              request_limit: int | None = None, allow_model: bool = True,
                              depth_routes: Mapping[str, RetrievalRoute] | None = None) -> tuple:
        if depth_routes is None:
            options = self._evidence_options_with_history(run, opportunity, options, claims)
        gap = next((item for item in gaps if item.reason_code.endswith(("_ASSOCIATION", "_INTENT", "_NEED"))),
                   gaps[0] if gaps else None)
        if phase == "window":
            gap = next((item for item in gaps if item.reason_code == G_WINDOW_UNKNOWN), gap)
        gap_code = gap.reason_code if gap else ""
        option_gap_codes = business_gaps_by_option(options, gaps) if parallel_workflow_enabled(self.config) else None
        parallel_gaps = {item.reason_code: item for item in gaps if item.reason_code in (option_gap_codes or {}).values()}
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        scope = (run.run_id, opportunity.opportunity_id, round_index, phase)
        accepted = [claim for claim in claims if claim.status is ClaimStatus.ACCEPTED
                    and claim.opportunity_id == opportunity.opportunity_id]
        known_facts = accepted[-8:]
        entity = self.store.get_entity(opportunity.entity_id, run.run_id)
        role = infer_performing_role(accepted, opportunity=opportunity, entity=entity,
            texts={doc_id: self.store.get_document_text(doc_id) or "" for doc_id in
                   {claim.document_id for claim in accepted if claim.support is Support.SUPPORT}})
        chat = getattr(self.planner, "_chat_claims", None)

        attempted_model = False

        def model(payload):
            nonlocal attempted_model
            attempted_model = True
            self._evidence_model_rounds.add(scope)
            payload.update(gap_description=util.public_event_text(gap.description if gap and not parallel_gaps else "", limit=220),
                verified_facts=[{"claim_id": claim.claim_id, "document_id": claim.document_id,
                                 "fact": util.public_event_text(claim.fact, limit=160),
                                 "quote": util.public_event_text(claim.quote, limit=150),
                                 "support": claim.support.value, "anchor": claim.validated_anchor}
                                for claim in known_facts])
            if parallel_gaps:
                payload["parallel_gap_descriptions"] = {
                    code: util.public_event_text(item.description, limit=150) for code, item in parallel_gaps.items()}
            if depth_routes:
                for option in payload["options"]:
                    route = depth_routes[option["option_id"]]
                    option["retrieval_depth"] = route.mode
                    if route.dependency_document_id:
                        option["basis_document_id"] = route.dependency_document_id
            review = research_review(gaps, claims, self._documents(run.run_id),
                self.store.list_tasks(opportunity.opportunity_id, run.run_id),
                self.store.list_observations(run.run_id, opportunity.opportunity_id))
            if review:
                payload["research_review"] = review[:2]
            return self._auxiliary_model_call(run, opportunity, "evidence_decision", chat,
                "依据当前缺口和已核原文从给定选项选择最能推进判断的动作。执行角色提示和排序供参考。只输出指定 JSON。"
                "写可公开核对的依据和可检验的条件，区分查找目标与已核事实。"
                "比较选项能否区分不同的执行方、阶段或用途，优先选能取得判别字段的独立原件。"
                "零命中、访问失败和原件未披露仅记录为待核，反证必须有直接原文。",
                json.dumps(payload, ensure_ascii=False), now=now)

        use_model = (allow_model and callable(chat) and scope not in self._evidence_model_rounds
                     and any(option.estimated_requests > 0 for option in options)
                     and budget.model_calls_used + 2 < self.enforcer.model_calls_per_opportunity)
        weights = {gap.dimension.value: self.config.rubric.weight(opportunity.track.value, gap.dimension.value)
                   for gap in gaps if gap.reason_code == "G_MISSING_DIMENSION" and gap.dimension is not None}
        kwargs = {"gap_code": gap_code, "role": role, "requests_remaining": budget.requests_remaining,
                  "max_choices": max_choices, "missing_weights": weights, "option_gap_codes": option_gap_codes}
        if request_limit is not None:
            kwargs["requests_remaining"] = min(budget.requests_remaining, request_limit)
        originals = (comparison_evidence(options, claims, self._documents(run.run_id), opportunity, run.cutoff_date)
                     if use_model and len(options) > 1 else None)
        try:
            decision = choose_evidence_next(options, **kwargs, model=model if use_model else None,
                                            compared_evidence=originals,
                                            known_evidence_ids=[claim.claim_id for claim in known_facts])
        except ModelBudgetExceeded:
            decision = choose_evidence_next(options, **kwargs)
        if attempted_model and decision.method == "rule":
            self.store.log_event(run.run_id, "gap_check", EventType.LLM_FALLBACK, {
                "kind": "evidence_decision", "impact": "rules_decision",
            }, opportunity_id=opportunity.opportunity_id, now=self.clock())
        if not decision.option_ids:
            return (), {}
        choice_map = {option.option_id: option for option in options}
        if option_gap_codes is not None:
            gap_code = option_gap_codes.get(decision.option_ids[0], "")
            gap = parallel_gaps.get(gap_code)
        decided = {"decision_id": util.make_id("ED", *scope, phase, *decision.option_ids),
                   "round_index": round_index, "phase": phase, "gap_code": gap_code, "performing_role": role,
                   "question": util.public_event_text(gap.description if gap else "要核对哪项事实", limit=200),
                   "selected": [{"option_id": key, "card_id": choice_map[key].card_id,
                                 "question": choice_map[key].question, "kind": choice_map[key].kind}
                                for key in decision.option_ids],
                   "evidence_ids": list(decision.evidence_ids), "reason": decision.reason,
                   "expected_change": decision.expected_change, "stop_if": decision.stop_if,
                   "method": decision.method, "requests_remaining": budget.requests_remaining}
        if decision.comparison:
            decided["comparison"] = {**decision.comparison,
                                     "target_dimensions": list(choice_map[decision.option_ids[0]].target_dimensions)}
            decided["compared_question"] = util.public_event_text(
                choice_map[decision.comparison["compared_with"]].question, limit=180)
        remaining = dict(weights)
        for selected in decided["selected"]:
            option = choice_map[selected["option_id"]]
            if option_gap_codes is not None:
                selected["gap_code"] = option_gap_codes.get(option.option_id, "")
            selected.update(option.estimate(remaining))
            for dim in option.target_dimensions:
                remaining.pop(dim, None)
        self.store.log_event(run.run_id, "gap_check", EventType.EVIDENCE_DECISION, decided,
                             opportunity_id=opportunity.opportunity_id, now=now)
        return decision.option_ids, decided

    def _choose_planned_actions(self, ctx: PlanningContext, proposals: list[ActionProposal], *, now: str) -> tuple:
        if ctx.round_index == 0 or any(p.action is ActionName.REQUEST_REVIEW for p in proposals):
            return proposals, {}
        refs = ctx.evidence_refs()
        if not refs:
            return proposals, {}
        playbook = self.config.playbooks.get(ctx.opportunity.track.value)
        baseline = set(playbook.first_round) if playbook and ctx.opportunity.track is Track.ACADEMIC else set()
        if procurement := self._academic_procurement_card(ctx):
            baseline.add(procurement.card_id)
        kind_by_card = {"Q03": "paper_methods", "Q04": "shared_instrument", "Q05": "official_project",
                        "Q08": "field_trial", "Q11": "participant_role", "Q15": "procurement_window",
                        "Q24": "interface", "Q28": "operating_record", "Q30": "participant_role"}
        parallel = parallel_workflow_enabled(self.config)
        if parallel:
            kind_by_card.update(Q14="procurement_window", Q27="official_project", Q29="operating_record")
        candidates = {}
        options = []
        for index, proposal in enumerate(proposals):
            card = proposal.card_id
            if (proposal.action is not ActionName.SEARCH or card in baseline - set(ctx.tried_cards)
                    or (card == "Q15" and ctx.opportunity.project_ref)):
                continue
            if self.enforcer.check_action(proposal, stage=ctx.stage, opportunity=ctx.opportunity,
                    run_id=ctx.run.run_id, card_attempts={s["card_id"]: s["attempts"] for s in ctx.card_states}):
                continue
            params = proposal.params or {}
            specification = self.config.cards.get(card)
            route_sources = params.get("sources") or (specification.source_ids if specification else ())
            if specification and specification.source_queries and not params.get("experiment_probe"):
                route_sources = (*route_sources, *specification.source_queries)
            query = str(params.get("query") or "")
            kind = kind_by_card.get(card, "additional_search")
            if card in {"Q04", "Q24", "Q28", "Q30"} and re.search(r"委外|委托检测|报告交付|外协", query):
                kind = "external_testing"
            option_id = f"{card}-{index + 1}"
            candidates[option_id] = proposal
            probe = params.get("experiment_probe")
            options.append(EvidenceOption(option_id, card, kind, proposal.target_gap or query,
                         (*probe.get("basis_document_ids", ()), probe["document_id"], *refs) if probe else refs, query,
                         max(1, len(params.get("sources") or ())) + 1,
                         self._card_dimensions(card), evidence_route(proposal.tool or "search_records", card, route_sources)))
        if not options:
            return proposals, {}
        ordered, decision = self._select_evidence_step(ctx.run, ctx.opportunity, ctx.round_index, options,
            ctx.claims, ctx.gaps, phase="plan", max_choices=1, now=now)
        if not ordered and not (parallel or self.config.thresholds.get("budgets.evidence_history_ranking", False)):
            return proposals, {}
        accepted = [candidates[key] for key in ordered]
        considered = {id(item) for item in candidates.values()}
        # Baseline tasks and explicit review/stop proposals keep their existing route.
        return ([p for p in proposals if id(p) not in considered] + accepted,
                {id(item): decision for item in accepted})

    def _auxiliary_model_call(self, run: Run, opportunity: Opportunity, kind: str, chat, system: str,
                              payload: str, *, now: str, task_id: str | None = None):
        stage = "verifying" if kind == "semantic_review" else "gap_check"
        details = {"kind": kind, "planner": getattr(self.planner, "name", "")}
        self.store.log_event(run.run_id, stage, EventType.MODEL_CALL_STARTED, details,
                             opportunity_id=opportunity.opportunity_id, task_id=task_id, now=now)
        started = time.perf_counter()
        event_type = EventType.MODEL_CALL_FINISHED
        error = ""
        try:
            with self._model_stream(run.run_id, opportunity.opportunity_id, stage, kind=kind, task_id=task_id):
                response = chat(system, payload)
            self.cancel_token.check()
            return response
        except RunCancelled as exc:
            event_type = EventType.MODEL_CALL_CANCELLED
            details["reason"] = util.public_event_text(exc.reason)
            raise
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            self.store.log_event(run.run_id, stage, event_type, {
                **details, "duration_ms": int((time.perf_counter() - started) * 1000), "error": error,
            }, opportunity_id=opportunity.opportunity_id, task_id=task_id, now=self.clock())

    def _install_model_budget_hook(self, run_id: str, opportunity_id: str) -> None:
        set_scope = getattr(self.planner, "set_request_scope", None)
        if callable(set_scope) and self.scheduling is not None:
            set_scope(RequestScope(
                self.store, run_id, opportunity_id, None, self.scheduling, self.cancel_token,
                self._time_remaining,
            ))
        setter = getattr(self.planner, "set_model_call_hook", None)
        if not callable(setter):
            return

        lock = threading.Lock()

        def _reserve() -> None:
            with lock:
                limit = int(self.enforcer.model_calls_per_opportunity)
                used = int(self.store.budget_used(run_id, opportunity_id).get("model_calls", 0))
                if used >= limit:
                    self.store.log_event(run_id, "planning", "model_budget_exceeded", {
                        "limit": limit, "used": used,
                    }, opportunity_id=opportunity_id, now=self.clock())
                    raise ModelBudgetExceeded(limit, used)
                self.store.add_budget(run_id, opportunity_id, "model_calls", 1)

        setter(_reserve)

    def _set_stage(self, opportunity: Opportunity, stage: str, *, now: str) -> None:
        previous = opportunity.stage
        if previous == stage:
            return
        opportunity.stage = stage
        opportunity.updated_at = now
        self.store.update_opportunity(opportunity)
        self.store.log_event(opportunity.run_id, "stage", "stage_transition", {
            "from": previous, "to": stage,
        }, opportunity_id=opportunity.opportunity_id, now=now)

    def _recover_pending_observations(self, run: Run, opportunity: Opportunity,
                                      entity: Entity, *, now: str, round_index: int = 0) -> int:
        """Read + verify observations that were committed before a crash."""

        if not self.config.policy.permitted("claim_submit"):
            return 0
        recovered = 0
        for observation in self.store.unread_observations(run.run_id, opportunity.opportunity_id):
            documents: dict[str, DocumentVersion] = {}
            texts: dict[str, str] = {}
            for document_id in observation.document_ids:
                doc = self.store.find_document(document_id)
                if doc is not None:
                    documents[document_id] = doc
                text = self.store.get_document_text(document_id)
                if text:
                    texts[document_id] = text
            if not documents:
                continue
            claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
            deferred = observation.actual_params.get("verification_deferred")
            if deferred:
                reading_ctx = self._reading_context_for_execution(
                    run, opportunity, entity,
                    ExecutionResult(observation, tuple(documents.values()), texts), now=now,
                )
                if reading_ctx is None:
                    self.store.mark_observation_read(
                        run.run_id, observation.observation_id, now=now,
                    )
                    continue
            else:
                reading_ctx = build_reading_context(
                    run=run, opportunity=opportunity, entity=entity, observation=observation,
                    documents=documents, texts=texts, claims=claims,
                    question=self._reading_question(run.run_id, observation),
                )
            proposals, article_reading = self._read_original(reading_ctx, allow_additional=False, now=now)
            if article_reading:
                observation.article_reading = article_reading
            review = self._review_reading_proposals(reading_ctx, proposals, now=now)
            if deferred and reading_ctx.rule_verified_facts:
                decisions = self._claims_for_execution(
                    run, opportunity, entity,
                    ExecutionResult(observation, tuple(documents.values()), texts),
                    now=now, proposals=review.proposals, experiment_reviews=review.experiment_reviews,
                    scoring_reviews=review.scoring_reviews,
                )
            elif not review.proposals:
                self._log_verification(run, opportunity, (), (), now=now, observation=observation)
                self.store.mark_observation_read(run.run_id, observation.observation_id, now=now,
                                                 article_reading=article_reading)
                continue
            else:
                context = VerifyContext(
                    run_id=run.run_id, cutoff=util.parse_date(run.cutoff_date), config=self.config,
                    store=self.store, opportunity=opportunity, entity=entity,
                    documents={**self._documents(run.run_id), **documents},
                    texts={**self.store.list_document_texts(run.run_id), **texts},
                    experiment_reviews=review.experiment_reviews, scoring_reviews=review.scoring_reviews,
                )
                decisions = verify_batch(review.proposals, context, now=now)
            self._recheck_rejection(reading_ctx, review.proposals, decisions, now=now)
            batch = [d.claim for d in decisions if d.claim is not None]
            inserted_claims: list[Claim] = []
            inserted = self.store.add_claims(batch, inserted_claims=inserted_claims)
            self.store.save_checkpoint(Checkpoint(
                checkpoint_id=util.make_id("CP", run.run_id, opportunity.opportunity_id,
                                           "recover", observation.observation_id),
                run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
                stage="verifying",
                state={"round_index": round_index,
                       "recovered_observation": observation.observation_id,
                       "claims_inserted": inserted},
                created_at=now))
            self.store.mark_observation_read(run.run_id, observation.observation_id, now=now,
                                             article_reading=article_reading)
            recovered += inserted
            self._log_verification(run, opportunity, decisions, inserted_claims, now=now, observation=observation)
            self.store.log_event(run.run_id, "verifying", "observation_recovered", {
                "observation_id": observation.observation_id,
                "documents": list(documents),
                "claims_inserted": inserted,
                "reason_codes": sorted({d.reason_code for d in decisions}),
                **({OUTCOMES: route_outcomes(
                    self.store.get_task(observation.task_id, run.run_id), observation,
                    {row["source"]: row["sent"] for row in observation.actual_params[OUTCOMES]},
                    tuple(documents.values()), inserted_claims, opportunity, entity, self.config,
                    run.cutoff_date,
                )} if observation.actual_params.get(OUTCOMES) else {}),
            }, opportunity_id=opportunity.opportunity_id, now=now)
        return recovered

    # ------------------------------------------------------------------ #
    # inner loop
    # ------------------------------------------------------------------ #
    def _experiment_state(self, run, opportunity, entity, documents, observations, tasks, claims):
        if not (opportunity.track is Track.ACADEMIC and workflow_enabled(self.config, Track.ACADEMIC)):
            return None, {}
        focus = find_experiment_focus(observations, documents, self.store.get_document_text,
                                      cutoff=run.cutoff_date, tasks=tasks)
        if not focus:
            return None, {}
        review = experiment_review(focus, observations, tasks, documents, claims,
                                   names=(entity.canonical_name, *entity.aliases, entity.group_name),
                                   unit=entity.primary_unit, cutoff=run.cutoff_date,
                                   read_text=self.store.get_verified_document_text)
        return focus, review

    def _experiment_probe_action(self, focus, review, run, opportunity, entity, stage, attempts):
        if (not focus or not review["next_phase"] or not entity.primary_unit
                or getattr(self.registry, "offline_only", False)):
            return None
        phase = review["next_phase"]
        gap = review["next_gap"]
        timeline = review["timeline"]
        batch = timeline.get("batch", "")
        source, query = focus.route(phase, name=entity.canonical_name, unit=entity.primary_unit, gap=gap, batch=batch)
        card = self.config.cards.get(PROBE_CARD)
        if not card or source not in card.source_ids:
            return None
        entries = list(timeline.get("known", {}).values())
        entries.extend(entry for group in timeline.get("conflicts", {}).values() for entry in group)
        basis = list(dict.fromkeys(entry["document_id"] for entry in entries))
        action = ActionProposal(ActionName.SEARCH, target_gap=review["question"], card_id=PROBE_CARD,
                                tool="search_records", params={"query": query, "sources": [source],
                                "experiment_probe": {"document_id": focus.document_id, "phase": phase,
                                                     "gap": gap, "batch": batch, "basis_document_ids": basis}},
                                decision_summary=("根据同批次已回读的时间记录缩小待核问题。" if gap else
                                                  "根据同一篇论文的实验对象与上一入口的返回核对实际运行环节。"))
        if not self.enforcer.check_action(action, stage=stage, opportunity=opportunity,
                                          run_id=run.run_id, card_attempts=attempts):
            return action
        return None

    def _round(self, run: Run, opportunity: Opportunity, entity: Entity,
               round_index: int, *, now: str, errors: list[str]) -> str:
        if self.cancel_token.cancelled:
            return RC.S_CANCELLED
        self._restore_queued_round(run, opportunity, entity, round_index, now=now, errors=errors)
        plan = self._plan_round(run, opportunity, entity, round_index, now=now)
        if isinstance(plan, str):
            return plan
        executions = self._collect_round(
            run, opportunity, entity, round_index, now=now, errors=errors,
        )
        if isinstance(executions, str):
            return executions
        return self._review_round(
            run, opportunity, entity, round_index, plan, executions, now=now, errors=errors,
        )

    def _restore_queued_round(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
        *, now: str, errors: list[str],
    ) -> None:
        # Finish allocated evidence follow-ups before asking the planner for more work.
        self._run_evidence_followups(
            run, opportunity, entity, round_index, now=now, errors=errors, allow_new=False,
        )

    def _plan_round(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int, *, now: str,
    ) -> RoundPlan | str:
        run_id, opportunity_id = run.run_id, opportunity.opportunity_id
        accepted_before = sum(1 for c in self.store.list_claims(opportunity_id, run_id)
                              if c.status is ClaimStatus.ACCEPTED)
        claims = self.store.list_claims(opportunity_id, run_id)
        documents = self._documents(run_id)
        tasks = self.store.list_tasks(opportunity_id, run_id)
        gaps = self.store.list_gaps(opportunity_id, run_id=run_id, status="open")
        observations = self.store.list_observations(run_id, opportunity_id)
        prior_leads = self._lead_keys(observations)
        focus, experiment = self._experiment_state(run, opportunity, entity, documents, observations, tasks, claims)
        academic_workflow = (opportunity.track == Track.ACADEMIC
                             and workflow_enabled(self.config, Track.ACADEMIC))
        prior_score = self._evaluate(opportunity, claims, documents, cutoff=run.cutoff_date) if academic_workflow else None
        prior_academic = academic_progress(prior_score, observations, run.cutoff_date) if academic_workflow else None
        card_attempts = attempts_by_card(tasks)
        budget = self.enforcer.budget(run_id, opportunity_id)

        full_coverage = full_q_coverage(self.config, opportunity)
        first_options = self._q_first_options(run, opportunity, entity, tasks, claims, observations)
        pending_cards = tuple(
            self.config.cards[card_id] for card_id, sources in first_options.items() if sources
        )
        issued = {task.card_id for task in tasks if task.tool.startswith("search_")}
        coverage_order = {card.card_id: index for index, card in
                          enumerate(coverage_cards(self.config, opportunity.track))} if full_coverage else {}
        # Leave a final wave for prerequisites discovered by earlier searches when possible.
        waves = max(1, self.max_rounds - round_index - 1)
        wave_size = max(first_round_issue_limit(self.config), (len(pending_cards) + waves - 1) // waves)
        due = [card for card in pending_cards if card.card_id not in issued][
            :min(wave_size, budget.cards_remaining, budget.requests_remaining)
        ]

        stage = "planning" if round_index == 0 else "gap_check"
        self._set_stage(opportunity, stage, now=now)
        ctx = build_planning_context(
            run=run, opportunity=opportunity, entity=entity, stage=stage,
            round_index=round_index, gaps=gaps, claims=claims,
            documents=list(documents.values()), observations=observations, tasks=tasks,
            config=self.config, cards_remaining=budget.cards_remaining,
            rounds_remaining=self.max_rounds - round_index,
            requests_remaining=budget.requests_remaining,
            requests_used=budget.requests_used,
            model_calls_used=budget.model_calls_used,
            experiment_review=experiment,
            pending_originals=[{"identifier": original.identifier, "basis": original.origin_id,
                                "purpose": original.goal, "requests": original.requests}
                               for _, original in self._pending_original_recoveries(run, opportunity, observations, tasks)[:3]]
                              if gaps else (),
        )
        if due:
            revisit_cards = ()
            recorded_waves = {(task.params.get("q_coverage_revisit") or {}).get("round_index")
                              for task in tasks}
            if (round_index > 0 and budget.requests_remaining - len(pending_cards) >= 2
                    and round_index not in recorded_waves):
                sent_by_task, _ = self.store.external_request_activity(run_id, opportunity_id)
                requested = sent_by_task.keys() | self._fixture_request_counts(
                    run_id, opportunity_id, observations,
                ).keys()
                checked = {task.card_id for task in tasks if task.tool.startswith("search_")
                           and task.task_id in requested}
                relevant = {card_id for gap in gaps for card_id in gap.suggested_cards}
                eligible = checked & relevant
                revisit_cards = tuple(
                    replace(card, source_ids=sources)
                    for card in coverage_cards(self.config, opportunity.track)
                    if card.card_id in eligible
                    and 0 < card_attempts.get(card.card_id, 0) < self.enforcer.card_attempts_max
                    and not coverage_blocker(card, entity, opportunity, self.config)
                    and (sources := coverage_revisit_sources(self.config, card))
                )
            ctx.available_cards = (*due, *revisit_cards)
            ctx.coverage_revisit_cards = tuple(card.card_id for card in revisit_cards)
            ctx.coverage_due_cards = tuple(card.card_id for card in due)
        if review := self._saved_evidence_review(run_id, opportunity_id):
            ctx.evidence_review = review_instruction(review)
            action = next(iter(review.get("need_leads", ())), {})
            if action:
                ctx.evidence_review += (f"从 {action['document_id']} 的 {action['value']} "
                                       f"继续核对{action['verify_next']}。")
            ctx.evidence_review += review.get("summary", "")
        if prior_score:
            ctx.current_dimension_anchors = {key: value.anchor for key, value in prior_score.dimensions.items()}
            ctx.current_scored_claim_ids = tuple(dict.fromkeys(
                claim_id for value in prior_score.dimensions.values() if value.anchor is not None
                for claim_id in value.claim_ids))
        ctx.unread_passages = self._planning_passages(documents, observations)
        feedback = self.store.list_events(run_id, opportunity_id=opportunity_id,
                                          event_type=EventType.PLANNED_READ_RESULT.value)
        rejections = self.store.list_events(run_id, opportunity_id=opportunity_id, event_type="plan_rejected")
        ctx.action_feedback = tuple(
            [event["payload"] for event in feedback[-2:]]
            + [dict(record, status="rejected") for event in rejections[-1:]
               for record in event["payload"].get("rejected", ()) if record.get("action") == "read"]
        )[-4:]
        planner_name = str(getattr(self.planner, "name", "") or "")
        uses_model = planner_name not in ("", "heuristic")
        model_details = {"planner": planner_name, "kind": "planning", "round_index": round_index}
        if planning_output := getattr(self.planner, "planning_output", None):
            model_details["planning_output"] = planning_output
        model_planned = False
        if uses_model:
            self.store.log_event(run_id, stage, EventType.MODEL_CALL_STARTED, model_details,
                                 opportunity_id=opportunity_id, now=now)
        started = time.perf_counter()
        event_type = EventType.MODEL_CALL_FINISHED
        error = ""
        try:
            if (full_coverage and uses_model
                    and budget.model_calls_used >= self.enforcer.model_calls_per_opportunity):
                proposals = HeuristicPlanner(self.config).propose_actions(ctx)
                error = "model_budget_exhausted"
            else:
                with self._model_stream(run_id, opportunity_id, stage, kind="planning"):
                    model_planned = uses_model
                    proposals = self.planner.propose_actions(ctx)
                error = util.public_event_text(getattr(self.planner, "last_error", ""), 200)
            self.cancel_token.check()
            model_details.update(actions=len(proposals), error=error, fallback=bool(error))
        except ModelBudgetExceeded:
            model_details["impact"] = "planning_budget"
            if not full_coverage:
                return RC.S_BUDGET
            proposals = HeuristicPlanner(self.config).propose_actions(ctx)
            error = "model_budget_exhausted"
        except RunCancelled as exc:
            event_type = EventType.MODEL_CALL_CANCELLED
            model_details["reason"] = util.public_event_text(exc.reason)
            return RC.S_CANCELLED
        except Exception as exc:
            model_details.update(error=type(exc).__name__, impact="planning_failed")
            if not full_coverage:
                raise
            proposals = HeuristicPlanner(self.config).propose_actions(ctx)
            error = type(exc).__name__
        finally:
            if model_planned:
                model_details.update(getattr(self.planner, "planning_stats", {}))
            if uses_model:
                self.store.log_event(run_id, stage, event_type, {
                    **model_details, "duration_ms": int((time.perf_counter() - started) * 1000),
                }, opportunity_id=opportunity_id, now=self.clock())
        if uses_model and error:
            self.store.log_event(run_id, stage, EventType.LLM_FALLBACK, {
                **model_details, "impact": "rules_planning",
            }, opportunity_id=opportunity_id, now=now)
        revisit = self._coverage_revisit(ctx, proposals, tasks)
        planning_summary = getattr(self.planner, "planning_summary", "")
        due_ids = {card.card_id for card in due}
        if full_coverage:
            planning_summary = public_rewrite_summary(planning_summary, (
                (proposal.params or {}).get("query") for proposal in proposals
                if proposal.action is ActionName.SEARCH and proposal.card_id in due_ids
            ))
            template_reason = ("model_budget_exhausted" if error == "model_budget_exhausted"
                               else "planner_fallback" if error
                               else "rule_planner" if isinstance(self.planner, HeuristicPlanner)
                               else "no_agent_proposal")
            proposals = self._q_coverage_actions(
                ctx, proposals, due, template_reason=template_reason,
            )
            if revisit:
                proposals.append(revisit[0])
        else:
            proposals = self._ensure_first_round_coverage(
                run_id, opportunity, ctx, proposals, round_index=round_index, now=now)
            proposals = self._ensure_deferred_academic_coverage(ctx, proposals, now=now)
        if (round_index == 0 and uses_model and opportunity.track is Track.ACADEMIC
                and not getattr(self.registry, "offline_only", False) and entity.primary_unit):
            # Keep author discovery independent from the subsequently grounded material queries.
            if author := discovery_pinyin_name(entity.canonical_name):
                sources = tuple(sid for sid in ("S03", "S04") if sid in self.config.sources)
                if sources:
                    proposals = [replace(p, tool="search_papers",
                                         params={"query": author, "sources": list(sources),
                                                 "filters": {"author_name": author,
                                                 "institution": entity.primary_unit}, "max_results": 10})
                                 if p.card_id == "Q02" and p.action is ActionName.SEARCH else p for p in proposals]
        if opportunity.opportunity_type == "site_research":
            if round_index == 0:
                proposals = [proposal for proposal in proposals if proposal.card_id != "Q01"]
            elif any(task.card_id == "Q15" and task.sources == ("S37",) and task.status is TaskStatus.QUEUED
                     for task in tasks):
                # Complete the verified publisher chain before spending the remaining requests on broad searches.
                proposals = [proposal for proposal in proposals if proposal.action.value in ("finish", "request_review")]
        # The marker is reserved for host-grounded queries. Planner output can
        # choose the question but cannot supply its own provenance.
        for proposal in proposals:
            if proposal.params:
                proposal.params.pop("experiment_probe", None)
        probe = None
        if round_index > 0 and not due and not any(p.action is ActionName.REQUEST_REVIEW for p in proposals):
            probe = self._experiment_probe_action(focus, experiment, run, opportunity, entity, stage, card_attempts)
            if probe:
                proposals = [p for p in proposals if p.card_id != PROBE_CARD or p.action is not ActionName.SEARCH]
                proposals.append(probe)
        proposals, chosen_actions = ((proposals, {}) if due
                                     else self._choose_planned_actions(ctx, proposals, now=now))
        route_history = (
            RouteHistory(opportunity, tasks, observations) if self.low_yield_routing else None
        )
        card_states = {state["card_id"]: state for state in ctx.card_states if state.get("retry")}
        self.store.log_event(run_id, stage, "plan_proposed", {
            "round_index": round_index,
            "decision_summary": util.public_event_text(planning_summary, sys.maxsize),
            "actions": [
                {"action": p.action.value, "card_id": p.card_id, "tool": p.tool,
                 "target_gap": util.public_event_text(p.target_gap), "stop_reason": p.stop_reason,
                 "decision_summary": util.public_event_text(p.decision_summary, sys.maxsize),
                 "expected_evidence": [util.public_event_text(item, 130) for item in p.expected_evidence[:3]],
                 "retry_hint": util.public_event_text(card_states.get(p.card_id, {}).get("hint")),
                 "param_keys": sorted((p.params or {}).keys())}
                for p in proposals
            ],
            "context": context_summary(ctx),
            **({"q_cards_due": [card.card_id for card in due]} if full_coverage else {}),
        }, opportunity_id=opportunity_id, now=now)

        finish_reason = ""
        rejected: list[dict[str, Any]] = []
        planned_reads = 0
        for proposal in proposals:
            if proposal.action is ActionName.FINISH:
                suggested = proposal.stop_reason or RC.S_REVIEWABLE
                if suggested in _PLANNER_FINISH_REASONS:
                    finish_reason = suggested
                else:
                    rejected.append({
                        "action": "finish", "errors": [RC.P_ACTION_INVALID + ":stop_reason"],
                    })
                continue
            if proposal.action is ActionName.REQUEST_REVIEW:
                finish_reason = RC.S_REVIEW_REQUESTED
                self.store.log_event(run_id, "planning", "review_requested", {
                    "target_gap": proposal.target_gap,
                    "tags": list(proposal.rationale_tags),
                }, opportunity_id=opportunity_id, now=now)
                continue
            if proposal.action is ActionName.READ:
                read_task, reason = self._schedule_planned_read(
                    proposal, run, opportunity, documents, observations, now=now,
                ) if planned_reads < self.reads_per_observation else (None, RC.P_BUDGET_EXHAUSTED)
                if read_task:
                    planned_reads += 1
                elif reason:
                    rejected.append({"action": "read", "card_id": proposal.card_id,
                                     "target_gap": util.public_event_text(proposal.target_gap, 140),
                                     "errors": [reason]})
                continue
            gate_errors = self.enforcer.check_action(
                proposal, stage=stage, opportunity=opportunity, run_id=run_id,
                card_attempts=card_attempts)
            if gate_errors:
                rejected.append({"action": proposal.action.value,
                                 "card_id": proposal.card_id, "errors": gate_errors})
                continue
            task_rejections: list[str] = []
            revisit_basis = revisit[1] if revisit and revisit[0] is proposal else None
            task = self._build_task(proposal, run, opportunity, entity, now,
                                    rejection=task_rejections, experiment_probe=proposal is probe,
                                    coverage_revisit=revisit_basis)
            if task is None:
                rejected.append({"action": proposal.action.value,
                                 "card_id": proposal.card_id,
                                 "errors": task_rejections or [RC.P_DUPLICATE_TASK]})
                continue
            if (route_history and round_index > 0 and task.card_id not in first_options
                    and not revisit_basis and proposal is not probe
                    and route_history.suppress_repeat(
                        task.card_id, task.tool, task.sources, task.params.get("query") or "",
                    )):
                rejected.append({"action": "search", "card_id": task.card_id,
                                 "errors": ["LOW_YIELD_REPEAT"]})
                continue
            if decision := chosen_actions.get(id(proposal)):
                task.params["evidence_decision"] = decision
            if task.card_id in due_ids:
                task.params["q_coverage_rank"] = coverage_order[task.card_id]
            self.store.add_task(task)
            card_attempts[task.card_id] = card_attempts.get(task.card_id, 0) + 1
            self._record_card_once(run_id, opportunity_id, card_id=task.card_id)
        if rejected:
            self.store.log_event(run_id, "planning", "plan_rejected", {
                "rejected": rejected[:6]}, opportunity_id=opportunity_id, now=now)
        # 暂时性失败（异常/限流/超时）原样重排一次，不占卡预算。
        if full_coverage and budget.requests_remaining:
            self._queue_q_first_probe(run, opportunity, entity, tasks, first_options, now=now,
                                      retries_only=True)
        if not full_coverage or self._q_spare_requests(run, opportunity, entity, claims) > 0:
            self._queue_transient_retries(run, opportunity, now=now)
        return RoundPlan(
            accepted_before=accepted_before,
            prior_leads=sorted(prior_leads),
            academic_anchors=sorted(prior_academic.anchors) if prior_academic is not None else [],
            academic_steps=sorted(prior_academic.passed) if prior_academic is not None else [],
            academic_leads=sorted(prior_academic.leads) if prior_academic is not None else [],
            track_academic_progress=prior_academic is not None,
            had_focus=focus is not None,
            experiment=experiment,
            proposed_probe=probe is not None,
            finish_reason=finish_reason,
        )

    def _collect_round(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
        *, now: str, errors: list[str], recovered_documents: Sequence[DocumentVersion] = (),
    ) -> list[ExecutionResult] | str:
        full_coverage = full_q_coverage(self.config, opportunity)
        if round_index == 0 and opportunity.origin_document_id:
            self._queue_site_origin_read(run, opportunity, now=now)
            self._queue_site_archive_search(run, opportunity, entity, now=now)
        if round_index == 0 and opportunity.track.value == "industry":
            traced = (opportunity.opportunity_type == "site_research" and opportunity.origin_document_id
                      and self._queue_project_trace(run, opportunity, entity, opportunity.origin_document_id,
                                                  opportunity.title, now=now))
            if not traced and not full_coverage:
                self._queue_lab_search(run, opportunity, now=now)
        self._set_stage(opportunity, "executing", now=now)
        if self.cancel_token.cancelled:
            return RC.S_CANCELLED
        executions = self._execute_ready_tasks(run, opportunity, entity, round_index, now=now,
                                               errors=errors)
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        # deterministic read step for live hits without a document version
        read_budget = {"max_reads": self._q_spare_requests(run, opportunity, entity, claims)} if full_coverage else {}
        reads = self._auto_read_tasks(executions, run, opportunity, entity, now=now, **read_budget)
        regional_reads = [task for task in reads if task.params.get("regional_search_task_id")]
        reads = [task for task in reads if not task.params.get("regional_search_task_id")]
        if reads:
            originals = self._execute_tasks(reads, run, opportunity, entity, round_index, now=now, errors=errors)
            failed_lab = [ex.observation for ex in originals if "S40" in ex.observation.per_source
                          and not ex.documents and not ex.observation.status.usable]
            if failed_lab:
                tls_hosts = {urlsplit(str(obs.actual_params.get("url") or "")).hostname for obs in failed_lab
                             if "CERTIFICATE_VERIFY_FAILED" in (obs.error or "")}
                if full_coverage:
                    read_budget["max_reads"] = self._q_spare_requests(run, opportunity, entity, claims)
                alternate = self._auto_read_tasks(executions, run, opportunity, entity, now=now,
                                                  alternate_lab=True, skip_hosts=tls_hosts, **read_budget)
                originals.extend(self._execute_tasks(alternate, run, opportunity, entity, round_index,
                                                     now=now, errors=errors))
            executions.extend(originals)
        self._set_stage(opportunity, "verifying", now=now)
        if self._settle_executions(
            run, opportunity, entity, executions, round_index, now=now, primary_collection=True,
        ) is None:
            return RC.S_CANCELLED

        if self.scheduling and self._deadline_reached(run, self.clock()):
            return RC.S_CUTOFF_REACHED
        self._reserve_first_probes(run.run_id, (opportunity,))

        # Regional readers check provenance against the committed search observation.
        if regional_reads:
            self._run_linked_reads(regional_reads, run, opportunity, entity, round_index, now=now, errors=errors)

        new_documents = [doc for execution in executions for doc in execution.documents]
        lab_reads = self._linked_read_tasks(
            run, opportunity, now=now, documents=[*recovered_documents, *new_documents],
        )
        if lab_reads:
            self._run_linked_reads(lab_reads, run, opportunity, entity, round_index, now=now, errors=errors)

        self._discover_site_opportunities(run, opportunity, entity, now=now)
        self._discover_budget_projects(run, opportunity, entity, now=now)
        self._bind_procurement_lots(run, opportunity, entity, now=now)

        return RC.S_CANCELLED if self.cancel_token.cancelled else executions

    def _review_round(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
        plan: RoundPlan, executions: Sequence[ExecutionResult], *, now: str, errors: list[str],
    ) -> str:
        run_id, opportunity_id = run.run_id, opportunity.opportunity_id
        accepted_before = plan["accepted_before"]
        finish_reason = plan["finish_reason"]
        if finish_reason not in (*_PLANNER_FINISH_REASONS, RC.S_REVIEW_REQUESTED):
            finish_reason = ""
        experiment = plan["experiment"]
        prior_academic = None
        if plan["track_academic_progress"]:
            prior_academic = AcademicProgress(
                frozenset(tuple(anchor) for anchor in plan["academic_anchors"]),
                frozenset(plan["academic_steps"]),
                frozenset(plan["academic_leads"]),
            )
        full_coverage = full_q_coverage(self.config, opportunity)
        claims = self._verify_conflicts(opportunity, run_id, now=now)
        follow_up = self._update_window(opportunity, claims, now=now, cutoff=run.cutoff_date)
        if follow_up is not None:
            opportunity._followup_opportunity_id = follow_up.opportunity_id  # type: ignore[attr-defined]

        self._set_stage(opportunity, "gap_check", now=now)
        provisional = self._evaluate(opportunity, claims, self._documents(run_id),
                                     cutoff=run.cutoff_date)
        gaps = self._build_gaps(opportunity, provisional, claims, run_id, now=now)
        accepted_after = sum(1 for c in claims if c.status is ClaimStatus.ACCEPTED)
        accepted_delta = accepted_after - accepted_before

        # ---- hard stops ---------------------------------------------------- #
        if self._has_ban(claims):
            return RC.S_BAN_STOP
        if opportunity.window_status.terminal_for_new_purchase:
            return RC.S_WINDOW_CLOSED
        if self._procurement_deadline_expired(run, opportunity):
            return RC.S_WINDOW_DEADLINE
        workflow = getattr(provisional, "business_workflow", None)
        if (workflow is not None and workflow.stopped
                and not self._q_coverage_pending(run, opportunity, entity, claims)):
            if opportunity.track == Track.INDUSTRY:
                return (RC.S_INDUSTRY_SCOPE_EXCLUDED if workflow.association.status == "stopped"
                        else RC.S_INDUSTRY_INTENT_STOPPED)
            return RC.S_ACADEMIC_INTENT_STOPPED
        if (finish_reason == RC.S_REVIEW_REQUESTED
                and not self._q_coverage_pending(run, opportunity, entity, claims)):
            return finish_reason
        # Persisted originals can nominate a bounded follow-up even in the last
        # round. It runs before a new planner pass and uses the same budget.
        review_slots = int(self.config.thresholds.budgets.get("review_followup_slots", 0))
        evidence_added = 0
        reserved_followed = False
        if review_slots > 0:
            evidence_added = self._review_saved_evidence(run, opportunity, entity, provisional, now=now)
            tasks = self.store.list_tasks(opportunity_id, run_id)
            spare = self._q_spare_requests(run, opportunity, entity, claims)
            paper_first = spare > 0 and self._protect_paper_original(opportunity, tasks) and any(
                cost <= spare for cost in self._matched_paper_read_costs(run, opportunity, tasks)
            )
            if not paper_first:
                reserved_followed = self._run_evidence_followups(
                    run, opportunity, entity, round_index, now=now, errors=errors, review_slot=True,
                )
        followed = reserved_followed or self._run_evidence_followups(
            run, opportunity, entity, round_index, now=now, errors=errors,
            allow_new=(self.adaptive_retrieval_depth or not full_coverage
                       or self._q_spare_requests(run, opportunity, entity, claims) >= 2),
        )
        linked_directions = self._recheck_personal_directions(run, opportunity, entity, now=now)
        discovered = ((not full_coverage or self._q_spare_requests(run, opportunity, entity, claims) >= 2)
                      and self._run_academic_discovery(run, opportunity, entity, round_index, now=now, errors=errors))
        if followed or discovered or linked_directions:
            latest_claims = self.store.list_claims(opportunity_id, run_id)
            provisional = self._evaluate(opportunity, latest_claims, self._documents(run_id), cutoff=run.cutoff_date)
        if review_slots <= 0:
            evidence_added = self._review_saved_evidence(run, opportunity, entity, provisional, now=now)
        if followed or discovered or evidence_added or linked_directions:
            if followed:
                self._discover_budget_projects(run, opportunity, entity, now=now)
                if opportunity.track is Track.ACADEMIC:
                    self._bind_procurement_lots(run, opportunity, entity, now=now)
            claims = self._verify_conflicts(opportunity, run_id, now=now)
            follow_up = self._update_window(opportunity, claims, now=now, cutoff=run.cutoff_date)
            if follow_up is not None:
                opportunity._followup_opportunity_id = follow_up.opportunity_id  # type: ignore[attr-defined]
            provisional = self._evaluate(opportunity, claims, self._documents(run_id), cutoff=run.cutoff_date)
            self._build_gaps(opportunity, provisional, claims, run_id, now=now)
            accepted_delta = sum(c.status is ClaimStatus.ACCEPTED for c in claims) - accepted_before
            if self.cancel_token.cancelled:
                return RC.S_CANCELLED
            if self._has_ban(claims):
                return RC.S_BAN_STOP
            if opportunity.window_status.terminal_for_new_purchase:
                return RC.S_WINDOW_CLOSED
            workflow = getattr(provisional, "business_workflow", None)
            if (workflow is not None and workflow.stopped
                    and not self._q_coverage_pending(run, opportunity, entity, claims)):
                if opportunity.track == Track.INDUSTRY:
                    return (RC.S_INDUSTRY_SCOPE_EXCLUDED if workflow.association.status == "stopped"
                            else RC.S_INDUSTRY_INTENT_STOPPED)
                return RC.S_ACADEMIC_INTENT_STOPPED
            if self.enforcer.budget(run_id, opportunity_id).requests_remaining <= 0:
                return RC.S_BUDGET
        next_followups = (round_index + 1 < self.max_rounds
                          and (not full_coverage or self._q_spare_requests(run, opportunity, entity, claims) >= 2)
                          and self._followup_search_tasks(executions, run, opportunity, entity, now=now))
        if next_followups and prior_academic is None:
            return ""
        if self._q_coverage_pending(run, opportunity, entity, claims):
            return ""
        observations_after = self.store.list_observations(run_id, opportunity_id)
        next_window_probe = False
        if (prior_academic is not None and opportunity.window_status is WindowStatus.UNKNOWN
                and round_index + 1 < self.max_rounds and not self._has_scoped_academic_window(opportunity)):
            phase_tasks = self.store.list_tasks(opportunity_id, run_id)
            window_tasks = [task for task in phase_tasks
                            if (task.params.get("evidence_followup") or {}).get("kind") in _ACADEMIC_WINDOW_ROUTES]
            budget = self.enforcer.budget(run_id, opportunity_id)
            if window_tasks and budget.requests_remaining >= 2:
                attempt_counts = attempts_by_card(phase_tasks)
                wrote_this_round = any(task.params["evidence_followup"]["round_index"] == round_index for task in window_tasks)
                if wrote_this_round and len(window_tasks) == 1:
                    next_window_probe = attempt_counts.get("Q14", 0) < self.enforcer.card_attempts_max
                elif (wrote_this_round and len(window_tasks) == 2
                      and attempt_counts.get("Q27", 0) < self.enforcer.card_attempts_max
                      and ("Q27" in attempt_counts or budget.cards_remaining > 0)):
                    project = window_tasks[0].params["evidence_followup"]["identifier"]
                    next_window_probe = bool(procurement_original_leads(
                        observations_after, window_tasks, project, entity.primary_unit))
        next_gaps = self.store.list_gaps(opportunity_id, run_id, status="open")
        current_tasks = self.store.list_tasks(opportunity_id, run_id)
        pending_originals = (self._pending_original_recoveries(run, opportunity, observations_after, current_tasks)
                             if next_gaps and round_index + 1 < self.max_rounds else [])
        next_original = bool(pending_originals)
        next_adaptive_trace = self._has_adaptive_trace(
            run, opportunity, entity, round_index, observations_after, current_tasks, claims, next_gaps,
        )
        next_paper_search = any(
            task.card_id == "Q02" and task.sources == ("S39",) for task in (next_followups or ())
        )
        new_leads = self._lead_keys(observations_after).difference(plan["prior_leads"])
        gap_progress = (academic_progress_delta(prior_academic,
                                               academic_progress(provisional, observations_after, run.cutoff_date))
                        if prior_academic is not None else {})
        next_experiment_probe = False
        next_grant_probe = False
        if prior_academic is not None:
            if (round_index + 1 < self.max_rounds
                    and self.enforcer.budget(run_id, opportunity_id).requests_remaining >= 2
                    and self.config.policy.permitted("public_search")
                    and not getattr(self.registry, "offline_only", False)):
                options = tuple(self._evidence_followup_specs(run, opportunity, entity, observations_after))
                used_cards = {t.card_id for t in current_tasks}
                budget = self.enforcer.budget(run_id, opportunity_id)
                attempt_counts = attempts_by_card(current_tasks)
                next_paper_search = next_paper_search or any(
                    (proof["kind"] in _PAPER_SEARCH_ROUTES or proof.get("stage") == "measured_platform"
                     or proof["kind"] == "paper_procurement") and source in self.config.sources
                    and attempt_counts.get(card, 0) < self.enforcer.card_attempts_max
                    and (card in used_cards or budget.cards_remaining > 0)
                    and self.store.find_task_by_key(run_id, self._followup_key(run, opportunity, card, proof)) is None
                    for card, source, _, _, proof, _ in options)
                attempts = [t.params["evidence_followup"] for t in current_tasks if t.card_id == "Q05"
                            and (t.params.get("evidence_followup") or {}).get("funding_acknowledgment")]
                just_searched = {p["identifier"] for p in attempts
                                 if p.get("round_index") == round_index
                                 and p.get("stage") in {None, "grant_issuer", "grant_campus"}}
                if just_searched:
                    next_grant_probe = any(
                        item[4].get("stage") in {"grant_campus", "grant_institution"}
                        and item[4]["identifier"] in just_searched
                        for item in options)
            current_focus, review = self._experiment_state(
                run, opportunity, entity, self._documents(run_id), observations_after, current_tasks, claims)
            new_stages = new_timeline_stages(experiment, review)
            if new_stages:
                gap_progress["new_experiment_stage_times"] = new_stages
            if review and any(review.get(key) != experiment.get(key) for key in ("observations", "timeline")):
                self.store.log_event(run_id, "gap_check", "experiment_probe_evaluated", {
                    key: review[key] for key in ("document_id", "observations", "next_phase", "verified_claim_ids",
                                                "timeline", "next_gap", "question")
                }, opportunity_id=opportunity_id, now=now)
            evaluated_probe = (
                plan["proposed_probe"] and review.get("next_phase") != experiment.get("next_phase")
            )
            question_changed = bool(review.get("timeline") and review.get("question") != experiment.get("question"))
            if (round_index + 1 < self.max_rounds and current_focus
                    and (not plan["had_focus"] or evaluated_probe or question_changed)):
                next_experiment_probe = bool(self._experiment_probe_action(
                    current_focus, review, run, opportunity, entity, "gap_check", attempts_by_card(current_tasks)))
        resolved_tasks = {task.task_id for task in current_tasks
                          if task.status in {TaskStatus.DONE, TaskStatus.SKIPPED}}
        has_pending_read = any(task.status is TaskStatus.QUEUED and task.params.get("planned_read")
                               and resolved_tasks.issuperset(task.depends_on) for task in current_tasks)
        has_next_evidence_route = (next_followups or next_experiment_probe or next_window_probe or next_grant_probe
                                   or next_original or next_paper_search or next_adaptive_trace
                                   or has_pending_read)
        if (finish_reason in (RC.S_REVIEWABLE, RC.S_NO_NEW_FACT, RC.S_REPEAT_SOURCE, RC.S_ACCESS_BLOCKED)
                and round_index + 1 < self.max_rounds
                and (has_next_evidence_route
                     or gap_progress.get("relevant_new_leads")
                     or gap_progress.get("new_experiment_stage_times")
                     or (finish_reason == RC.S_NO_NEW_FACT and any(gap_progress.values()))
                     or (prior_academic is None and any(key.startswith("article:") for key in new_leads)))):
            budget = self.enforcer.budget(run_id, opportunity_id)
            if budget.requests_remaining > 0 and budget.model_calls_used < self.enforcer.model_calls_per_opportunity:
                finish_reason = ""
        if finish_reason:
            return finish_reason
        blocked_only = executions and all(
            e.observation.status is ObsStatus.BLOCKED for e in executions)
        if (blocked_only and not has_next_evidence_route and round_index >= 1
                and self.config.thresholds.stop_conditions.get("stop_on_blocked_source", True)):
            return RC.S_ACCESS_BLOCKED
        # 一轮的"进展"不能只看新增已核事实：补查轮本来先产出的是候选线索。
        # 新出现的、去重后的候选 URL 也算进展，否则一条不理想的查询就会打掉整批。
        new_lead_count = len(new_leads)
        no_fact_limit = max(1, int(
            self.config.thresholds.stop_conditions.get("no_new_fact_rounds", 1) or 1))
        self._stale_rounds = stale_rounds_after(
            progress=(any(gap_progress.values()) if prior_academic is not None
                      else made_progress(accepted_delta=accepted_delta, new_leads=new_lead_count)),
            round_index=round_index, had_executions=bool(executions),
            stale_before=self._stale_rounds, limit=no_fact_limit)
        if executions and round_index >= 1:
            self.store.log_event(run_id, "gap_check", "round_progress", {
                "round_index": round_index,
                "accepted_delta": accepted_delta,
                "new_leads": new_lead_count,
                "stale_rounds": self._stale_rounds,
                "no_new_fact_limit": no_fact_limit,
                "research_review": research_review(next_gaps, claims, self._documents(run_id), current_tasks, observations_after),
                "pending_originals": [{"identifier": original.identifier, "basis": original.origin_id,
                                       "purpose": original.goal, "requests": original.requests}
                                      for _, original in pending_originals[:3]],
                "pending_paper_search": next_paper_search,
                "pending_adaptive_trace": next_adaptive_trace,
                **gap_progress,
            }, opportunity_id=opportunity_id, now=now)
            if not has_next_evidence_route and reached_no_new_fact(self._stale_rounds, no_fact_limit):
                if self._repeat_source_hit(run_id, opportunity_id):
                    return RC.S_REPEAT_SOURCE
                return RC.S_NO_NEW_FACT
        if (self.low_yield_routing and not executions and not has_next_evidence_route
                and not followed and not discovered and round_index >= 1
                and RouteHistory(opportunity, current_tasks, observations_after).index_miss()):
            return RC.S_NO_VIABLE_EVIDENCE_ROUTE
        if round_index + 1 >= self.max_rounds:
            return RC.S_MAX_ROUNDS
        if self.enforcer.budget(run_id, opportunity_id).requests_remaining <= 0:
            return RC.S_BUDGET
        if not any(g.suggested_cards for g in next_gaps) and not gaps and not has_next_evidence_route:
            return RC.S_REVIEWABLE
        return ""

    # ------------------------------------------------------------------ #
    # execution helpers
    # ------------------------------------------------------------------ #
    def _reading_budget(self) -> ContextBudget:
        return getattr(self.planner, "context_budget", None) or ContextBudget.from_config(self.config)

    def _planning_passages(self, documents: Mapping[str, DocumentVersion],
                           observations: Sequence[ToolObservation]) -> tuple[dict, ...]:
        references = []
        seen = set()
        for observation in reversed(observations):
            for doc_id in observation.document_ids:
                document = documents.get(doc_id)
                if (not document or doc_id in seen
                        or (document.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"):
                    continue
                seen.add(doc_id)
                text = self.store.get_document_text(doc_id) or ""
                parts = unseen_passages(document, text, observations,
                                        self._reading_budget().max_document_chars)
                references.extend({**part.reference(doc_id), "title": document.title[:120]}
                                  for part in parts[:2])
                if len(references) >= 5:
                    return tuple(references[:5])
        return tuple(references)

    def _schedule_planned_read(self, proposal: ActionProposal, run: Run, opportunity: Opportunity,
                               documents: Mapping[str, DocumentVersion],
                               observations: Sequence[ToolObservation], *, now: str) -> tuple[QueryTask | None, str]:
        params = proposal.params or {}
        owned = owned_documents(observations)
        doc_id = str(params.get("document_ref") or params.get("doc_ref") or "")
        if not doc_id and isinstance(params.get("url"), str):
            url_key = original_url_key(params["url"], self.config.policy)
            doc_id = next((doc.document_id for doc in documents.values() if doc.document_id in owned
                           and original_url_key(doc.url, self.config.policy) == url_key), "")
        goal = proposal.target_gap or "核对与本机会相关的原件段落"
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if doc_id in owned and (document := documents.get(doc_id)) is not None:
            if (document.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis":
                return None, RC.P_POLICY_DENIED
            if budget.model_calls_used >= self.enforcer.model_calls_per_opportunity:
                return None, RC.P_BUDGET_EXHAUSTED
            effective = ActionProposal(ActionName.READ, target_gap=goal, card_id="READ",
                                       tool="read_document", params={"document_ref": doc_id})
            if errors := self.enforcer.check_action(effective, stage="executing", opportunity=opportunity,
                                                     run_id=run.run_id):
                return None, errors[0]
            text = self.store.get_document_text(doc_id) or ""
            selected = select_retained_passages(params, document, text, observations,
                                                 self._reading_budget().max_document_chars, goal)
            used = {ref for task in self.store.list_tasks(opportunity.opportunity_id, run.run_id)
                    for ref in task.params.get("retained_passages", ())}
            selected = tuple(ref for ref in selected if ref not in used)
            if not selected:
                return None, RC.P_DUPLICATE_TASK if used else RC.P_DEPENDENCY_UNMET
            key = util.digest_obj([run.run_id, opportunity.opportunity_id, "retained", doc_id, sorted(selected)])
            task = QueryTask(
                task_id=util.make_id("QT", key), run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
                card_id="READ", tool="read_document", target_gap=goal,
                params={"document_ref": doc_id, "retained_passages": selected, "planned_read": True},
                idempotency_key=key, status=TaskStatus.QUEUED, created_at=now, updated_at=now,
            )
        else:
            hit = observed_candidate(params, observations)
            if not hit:
                return None, RC.P_DEPENDENCY_UNMET
            if not self.config.policy.permitted("public_search") or budget.requests_remaining <= 0:
                return None, RC.P_BUDGET_EXHAUSTED if budget.requests_remaining <= 0 else RC.P_POLICY_DENIED
            if full_q_coverage(self.config, opportunity):
                entity = self.store.get_entity(opportunity.entity_id, run.run_id)
                claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
                if not self._q_spare_requests(run, opportunity, entity, claims):
                    return None, RC.P_BUDGET_EXHAUSTED
            observation, item = hit
            entity = self.store.get_entity(opportunity.entity_id, run.run_id)
            origin = next((task for task in self.store.list_tasks(
                opportunity.opportunity_id, run.run_id,
            ) if task.task_id == observation.task_id), None)
            source = self.config.sources.get(item.source_id)
            relevance = retrieval_relevance.assess_candidate(
                item, observation, origin, opportunity, entity, self.config.policy,
                connector=source.connector if source else "",
            )
            if relevance and relevance.verdict == "unrelated":
                return None, RC.P_DEPENDENCY_UNMET
            if item.source_id == "S39":
                tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
                if reason := archive_read_rejection(item, observation, tasks, run.cutoff_date):
                    return None, reason
            read_params = {"url": item.url, "source_id": item.source_id, "sources": [item.source_id],
                           "search_task_id": observation.task_id, "expected_type": str(item.doc_type)}
            if doi := normal_doi((item.identifiers or {}).get("doi")):
                if item.source_id == "S39":
                    read_params["document_ref"] = doi
            effective = ActionProposal(ActionName.READ, target_gap=goal, card_id="READ",
                                       tool="read_document", params=read_params)
            if errors := self.enforcer.check_action(effective, stage="executing", opportunity=opportunity,
                                                     run_id=run.run_id):
                return None, errors[0]
            error = []
            task = self._build_task(effective, run, opportunity, entity, now, rejection=error)
            if task is None:
                return None, error[0] if error else RC.P_DUPLICATE_TASK
            task.params.update(planned_read=True, observation_id=observation.observation_id,
                               candidate_item_id=item.item_id)
        self.store.add_task(task)
        self.store.log_event(run.run_id, "planning", EventType.READ_PLANNED, {
            "task_id": task.task_id, "target_gap": util.public_event_text(goal, 140),
            **{key: task.params[key] for key in ("url", "document_ref", "retained_passages", "source_id")
               if key in task.params},
        }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        return task, ""

    def _execute_retained_read(self, task: QueryTask, run: Run, opportunity: Opportunity,
                               *, now: str) -> ExecutionResult:
        doc_id = task.params["document_ref"]
        observations = self.store.list_observations(run.run_id, opportunity.opportunity_id)
        document = self.store.find_document(doc_id) if doc_id in owned_documents(observations) else None
        text = None
        if document and document.run_id == run.run_id:
            try:
                text = self.store.get_verified_document_text(doc_id)
            except StoreError:
                pass
        refs = (select_retained_passages({"passage_ids": task.params["retained_passages"]}, document, text,
                                          observations, self._reading_budget().max_document_chars, task.target_gap)
                if document and text else ())
        observation = ToolObservation(
            observation_id=util.make_id("OBS", run.run_id, task.task_id, "retained"), run_id=run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id=task.task_id, tool="read_document",
            actual_params={"document_ref": doc_id, "retained_passages": list(refs)},
            status=ObsStatus.OK if refs else ObsStatus.BLOCKED,
            document_ids=(doc_id,) if refs else (), request_count=0,
            stop_reason=None if refs else RC.P_DEPENDENCY_UNMET, created_at=now,
        )
        return ExecutionResult(observation, (document,), {doc_id: text}) if refs else ExecutionResult(observation)

    def _execute_ready_tasks(self, run: Run, opportunity: Opportunity, entity: Entity,
                             round_index: int, *, now: str,
                             errors: list[str]) -> list[Any]:
        if self.cancel_token.cancelled:
            return []
        self._reserve_first_probes(run.run_id, (opportunity,))
        if self.scheduling and self.scheduling.rolling:
            return self._execute_rolling_tasks(run, opportunity, entity, now=now, errors=errors)
        tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        done_ids = {t.task_id for t in tasks if t.status in (TaskStatus.DONE, TaskStatus.SKIPPED)}
        ready = [t for t in tasks if t.status is TaskStatus.QUEUED and not self._is_evidence_followup(t)
                 and all(dep in done_ids for dep in t.depends_on)]
        ready = [t for t in ready if t.task_id not in getattr(self, "_executed_this_round", set())]
        if not ready:
            return []
        skipped: list[QueryTask] = []
        executable: list[QueryTask] = []
        for task in ready:
            sources = tuple(task.sources or ())
            if self._sources_open(run.run_id, sources):
                task.status = TaskStatus.SKIPPED
                task.stop_reason = "SOURCE_CIRCUIT_OPEN"
                task.updated_at = now
                self.store.update_task(task)
                skipped.append(task)
                self.store.log_event(run.run_id, "executing", "source_circuit_skipped", {
                    "task_id": task.task_id, "sources": list(sources),
                }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
                continue
            executable.append(task)
        if skipped:
            errors.append(f"circuit_open_skipped={len(skipped)}")
        if not executable:
            return []
        limit = max(1, int(self.enforcer.concurrent_tasks))
        all_executed: list[Any] = []
        executed_ids: set[str] = set()
        # Concurrency is a per-batch bound, not a per-round cap.  The design's
        # first round requires every planned card to get an observation; without
        # draining all ready batches, Q05/Q06 could remain queued and the report
        # would silently show only the first 2–4 paper searches.
        for _ in executable:
            if self.cancel_token.cancelled:
                break
            tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
            done_ids = {t.task_id for t in tasks
                        if t.status in (TaskStatus.DONE, TaskStatus.SKIPPED)}
            ready = [t for t in tasks if t.status is TaskStatus.QUEUED and not self._is_evidence_followup(t)
                     and t.task_id not in executed_ids
                     and all(dep in done_ids for dep in t.depends_on)]
            if not ready:
                break
            ready.sort(key=lambda task: (task.params.get("q_coverage_rank", float("inf")),
                                         not bool(task.params.get("retained_passages")),
                                         not bool(task.params.get("author_retry")),
                                         not bool(task.params.get("planned_read"))))
            # Each first probe reserves slots by rank. Run it before lower-ranked probes or follow-ups.
            batch = ready[:1] if "q_coverage_rank" in ready[0].params else ready[:limit]
            results = self._execute_tasks(batch, run, opportunity, entity, round_index,
                                          now=now, errors=errors)
            executed_ids.update(task.task_id for task in batch)
            all_executed.extend(results)
        return all_executed

    def _execute_rolling_tasks(
        self, run: Run, opportunity: Opportunity, entity: Entity, *,
        now: str, errors: list[str],
    ) -> list[ExecutionResult]:
        """Fill free logical slots when a task finishes, preserving evidence commit order."""
        all_tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        done_ids = {task.task_id for task in all_tasks if task.status is TaskStatus.DONE}
        proven = {
            obs.task_id: obs
            for obs in self.store.list_observations(run.run_id, opportunity.opportunity_id)
            if obs.task_id in done_ids and obs.status.usable
        }
        queued = [task for task in all_tasks
                  if task.status is TaskStatus.QUEUED and not self._is_evidence_followup(task)]
        queued.sort(key=self._tool_order)
        order = {task.task_id: pos for pos, task in enumerate(queued)}
        by_id = {task.task_id: task for task in queued}
        depths = self._task_depths(queued)
        staged: dict[str, ExecutionResult] = {}
        active: dict[Future[tuple[ExecutionResult | None, Exception | None, int]], QueryTask] = {}
        settings = self.scheduling
        assert settings is not None
        width = max(1, min(self.max_workers, self.enforcer.concurrent_tasks))
        with ThreadPoolExecutor(max_workers=width) as pool:
            while queued or active:
                closed = self.cancel_token.cancelled or self._deadline_reached(run, self.clock())
                if not closed:
                    reserves = self._request_reserves(run, opportunity, entity)
                    ready = [task for task in queued
                             if self._task_inputs_ready(task, done_ids, proven)]
                    first_active = any("q_coverage_rank" in task.params for task in active.values())
                    for task in sorted(ready, key=lambda task: (
                        self._tool_order(task), -depths[task.task_id], order[task.task_id],
                    )):
                        if len(active) >= width:
                            break
                        first = "q_coverage_rank" in task.params
                        if not settings.parallel_first_probes and first_active:
                            if first or not settings.reserve_first_probes:
                                continue
                        queued.remove(task)
                        action = pool.submit(
                            self._attempt_tool, task, run, opportunity, entity, *reserves, now,
                            honor_circuit=True,
                        )
                        active[action] = task
                        first_active = first_active or first
                if not active:
                    break
                finished, _ = wait(active, return_when=FIRST_COMPLETED)
                for action in sorted(finished, key=lambda work: order[active[work].task_id]):
                    task = active.pop(action)
                    result = self._settle_tool_attempt(
                        task, *action.result(), run, errors=errors, now=now,
                    )
                    if result is not None:
                        staged[task.task_id] = result
                        if result.observation.status.usable:
                            proven[task.task_id] = result.observation
        published = set(done_ids)
        remaining = [tid for tid in order if tid in staged]
        results = []
        while remaining:
            ready = next(tid for tid in remaining
                         if published.issuperset(set(by_id[tid].depends_on).intersection(staged)))
            published.add(ready)
            remaining.remove(ready)
            results.append(staged[ready])
        return results

    @staticmethod
    def _tool_order(task: QueryTask) -> tuple[float, bool, bool, bool]:
        return (task.params.get("q_coverage_rank", float("inf")),
                not bool(task.params.get("retained_passages")),
                not bool(task.params.get("author_retry")),
                not bool(task.params.get("planned_read")))

    @staticmethod
    def _task_depths(tasks: Sequence[QueryTask]) -> dict[str, int]:
        """Estimate downstream work by the longest known chain of queued tasks."""
        depths = dict.fromkeys((task.task_id for task in tasks), 0)
        for _ in tasks:
            changed = False
            for task in tasks:
                for dependency in task.depends_on:
                    if dependency in depths and depths[dependency] <= depths[task.task_id]:
                        depths[dependency] = depths[task.task_id] + 1
                        changed = True
            if not changed:
                break
        return depths

    def _task_inputs_ready(
        self, task: QueryTask, done_ids: set[str], proven: Mapping[str, ToolObservation],
    ) -> bool:
        waiting = set(task.depends_on) - done_ids
        origin = task.params.get("search_task_id")
        if task.tool != "read_document" or task.params.get("retained_passages"):
            return not waiting
        if not origin or origin not in task.depends_on:
            return not waiting
        if any(task.params.get(key) for key in (
            "lot_search_task_id", "project_search_task_id", "regional_search_task_id",
            "institution_procurement_search_task_id", "evidence_followup_search_task_id",
        )):
            return not waiting
        url = str(task.params.get("url") or "")
        doi = normal_doi(task.params.get("document_ref"))
        if waiting - {origin} or origin not in proven:
            return False
        return any((url and item.url == url)
                   or (doi and doi == normal_doi(item.identifiers.get("doi") or item.url))
                   for item in proven[origin].items)

    def _protect_paper_original(self, opportunity: Opportunity, tasks: Sequence[QueryTask]) -> bool:
        return (opportunity.track is Track.ACADEMIC and self.adaptive_retrieval_depth
                and full_q_coverage(self.config, opportunity)
                and not getattr(self.registry, "offline_only", False)
                and "S39" in self.config.sources and "read_document" in self.config.policy.tool_allowlist
                and not any((task.params.get("evidence_followup") or {}).get("matched_paper_index")
                            for task in tasks))

    def _matched_paper_read_costs(
        self, run: Run, opportunity: Opportunity, tasks: Sequence[QueryTask],
    ) -> tuple[int, ...]:
        observations = self.store.list_observations(run.run_id, opportunity.opportunity_id)
        if not any((item.identifiers or {}).get("author_affiliation_status") == "matched"
                   for observation in observations for item in observation.items):
            return ()
        originals = self._pending_original_recoveries(run, opportunity, observations, tasks)
        return tuple(item.requests for _, item in originals if item.matched_paper_index)

    def _request_reserves(
        self, run: Run, opportunity: Opportunity, entity: Entity,
    ) -> tuple[int, int]:
        """Protect first probes and one publisher read from optional expansions."""
        if not full_q_coverage(self.config, opportunity):
            return 0, 0
        current = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        options = self._q_first_options(run, opportunity, entity, current, claims)
        missing = {card_id for card_id, sources in options.items() if sources}
        if not self._protect_paper_original(opportunity, current):
            return len(missing), 0
        # Q02 is the first structured paper search. Its staged results become
        # eligible only after the round publishes them to the observation ledger.
        if "Q02" in missing or any(
            task.card_id == "Q02" and task.tool == "search_papers" and task.status is TaskStatus.QUEUED
            and "q_coverage_rank" in task.params for task in current
        ):
            return len(missing), _PAPER_ORIGINAL_MAX_ESTIMATE + _PAPER_INDEX_EXTRA_REQUESTS
        return len(missing), max(self._matched_paper_read_costs(run, opportunity, current), default=0)

    def _sources_open(self, run_id: str, sources: Sequence[str]) -> bool:
        with self._circuit_lock:
            return bool(sources) and all(
                (run_id, str(source)) in self._circuit_sources for source in sources
            )

    def _attempt_tool(
        self, task: QueryTask, run: Run, opportunity: Opportunity, entity: Entity,
        optional_reserve: int, paper_read_reserve: int, now: str, *, honor_circuit: bool = False,
    ) -> tuple[ExecutionResult | None, Exception | None, int]:
        if saved := self.store.staged_tool_result(task.run_id, task.task_id):
            return ExecutionResult(*saved), None, 0
        scope = None
        tracked = getattr(self.registry, "transport_accounting", False)
        if self.scheduling or tracked:
            scope = RequestScope(
                self.store, run.run_id, opportunity.opportunity_id, task.task_id,
                self.scheduling or Scheduling(), self.cancel_token, self._time_remaining,
            )
        binding = request_scope.set(scope)
        ticket = unsent_request.set(None)
        try:
            if scope is not None:
                scope.check()
            else:
                self.cancel_token.check()
            if honor_circuit and self._sources_open(run.run_id, task.sources or ()):
                return None, None, 0
            self.store.log_event(task.run_id, "executing", "tool_call_started", {
                "task_id": task.task_id, "tool": task.tool, "card_id": task.card_id,
                "sources": list(task.sources or ()),
                "query": util.public_event_text((task.params or {}).get("query")),
            }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id,
                now=dispatch_timestamp() if scope else now)
            if optional_reserve or paper_read_reserve or "q_coverage_rank" in task.params:
                params = dict(task.params)
                if "q_coverage_rank" in params:
                    params["q_coverage_reserve"] = max(0, optional_reserve - 1)
                elif optional_reserve:
                    params["q_coverage_optional_reserve"] = optional_reserve
                if paper_read_reserve:
                    if task.card_id == "Q02" and task.tool == "search_papers" and "q_coverage_rank" in params:
                        paper_read_reserve = min(paper_read_reserve, _PAPER_ORIGINAL_MAX_ESTIMATE)
                    params["paper_read_request_reserve"] = paper_read_reserve
                task = replace(task, params=params)
            result = None
            for attempt in range(1, self._max_tool_attempts + 1):
                try:
                    if result is None:
                        if scope is not None:
                            scope.check()
                        if task.params.get("retained_passages"):
                            result = self._execute_retained_read(task, run, opportunity, now=now)
                        else:
                            result = self.registry.execute(task, opportunity, entity, now=now)
                    self.store.stage_tool_result(result.observation, result.documents, result.texts)
                    if scope is not None:
                        scope.log("tool_result_staged", {
                            "observation_id": result.observation.observation_id,
                        })
                    return result, None, attempt
                except (RunCancelled, DispatchDeadlineReached) as exc:
                    if scope is not None:
                        scope.log("tool_dispatch_paused", {
                            "sent_or_unconfirmed": bool(self.store.tool_requests_charged(
                                run.run_id, task.task_id,
                            )),
                            "reason": (RC.S_CANCELLED if isinstance(exc, RunCancelled)
                                       else RC.S_CUTOFF_REACHED),
                        })
                    return None, exc, attempt
                except Exception as exc:
                    charged = result is None and self.store.tool_requests_charged(
                        run.run_id, task.task_id,
                    ) > 0
                    if charged or attempt >= self._max_tool_attempts or self.cancel_token.cancelled:
                        return None, exc, attempt
                    unsent_request.set(None)
        except (RunCancelled, DispatchDeadlineReached) as exc:
            return None, exc, 0
        finally:
            try:
                if tracked:
                    release_unsent_request("tool_ended_before_send")
            finally:
                unsent_request.reset(ticket)
                request_scope.reset(binding)
        raise AssertionError("tool request retry loop exhausted")

    def _settle_tool_attempt(
        self, task: QueryTask, result: ExecutionResult | None, exc: Exception | None,
        attempts: int, run: Run, *, errors: list[str], now: str,
    ) -> ExecutionResult | None:
        if isinstance(exc, RunCancelled):
            self.cancel_token.cancel(exc.reason)
            return None
        if isinstance(exc, DispatchDeadlineReached):
            return None
        if exc is not None:
            errors.append(f"{task.task_id}: {exc}")
            task.status = TaskStatus.FAILED
            task.attempts = int(task.attempts or 0) + 1
            task.last_error = str(exc)[:300]
            task.updated_at = now
            self.store.update_task(task)
        elif result is None:
            task.status = TaskStatus.SKIPPED
            task.stop_reason = "SOURCE_CIRCUIT_OPEN"
            task.updated_at = now
            self.store.update_task(task)
            self.store.log_event(run.run_id, "executing", "source_circuit_skipped", {
                "task_id": task.task_id, "sources": list(task.sources or ()),
                **({OUTCOMES: [{"source": source, "sent": 0, "state": "not_sent"}
                               for source in task.sources]} if self.low_yield_routing else {}),
            }, opportunity_id=task.opportunity_id, task_id=task.task_id, now=now)
            return None
        with self._circuit_lock:
            for source in task.sources or ():
                key = (run.run_id, str(source))
                if exc is None:
                    self._source_failures.pop(key, None)
                    self._circuit_sources.discard(key)
                else:
                    failures = self._source_failures.get(key, 0) + 1
                    self._source_failures[key] = failures
                    if failures >= self._circuit_threshold:
                        self._circuit_sources.add(key)
        if exc is not None:
            sent = self._route_sent_counts(task) if self.low_yield_routing else Counter()
            self.store.log_event(run.run_id, "executing", "tool_error", {
                "task_id": task.task_id, "tool": task.tool, "error": str(exc)[:300],
                "error_type": type(exc).__name__, "attempts": task.attempts,
                "executor_attempts": attempts, "sources": list(task.sources or ()),
                "request_outcome_unknown": bool(self.store.tool_requests_charged(
                    run.run_id, task.task_id,
                ) and not self.store.has_staged_tool_result(run.run_id, task.task_id)),
                **({OUTCOMES: [
                    {"source": source, "sent": sent[source],
                     "state": "limited" if sent[source] else "not_sent"}
                    for source in dict.fromkeys((*task.sources, *sent))
                ]} if self.low_yield_routing else {}),
            }, opportunity_id=task.opportunity_id, task_id=task.task_id, now=now)
        return result

    def _execute_tasks(
        self, tasks: Sequence[QueryTask], run: Run, opportunity: Opportunity, entity: Entity,
        round_index: int, *, now: str, errors: list[str],
    ) -> list[ExecutionResult]:
        if not tasks:
            return []
        reserves = self._request_reserves(run, opportunity, entity)

        def attempt(task: QueryTask) -> tuple[ExecutionResult | None, Exception | None, int]:
            return self._attempt_tool(task, run, opportunity, entity, *reserves, now)

        if len(tasks) > 1 and self.max_workers > 1:
            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(tasks))) as pool:
                outcomes = list(pool.map(attempt, tasks))
        else:
            outcomes = [attempt(task) for task in tasks]
        executed = []
        for task, outcome in zip(tasks, outcomes):
            result = self._settle_tool_attempt(task, *outcome, run, errors=errors, now=now)
            if result is not None:
                executed.append(result)
        return executed

    def _followup_search_tasks(self, executions: Sequence[Any], run: Run,
                               opportunity: Opportunity, entity: Entity, *,
                               now: str) -> list[QueryTask]:
        """Promote explicit identifiers and verified original text into targeted searches."""
        if opportunity.track.value == "industry":
            return (self._procurement_followup_tasks(executions, run, opportunity, entity, now=now)
                    if executions else [])
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        limit = min(2, budget.requests_remaining)
        if limit <= 0:
            return []
        names = [entity.canonical_name, *entity.aliases]
        normalized_names = {util.norm_for_match(name) for name in names if name}
        seeds: dict[str, dict[str, str]] = {}
        author_aliases: dict[str, str] = {}
        from ..evidence.academic_originals import academic_profile_has_subject, university_original_matches

        for execution in executions:
            for document in getattr(execution, "documents", ()):
                if (document.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis":
                    continue
                if (document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                        or document.publish_date and document.publish_date > run.cutoff_date
                        or util.official_cn_domain_rank(document.url) >= 3):
                    continue
                text = execution.texts.get(document.document_id, "")
                if (document.publish_date or (academic_profile_has_subject(document, text, entity)
                        and university_original_matches(document, text, entity, self.config))):
                    if alias := extract_bilingual_author_name(text, entity.canonical_name, (entity.primary_unit,)):
                        author_aliases[alias] = document.document_id
                if not document.publish_date:
                    continue
                unit = util.norm_for_match(entity.primary_unit or "")
                if (document.source_id != "S33" and
                        (not unit or unit not in util.norm_for_match(f"{document.title} {text}"))):
                    continue
                for row in (document.identifiers or {}).get("project_rows", ()):
                    institution = util.norm_for_match(str(row.get("institution") or ""))
                    if row.get("funding") or (institution and unit not in institution):
                        continue
                    leaders = re.split(r"[、，,；;/&]+", row.get("leader", ""))
                    if not any(util.norm_for_match(leader) in normalized_names for leader in leaders):
                        continue
                    title = str(row.get("title") or "").strip()
                    if len(title) >= 8:
                        seeds.setdefault(title, {"project_title": title, "grant_program": row.get("program", ""),
                                                 "award_year": row.get("year", ""),
                                                 "origin_document_id": document.document_id})
            observation = getattr(execution, "observation", None)
            if observation is None:
                continue
            for item in (getattr(observation, "items", ()) or ()):
                if str(getattr(item, "source_id", "")) != "S29":
                    continue
                text = f"{getattr(item, 'title', '')} {getattr(item, 'snippet', '')}"
                for clause in re.split(r"[。；;！？!?\n]+", text):
                    if not any(name and name.casefold() in clause.casefold() for name in names):
                        continue
                    matches = util.distinct_ordered(re.findall(
                        r"(?<![0-9A-Za-z])(?:[12]\d{3}[A-Z]{2,4}\d{3,6}|\d{8})(?![0-9A-Za-z])",
                        clause))
                    if len(matches) != 1:
                        continue
                    identifier = matches[0]
                    if identifier.isdigit() and not re.search(r"项目(?:编号|号)|课题(?:编号|号)|批准号", clause):
                        continue
                    seeds.setdefault(identifier, {})
        opportunity_tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        tasks: list[QueryTask] = []
        index_miss = False
        paper_sources = tuple(sid for sid in ("S03", "S04") if sid in self.config.sources)
        if paper_sources and not getattr(self.registry, "offline_only", False):
            history = self.store.list_observations(run.run_id, opportunity.opportunity_id)
            domain_proofs = verified_institution_domains(
                self.store, run.run_id, opportunity.opportunity_id, entity.primary_unit,
                self.config.policy, cutoff=run.cutoff_date,
            ) if "S03" in paper_sources else {}
            recovery = choose_institution_retry(entity, opportunity_tasks, history, domain_proofs)
            index_miss = (
                self.low_yield_routing
                and RouteHistory(opportunity, opportunity_tasks, history).index_miss()
            )
            retry = recovery or (None if index_miss else choose_author_retry(
                entity, opportunity_tasks, history, author_aliases.items(),
                attempts_max=self.enforcer.card_attempts_max,
            ))
            if retry:
                prior = next(task for task in opportunity_tasks if task.task_id == retry.retry_of)
                goal = ("用同一机构的已核官方域名恢复作者检索" if recovery
                        else "作者检索未取得有效成果，换一种署名在原单位范围补查")
                task = self._queue_targeted_followup(
                    run, opportunity, "Q02", f"institution:{retry.author_name}" if recovery else retry.author_name,
                    retry.author_name, ("S03",) if recovery else paper_sources,
                    {"author_name": retry.author_name, "institution": entity.primary_unit,
                     "origin_document_id": retry.origin_document_id},
                    goal, now=now, retry_of=prior, retry_method=retry.method)
                if task is not None:
                    tasks.append(task)
        if (not tasks and not index_miss
                and len(author_aliases) == 1 and (budget.cards_remaining > 0
                or any(task.card_id == "Q02" for task in opportunity_tasks))
                and sum(task.card_id == "Q02" for task in opportunity_tasks) < self.enforcer.card_attempts_max):
            alias, document_id = next(iter(author_aliases.items()))
            if paper_sources:
                task = self._queue_targeted_followup(
                    run, opportunity, "Q02", alias, alias, paper_sources,
                    {"author_name": alias, "institution": entity.primary_unit, "origin_document_id": document_id},
                    "按官方双语原件署名补查论文", now=now)
                if task is not None:
                    tasks.append(task)
        if len(tasks) < limit and (budget.cards_remaining > 0 or any(task.card_id == "Q02" for task in opportunity_tasks)):
            methods = self._queue_open_paper_methods(run, opportunity, now=now)
            if methods is not None:
                tasks.append(methods)
        # Prefer a registered original over the general index if the time budget can only cover one follow-up.
        exact_grants = {util.norm_for_match(seed["identifier"]).casefold()
                        for pending in opportunity_tasks
                        if (seed := pending.params.get("evidence_followup"))
                        and seed["kind"] in {"project_number", "official_project"}}
        for identifier, filters in sorted(seeds.items(), key=lambda pair: (
                not supports_grant_program(pair[1].get("grant_program", "")), bool(pair[1]))):
            if len(tasks) >= limit:
                break
            if (not any(task.card_id == "Q05" for task in (*opportunity_tasks, *tasks))
                    and self.enforcer.budget(run.run_id, opportunity.opportunity_id).cards_remaining <= 0):
                break
            if util.norm_for_match(identifier).casefold() in exact_grants:
                continue
            query = f'"{identifier}" {entity.canonical_name}'
            sources = (("S38", "S29") if "S38" in self.config.sources
                       and supports_grant_program(filters.get("grant_program", "")) else ("S29",))
            task = self._queue_targeted_followup(run, opportunity, "Q05", identifier, query, sources,
                {**filters, "author_name": entity.canonical_name, "institution": entity.primary_unit},
                "按原件题名或公告编号复核资助原件", now=now)
            if task is not None:
                tasks.append(task)
        return tasks

    @staticmethod
    def _is_evidence_followup(task: QueryTask) -> bool:
        return bool(task.params.get("evidence_followup") or task.params.get("evidence_followup_search_task_id"))

    def _has_scoped_academic_window(self, opportunity: Opportunity) -> bool:
        return any(child.parent_opportunity_id == opportunity.opportunity_id and
                   child.opportunity_type == "procurement_lot" and child.window_status is not WindowStatus.UNKNOWN
                   for child in self.store.list_opportunities(opportunity.run_id, track="academic"))

    def _evidence_followup_specs(self, run: Run, opportunity: Opportunity, entity: Entity,
                                 observations: Sequence[ToolObservation]):
        """Compile attributed, original-grounded records into narrow search tasks."""
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        cooperative_papers = {claim.document_id for claim in claims
                              if claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT
                              and COOPERATIVE_PAPER_TASK_REASON in claim.reasons}
        scoped_direction_papers = {claim.document_id for claim in claims
                                   if claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT
                                   and claim.judgment_key in {"DIR-IDENTITY", "DIR-PARTIAL"}}
        related_papers = scoped_direction_papers | cooperative_papers
        matched_dois = {doi for obs in observations if obs.run_id == run.run_id and obs.opportunity_id == opportunity.opportunity_id
                        for item in obs.items
                        if item.source_id in {"S03", "S04", "S31", "S32"}
                        and indexed_paper_author_matches(item, entity)
                        and (doi := normal_doi(item.identifiers.get("doi")))}
        procurement = {}
        cutoff = util.parse_date(run.cutoff_date)
        procurement_months = int(self.config.thresholds.get("time_windows.procurement_priority_months", 12))
        papers = []
        need_cues = {}
        work = []
        program_leads = {}
        funding = {}
        funding_dois: dict[str, set[str]] = {}
        resource_foci = {}
        equipment_window_foci = {}
        funded_research = {}
        seen_originals = set()
        documents = self._documents(run.run_id)
        verified_grants = {str(doc.identifiers["grant_followup_reference"]).casefold() for claim in claims
                           if claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT
                           and claim.dimension == Dimension.PURCHASING_POWER and (claim.validated_anchor or 0) >= 3
                           and (doc := documents.get(claim.document_id)) is not None
                           and (doc.identifiers or {}).get("grant_followup_reference")}
        observed_grant_searches = {obs.task_id for obs in observations if obs.tool == "search_records"}
        current_tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        empty_routes = exhausted_grant_routes(
            current_tasks, observations, self.enforcer.card_attempts_max,
        )
        open_gaps = self.store.list_gaps(opportunity.opportunity_id, run.run_id, status="open")
        open_cards = {card for gap in open_gaps for card in gap.suggested_cards}
        open_dimensions = {gap.dimension.value for gap in open_gaps if gap.dimension}
        if (
            ("Q02" in open_cards or open_dimensions.intersection({"direction", "integration"}))
            and not self._sources_open(run.run_id, ("S39",))
        ):
            yield from archive_followups(
                run, opportunity, entity, self.config, current_tasks, observations, documents,
            )
        if (self.low_yield_routing
                and ("Q02" in open_cards
                    or open_dimensions.intersection({"direction", "integration"}))
                and (byline := official_byline_route(
                    run, opportunity, entity, self.config, current_tasks, observations, documents,
                    self._route_original_text,
                ))):
            question = "沿同单位官方原件的英文署名查初始索引未返回的论文，复核作者单位与实物方法"
            yield "Q02", byline.source, question, byline.author, {
                "kind": ALIAS_ROUTE, "stage": "byline_discovery",
                "origin_document_id": byline.document_id, "identifier": byline.author,
                "route_reason": "连续索引低收益，换用同机会当前官方原件中的直接双语署名",
                "target_dimensions": ("direction", "integration"),
            }, {"filters": {"author_name": byline.author, "institution": entity.primary_unit,
                             "origin_document_id": byline.document_id}}
        role_fields: dict[str, bool] = {}
        for observation in reversed(observations):
            reading = observation.article_reading or {}
            if not reading.get("inspected_passages"):
                continue
            for doc_id in cooperative_papers.intersection(observation.document_ids):
                role_fields.setdefault(doc_id, any(
                    field.get("document_id") == doc_id and field.get("field") == "role"
                    for field in reading.get("missing_fields", ())))
        if any(role_fields.values()):
            open_cards.add("Q03")

        def register_need_lead(lead: Mapping[str, str], *, from_review: bool = False) -> None:
            card = self.config.cards.get(lead.get("q_card", ""))
            if card is None or not (
                card.card_id in open_cards
                or from_review and open_dimensions.intersection(self._card_dimensions(card.card_id))
            ):
                return
            sources = ("S29", "S40", "S03") if from_review else ("S29", "S40")
            source = next((sid for sid in sources if sid in card.source_ids and sid in self.config.sources), None)
            if source:
                need_cues.setdefault(card.card_id, (source, lead, from_review))

        for lead in self._saved_evidence_review(run.run_id, opportunity.opportunity_id).get("need_leads", ()):
            if (lead.get("kind") == PAPER_NEED_LEAD and (document := documents.get(lead["document_id"]))
                    and document.run_id == run.run_id
                    and (not document.publish_date or document.publish_date <= run.cutoff_date)
                    and paper_need_quote(document, self.store.get_document_text(document.document_id) or "",
                                         lead.get("quote"), lead["value"])):
                register_need_lead(lead, from_review=True)

        observations_by_task = {obs.task_id: obs for obs in observations}
        checked_platforms = {
            proof.get("identifier") for task in current_tasks if task.sources == ("S40",)
            and (proof := task.params.get("evidence_followup", {})).get("kind") in {
                "instrument_model", "instrument_name", "testing_lab", "test_method", "paper_instrument_topic",
            }
            and (search := observations_by_task.get(task.task_id)) is not None
            and (not search.status.usable or not search.items
                 or any(not read.status.usable or not read.document_ids for linked in current_tasks
                        if linked.params.get("evidence_followup_search_task_id") == task.task_id
                        and (read := observations_by_task.get(linked.task_id)) is not None))
        }
        tried_grants = {str(proof["identifier"]).casefold() for task in current_tasks
                        if task.task_id in observed_grant_searches
                        and (proof := task.params.get("evidence_followup", {})).get("funding_acknowledgment")
                        and proof.get("stage") in (None, "grant_issuer")}
        tried_grant_fallbacks = {str(proof["identifier"]).casefold() for task in current_tasks
                                 if (proof := task.params.get("evidence_followup", {})).get("funding_acknowledgment")
                                 and proof.get("stage") == "grant_institution"
                                 and proof.get("exact_number_institution") is True}
        campus_attempts = {str(proof["identifier"]).casefold(): task.task_id for task in current_tasks
                           if (proof := task.params.get("evidence_followup", {})).get("funding_acknowledgment")
                           and proof.get("stage") == "grant_campus"}
        observed_tasks = {obs.task_id for obs in observations}
        funding_papers = set()
        campus_proofs = verified_faculty_campuses(observations, documents, self.store.get_document_text,
                                                 entity=entity, config=self.config, cutoff=run.cutoff_date)
        funding_card = self.config.cards.get("Q05")
        campus_document_id = ""
        remaining_requests = self.enforcer.budget(run.run_id, opportunity.opportunity_id).requests_remaining
        if tried_grants and funding_card and remaining_requests >= 2:
            grant_campuses = verified_grant_campuses(observations, documents, self.store.get_document_text,
                entity=entity, config=self.config, cutoff=run.cutoff_date)
            campus_document_id = next(iter(grant_campuses.values()), "")
        can_follow_campus_links = (bool(campus_document_id) and remaining_requests >= 4
                                   and "S33" in self.config.sources and "S33" in funding_card.source_ids)
        project_window_open = (opportunity.window_status is WindowStatus.UNKNOWN and not opportunity.project_ref
                               and not self._has_scoped_academic_window(opportunity))
        window_tasks = [task for task in self.store.list_tasks(opportunity.opportunity_id, run.run_id)
                        if (task.params.get("evidence_followup") or {}).get("kind") in _ACADEMIC_WINDOW_ROUTES
                        ] if project_window_open else []
        for observation in observations:
            for document_id in observation.document_ids:
                document = documents.get(document_id)
                if (document is None or document.run_id != run.run_id
                        or (document.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"
                        or (document.publish_date and document.publish_date > run.cutoff_date)):
                    continue
                original = self.store.get_document_text(document_id) or ""
                doi = normal_doi((document.identifiers or {}).get("doi"))
                attributed_paper = document.doc_type is DocType.PAPER and (
                    document_id in related_papers or doi in matched_dois)
                if (attributed_paper and observation.tool == "read_document" and document.publish_date
                        and document_id not in funding_papers):
                    funding_papers.add(document_id)
                    for seed in paper_funding_seeds(document, original):
                        key = seed.identifier.casefold()
                        priority = grant_lead_priority(seed, document, entity)
                        if doi and priority != 2:
                            funding_dois.setdefault(key, set()).add(doi)
                        if key not in funding or priority < funding[key][0]:
                            funding[key] = priority, document_id, doi, seed, False
                for lead in (observation.article_reading or {}).get("leads", ()):
                    if (lead.get("document_id") != document_id
                            or not paper_need_quote(document, original, lead.get("quote"), lead.get("value"))):
                        continue
                    if lead.get("kind") == PAPER_NEED_LEAD:
                        register_need_lead(lead)
                    elif attributed_paper and document.access_level is AccessLevel.ABSTRACT:
                        papers.append(lead)
                if document.access_level is AccessLevel.ABSTRACT:
                    continue
                if document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT):
                    continue
                if observation.tool == "read_document":
                    for seed in profile_funding_seeds(document, original, entity=entity, config=self.config,
                                                      cutoff=run.cutoff_date):
                        key = seed.identifier.casefold()
                        if key not in funding or not funding[key][4]:
                            funding[key] = 0, document_id, "", seed, True
                    if "S29" in self.config.sources:
                        for seed in academic_funding_programs(
                                document, original, entity=entity, opportunity=opportunity,
                                config=self.config, cutoff=run.cutoff_date):
                            prior = program_leads.get(seed.identifier)
                            if prior is None or seed.award_year > prior[1].award_year:
                                program_leads[seed.identifier] = document_id, seed
                if not document.publish_date:
                    continue
                if observation.tool == "read_document" and document_id not in seen_originals:
                    seen_originals.add(document_id)
                    reference = str((document.identifiers or {}).get("grant_followup_reference") or "")
                    if reference and (quote := funded_research_owner(document, original, reference, entity)):
                        funded_research.setdefault(reference.casefold(), (document_id, reference, quote))
                    if attributed_paper:
                        if focus := paper_instrument_topic(document, original):
                            topic, citation = focus
                            is_title = citation == document.title
                            line = original[:original.find(citation)].count("\n") + 1 if not is_title else None
                            locator = f"正文第 {line} 行" if line else "论文题名"
                            if topic not in resource_foci or not is_title and resource_foci[topic][3] == "论文题名":
                                resource_foci[topic] = document_id, doi, citation, locator
                            if not is_title and document_id in scoped_direction_papers:
                                equipment_window_foci.setdefault(topic, (document_id, doi, citation, locator))
                    if "S29" in self.config.sources:
                        work.extend((document_id, seed) for seed in academic_work_seeds(
                            document, original, entity=entity, opportunity=opportunity,
                            config=self.config, cutoff=run.cutoff_date, verified_campuses=campus_proofs))
                    anchor = institution_procurement_anchor(document, original, entity=entity, opportunity=opportunity,
                                                            config=self.config, verified_campuses=campus_proofs)
                    if anchor:
                        published = util.parse_date(document.publish_date)
                        recent = (not (cutoff and published)
                                  or util.in_window(published, cutoff, procurement_months))
                        stages = academic_procurement_followup_stages(
                            anchor.title, original, entity, within_priority_window=recent,
                        )
                        lot = tuple(util.norm_for_match(value).casefold()
                                    for value in (anchor.buyer, anchor.project_ref, anchor.lot_ref))
                        previous = procurement.get(lot)
                        if (previous is None or (anchor.publish_date, "outcome" not in stages) >
                                (previous[1].publish_date, "outcome" not in previous[2])):
                            procurement[lot] = (document_id, anchor, stages, original)
                if attributed_paper:
                    for lead in (observation.article_reading or {}).get("leads", ()):
                        quote = str(lead.get("quote") or "")
                        value = str(lead.get("value") or "")
                        if (lead.get("document_id") == document_id and 2 <= len(value) <= 100
                                and util.find_quote(quote, original).found
                                and util.find_quote(value, quote).found):
                            papers.append(lead)

        # Research already tied to the target comes before institution-wide notices.
        for document_id, seed in sorted(work, key=lambda record: (
                record[1].kind != "official_project",
                -(util.parse_date(documents[record[0]].publish_date) or _dt.date.min).toordinal())):
            provenance = {"origin_document_id": document_id, "identifier": seed.identifier,
                          "kind": seed.kind, "quotes": [seed.quote], "lines": [seed.line],
                          "site": seed.site, "institution": seed.institution}
            filters = {"origin_document_id": document_id, "author_name": seed.person,
                       "institution": seed.institution}
            if seed.kind == "official_project":
                filters.update(project_title=seed.project_title, grant_program=seed.grant_program,
                               award_year=seed.award_year)
                query = " ".join(part for part in (f'"{seed.project_title}"', f'"{seed.person}"',
                                 seed.grant_program, seed.award_year, "立项 拨款 设备费 采购") if part)
                yield "Q05", "S29", "核对官方公布项目的正式立项、拨款及设备科目", query, provenance, {"filters": filters}
                if project_window_open and "Q14" in self.config.cards:
                    for stage, question in (("title", "按具名项目核对设备预算和采购公告"),
                                            ("team", "从使用方入口查课题组关联的采购公告和合同")):
                        window_proof = {**provenance, "kind": "project_procurement", "stage": stage,
                                        "campus_evidence_ids": list(campus_proofs.values()),
                                        "target_dimensions": ("willingness", "purchasing_power")}
                        yield "Q14", "S29", question, project_procurement_query(
                            seed.project_title, seed.person, seed.institution, stage), window_proof, {}
                    if (len(window_tasks) == 2 and "Q27" in self.config.cards
                            and all(task.params["evidence_followup"]["identifier"] == seed.identifier
                                    for task in window_tasks)):
                        for notice_title, pointer in procurement_original_leads(
                                observations, window_tasks, seed.identifier, seed.institution):
                            yield "Q27", "S29", "按明确采购标题回读正式发布方公告或合同", (
                                f'"{notice_title}" 采购公告 合同公告'), {
                                **provenance, "kind": "procurement_original", "stage": "issuer",
                                "notice_title": notice_title, "reference_observation_id": pointer,
                                "campus_evidence_ids": list(campus_proofs.values()),
                                "target_dimensions": ("willingness", "purchasing_power"),
                            }, {}
            elif seed.kind == "field_trial":
                query = f'"{seed.site}" "{seed.field_code}" {seed.person} 试验报告 参研单位 试样 材料检测'
                yield "Q03", "S29", "按现场标识复核参研主体、试样和材料检测环节", query, provenance, {"filters": filters}

        unit = entity.primary_unit or opportunity.execution_unit
        name = entity.canonical_name
        if (project_window_open and entity.primary_unit and campus_proofs and "S29" in self.config.sources
                and (window_card := self.config.cards.get("Q14")) and "S29" in window_card.source_ids
                and not any((task.params.get("evidence_followup") or {}).get("kind") == "paper_procurement"
                            for task in current_tasks)):
            for topic, (document_id, doi, quote, locator) in equipment_window_foci.items():
                query = f'"{unit}" "{topic}" 设备采购 招标 使用单位'
                yield "Q14", "S29", "沿已核论文技术检索采购原件并查明实际使用方", query, {
                    "origin_document_id": document_id, "identifier": topic, "doi": doi,
                    "kind": "paper_procurement", "stage": "equipment", "quotes": [quote],
                    "locator": locator, "target_dimensions": ("willingness", "purchasing_power"),
                }, {}

        grant_budget = grant_followup_budget(
            current_tasks, observations, self.store.list_events(
                run.run_id, opportunity_id=opportunity.opportunity_id,
            ), run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
            attempts=self.enforcer.card_attempts_max,
        ) if funding or any(lead["kind"] == "project_number" for lead in papers) else None
        protected_grants = set()
        paused_grants = set()
        if grant_budget and grant_budget.paused:
            fresh = grant_budget.fresh_document_ids
            prior_dois = {
                normal_doi(doc.identifiers.get("doi")) for obs in observations
                if obs.run_id == run.run_id and obs.opportunity_id == opportunity.opportunity_id
                and obs.tool == "read_document" and obs.status.usable
                for doc_id in obs.document_ids if doc_id not in fresh
                and (doc := documents.get(doc_id)) is not None and doc.doc_type is DocType.PAPER
            }
            fresh_papers = {
                doc_id for doc_id in fresh if (doc := documents.get(doc_id)) is not None
                and doc.doc_type is DocType.PAPER and cutoff
                and util.in_window(util.parse_date(doc.publish_date), cutoff,
                                   self.config.thresholds.project_window_months)
                and (not (doi := normal_doi(doc.identifiers.get("doi"))) or doi not in prior_dois)
            }
            protected_grants.update(key for key, row in funding.items() if row[1] in fresh_papers)
            project_dois = {key: set(dois) for key, dois in funding_dois.items()}
            for lead in papers:
                if lead["kind"] != "project_number":
                    continue
                key, doc_id = lead["value"].casefold(), lead["document_id"]
                if doc_id in fresh_papers:
                    protected_grants.add(key)
                if doi := normal_doi(documents[doc_id].identifiers.get("doi")):
                    project_dois.setdefault(key, set()).add(doi)
            protected_grants.update(key for key, dois in project_dois.items() if len(dois) > 1)

        if funding_card and "S29" in funding_card.source_ids and "S29" in self.config.sources:
            for document_id, seed in sorted(program_leads.values(), key=lambda row: row[1].award_year,
                                            reverse=True):
                provenance = {"origin_document_id": document_id, "identifier": seed.identifier,
                              "kind": seed.kind, "quotes": [seed.quote], "lines": [seed.line],
                              "target_dimensions": ("purchasing_power",)}
                if seed.award_year:
                    provenance["award_year"] = seed.award_year
                query = funding_program_lookup_query(name, unit, seed.identifier, seed.award_year)
                yield "Q05", "S29", "沿原文资助类别查同一学者的具名项目与获批公告", query, provenance, {}
            # A recurring code in distinct attributed papers is a better lookup hint.
            # Multiple copies of one DOI must not promote a code or establish ownership.
            ordered = sorted(funding, key=lambda k: (
                funding[k][0], -max(1, len(funding_dois.get(k, ()))),
            ))
            for key in ordered:
                priority, document_id, doi, seed, from_profile = funding[key]
                publisher = ""
                if self.config.thresholds.get("qualification.official_grant_routing", False):
                    publisher = paper_grant_publisher(seed, self.config, entity)
                doi_count = len(funding_dois.get(key, ()))
                weak = priority == 1 and doi_count <= 1
                skip_issuer = weak and ("grant_issuer", publisher) in empty_routes
                is_retry = key in tried_grants or skip_issuer or key in campus_attempts
                if (priority == 2 or key in verified_grants or key in tried_grant_fallbacks
                        or (key in campus_attempts and campus_attempts[key] not in observed_tasks)
                        or (is_retry and not (name and unit))):
                    continue
                if grant_budget and grant_budget.paused and weak and key not in protected_grants:
                    paused_grants.add(key)
                    continue
                empty_doc_grants = sum(
                    1 for t in current_tasks
                    if t.card_id == "Q05"
                    and (t.params.get("filters") or {}).get("origin_document_id") == document_id
                    and (obs := observations_by_task.get(t.task_id)) is not None
                    and not obs.items and not obs.document_ids
                )
                if empty_doc_grants >= 2:
                    paused_grants.add(key)
                    continue
                exact_query = f'"{seed.identifier}"'
                gap = ("回查校方经费表，核对同一行的项目号、负责人、依托单位和金额"
                       if is_retry else "按资助号查获批项目、负责人和依托单位")
                provenance = {
                    "origin_document_id": document_id, "identifier": seed.identifier, "doi": doi,
                    "kind": "project_number", "quotes": [seed.quote], "lines": [seed.line],
                    "locator": seed.locator, "funding_acknowledgment": True,
                    "grant_priority": priority, "target_dimensions": ("purchasing_power",),
                    "stage": "grant_institution" if is_retry else "grant_issuer",
                }
                if from_profile:
                    provenance["funding_profile"] = True
                if doi_count > 1:
                    provenance["distinct_paper_count"] = doi_count
                if skip_issuer and key not in tried_grants:
                    provenance["skipped_empty_issuer"] = True
                if (is_retry and can_follow_campus_links and key not in campus_attempts
                        and not (weak and ("grant_campus", campus_document_id) in empty_routes)):
                    yield "Q05", "S33", "沿已核教师主页查依托单位的同号资助公示", exact_query, {
                        **provenance, "stage": "grant_campus",
                        "campus_document_id": campus_document_id,
                    }, {}
                else:
                    if is_retry:
                        if weak and ("grant_institution", campus_document_id) in empty_routes:
                            continue
                        query = f'{exact_query} "{name}" "{unit}" 科研项目 基金 立项 资助'
                        provenance["exact_number_institution"] = True
                        if campus_document_id:
                            provenance["campus_document_id"] = campus_document_id
                    else:
                        query = exact_query
                        if publisher:
                            provenance["publisher_host"] = publisher
                    yield "Q05", "S29", gap, query, provenance, {
                        "filters": {"origin_document_id": document_id},
                    }

        if "S40" in self.config.sources and unit and name:
            for document_id, reference, quote in funded_research.values():
                issued = f'"{unit}" "{name}" "{reference}"'
                for kind, topic, terms in (
                    ("grant_equipment_budget", "equipment_budget", "设备费 预算明细 仪器购置"),
                    ("grant_shared_instrument", "shared_instrument", "共享仪器 预约 送样 使用记录"),
                ):
                    yield "Q04", "S40", "查已核负责人项目的设备与使用原件", f"{issued} {terms}", {
                        "origin_document_id": document_id, "identifier": reference, "kind": kind, "quotes": [quote],
                    }, {"filters": {"academic_evidence_topic": topic}}
            exact_equipment_docs = {lead["document_id"] for lead in papers
                                    if lead["kind"] in {"instrument_name", "instrument_model", "testing_lab"}}
            for topic, (document_id, doi, quote, locator) in resource_foci.items():
                if document_id in exact_equipment_docs:
                    continue
                query = f'"{unit}" "{name}" "{topic}" 上机记录 委托测试 送样 台账'
                yield "Q04", "S40", "按论文已定位技术找具名执行方和同一平台的上机或委托原件", query, {
                    "origin_document_id": document_id, "identifier": topic, "doi": doi,
                    "kind": "paper_instrument_topic", "quotes": [quote], "locator": locator,
                    "target_dimensions": ("integration",),
                    **({"stage": "measured_platform"} if locator != "论文题名" else {}),
                }, {"filters": {"academic_evidence_topic": "shared_instrument"}}

        for card_id, (source, lead, from_review) in need_cues.items():
            value = lead["value"]
            card = self.config.cards[card_id]
            provenance = {"origin_document_id": lead["document_id"], "identifier": value,
                          "kind": "paper_gap_lead", "quotes": [lead["quote"]], "locator": lead.get("locator", "论文")}
            if from_review:
                provenance["review_lead"] = True
            if source == "S03":
                publication = util.parse_date(documents[lead["document_id"]].publish_date)
                if publication and cutoff and publication >= cutoff:
                    continue
                filters = {"author_name": discovery_pinyin_name(name) or name, "institution": unit,
                           "to_publication_date": run.cutoff_date, "academic_material_topic": value}
                if publication:
                    filters["from_publication_date"] = (publication + _dt.timedelta(days=1)).isoformat()
                provenance["stage"] = "research_continuation"
                yield card_id, source, lead["verify_next"], value, provenance, {"filters": filters}
                continue
            targets = ("在研项目 立项 课题 年度进展" if "PUR-PROJECT-FUND" in card.judgment_keys
                       else "实验室 实验 记录")
            query = f'"{entity.canonical_name}" "{entity.primary_unit}" "{value}" {targets}'
            yield card_id, source, lead["verify_next"], query, provenance, {}

        priorities = {"project_number": 0, "instrument_model": 1, "instrument_name": 2,
                      "testing_lab": 3, "test_method": 4}
        for lead in sorted(papers, key=lambda item: priorities.get(item["kind"], 99)):
            kind = lead["kind"]
            value = lead["value"]
            provenance = {"origin_document_id": lead["document_id"], "identifier": value,
                          "doi": lead.get("doi", ""), "kind": kind, "quotes": [lead["quote"]],
                          "locator": lead.get("locator", ""), "section": lead.get("section", "")}
            filters = {"author_name": entity.canonical_name, "institution": entity.primary_unit,
                       "origin_document_id": lead["document_id"]}
            if (kind == "project_number" and value.casefold() not in funding and "S29" in self.config.sources
                    and re.fullmatch(r"[A-Za-z0-9][-A-Za-z0-9/_.]{3,39}", value)):
                if (grant_budget and grant_budget.paused
                        and value.casefold() not in protected_grants):
                    paused_grants.add(value.casefold())
                    continue
                query = f'"{value}" "{entity.canonical_name}" {entity.primary_unit} 立项 拨款 设备费 采购'
                yield "Q05", "S29", "按原文资助编号复核立项、拨款和设备科目", query, provenance, {"filters": filters}
            elif kind in priorities and kind != "project_number" and "S40" in self.config.sources:
                query = f'"{entity.primary_unit}" "{entity.canonical_name}" "{value}" 上机记录 委托测试 送样 台账'
                filters["academic_evidence_topic"] = "shared_instrument"
                provenance["target_dimensions"] = ("integration",)
                yield "Q04", "S40", "按论文方法原文追溯具名执行人、测试平台及运行记录", query, provenance, {"filters": filters}

        if paused_grants and grant_budget:
            self.store.log_event(run.run_id, "planning", EventType.EVIDENCE_FOLLOWUP_RESULT, {
                "card_id": "Q05", "status": "paused", "reason": "q05_cross_route_empty",
                "consecutive_empty_projects": grant_budget.empty_count,
                "empty_threshold": grant_budget.threshold, "paused_projects": len(paused_grants),
            }, opportunity_id=opportunity.opportunity_id, now=self.clock())

        if "Q03" in open_cards and "S29" in self.config.sources:
            for document_id, value, quote, locator in (
                    *((lead["document_id"], lead["value"], lead["quote"], lead.get("locator", ""))
                      for lead in papers if lead["kind"] in priorities and lead["kind"] != "project_number"),
                    *((doc_id, value, quote, locator) for value, (doc_id, _, quote, locator) in resource_foci.items())):
                if value not in checked_platforms:
                    continue
                query = f'"{entity.canonical_name}" "{entity.primary_unit}" "{value}" 实验平台 使用记录 作者贡献'
                yield "Q03", "S29", "从公开任职单位和团队的原件复核论文实验执行方", query, {
                    "origin_document_id": document_id, "identifier": value, "kind": "paper_method_original",
                    "quotes": [quote], "locator": locator,
                }, {}

        for stage, terms, gap in (
                ("outcome", "成交 中标 更正 重招", "复核同一标包的结果、变更与采购窗口"),
                ("fulfillment", "合同 验收 使用单位 计量 运行", "复核同一标包的合同、验收与使用单位")):
            if "S29" not in self.config.sources:
                break
            for document_id, anchor, stages, original in procurement.values():
                if stage not in stages:
                    continue
                quotes = [anchor.project_quote, anchor.buyer_quote, *filter(None, (anchor.lot_quote,))]
                lines = [original.count("\n", 0, original.index(quote)) + 1 for quote in quotes]
                provenance = {"origin_document_id": document_id, "identifier": anchor.project_ref,
                              "buyer": anchor.buyer, "lot_ref": anchor.lot_ref,
                              "publisher_host": anchor.publisher_host, "kind": "institution_procurement",
                              "stage": stage, "quotes": quotes, "lines": lines}
                query = " ".join([f'"{anchor.project_ref}"', f'"{anchor.buyer}"',
                                  *([f'"{anchor.lot_ref}"'] if anchor.lot_ref else []), terms])
                yield "Q15", "S29", gap, query, provenance, {
                    "procurement_scope": "institution", "procurement_stage": stage,
                    "procurement_document_id": document_id}

    @staticmethod
    def _followup_key(run: Run, opportunity: Opportunity, card: str, provenance: Mapping[str, Any]) -> str:
        return util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id, "card": card,
                               "kind": provenance["kind"], "stage": provenance.get("stage"),
                               "identifier": util.norm_for_match(provenance["identifier"]).casefold(),
                               "buyer": provenance.get("buyer"), "lot_ref": provenance.get("lot_ref"),
                               **({"exact_number_institution": True} if provenance.get("exact_number_institution") else {}),
                               **({"site": provenance["site"]} if provenance["kind"] == "field_trial" else {})})

    def _pending_original_recoveries(self, run: Run, opportunity: Opportunity,
                                     observations: Sequence[ToolObservation], tasks: Sequence[QueryTask]
                                     ) -> list[tuple[str, OriginalRecovery]]:
        if "read_document" not in self.config.policy.tool_allowlist:
            return []
        historical = self._historical_papers(run, opportunity, observations)
        if getattr(self.registry, "offline_only", False) and not historical:
            return []
        remaining = self.enforcer.budget(run.run_id, opportunity.opportunity_id).requests_remaining
        pending = []
        documents = self._documents(run.run_id)
        handled_urls = covered_read_urls(observations, tasks, documents, self.config.policy)
        focus = (retained_paper_dois(self.store.list_claims(opportunity.opportunity_id, run.run_id), documents)
                 if opportunity.track is Track.ACADEMIC else frozenset())
        originals = original_recoveries(observations, tasks, documents, cutoff=run.cutoff_date,
                track=opportunity.track, domain_allowed=self.config.policy.domain_allowed,
                enabled_sources=set(self.config.sources), historical=historical, focused_dois=focus)
        if (opportunity.track is Track.ACADEMIC and "S29" in self.config.sources and remaining > 0
                and not getattr(self.registry, "offline_only", False)):
            originals.extend(self._faculty_link_recoveries(run, opportunity, observations, tasks, documents))
        for original in originals:
            local = bool(original.read_params.get("historical_paper"))
            if not local and getattr(self.registry, "offline_only", False):
                continue
            if (original_url_key(original.url, self.config.policy) in handled_urls
                    and not original.read_params.get("paper_attribution_refresh")):
                continue
            key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                                   "original": original.identifier, "source": original.source,
                                   **({"refresh": util.url_key(original.url)}
                                      if original.read_params.get("paper_attribution_refresh") else {}),
                                   **({"local": True} if local else {})})
            if original.requests <= remaining and self.store.find_task_by_key(run.run_id, key) is None:
                pending.append((key, original))
        return sorted(pending, key=lambda row: (row[1].requests != 0, -row[1].read_params.get("task_priority", 0)))

    def _faculty_link_recoveries(self, run, opportunity, observations, tasks, documents):
        from ..evidence.academic_originals import faculty_research_link, faculty_research_links

        if sum(bool(task.params.get("faculty_link_origin_id")) for task in tasks) >= 2:
            return
        entity = self.store.get_entity(opportunity.entity_id, run.run_id)
        read_urls = {util.url_key(task.params.get("url", "")) for task in tasks if task.tool == "read_document"}
        for observation in reversed(observations):
            if observation.tool != "read_document":
                continue
            leads = (observation.article_reading or {}).get("leads", ())
            for doc_id in observation.document_ids:
                if not (doc := documents.get(doc_id)) or doc.source_id not in {"S29", "S33"}:
                    continue
                original = self.store.get_document_text(doc_id) or ""
                candidates = (*faculty_research_links(original), *((lead.get("value", ""), lead.get("quote", ""))
                    for lead in leads if lead.get("document_id") == doc_id and lead.get("kind") == "website_link"
                    and lead.get("origin") == "web"))
                for value, quote in candidates:
                    url = faculty_research_link(doc, original, entity, self.config, cutoff=run.cutoff_date,
                                                quote=quote, value=value)
                    if url and util.url_key(url) not in read_urls:
                        yield OriginalRecovery("faculty_research_original", "Q03", "S29", url, doc_id, url,
                            "回读原文给出的实验室或课题组入口，核对实际材料任务和执行单位", 1,
                            {"url": url, "source_id": "S29", "expected_type": "html", "max_chars": 20000,
                             "faculty_link_origin_id": doc_id, "faculty_link_value": value, "faculty_link_quote": quote})
                        return

    def _historical_papers(self, run, opportunity, observations):
        lookup = getattr(self.registry, "historical_papers", None)
        if opportunity.track is Track.ACADEMIC and callable(lookup):
            entity = self.store.get_entity(opportunity.entity_id, run.run_id)
            return lookup(opportunity, entity, observations)
        return ()

    def _retained_depth_recoveries(
        self, run: Run, opportunity: Opportunity, observations: Sequence[ToolObservation],
        tasks: Sequence[QueryTask],
    ) -> list[tuple[str, OriginalRecovery]]:
        """Reuse unseen source passages for a field the previous reading could not establish."""
        if (not self.adaptive_retrieval_depth or opportunity.track is not Track.ACADEMIC
                or "read_document" not in self.config.policy.tool_allowlist
                or not self.config.policy.permitted("claim_submit")):
            return []
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if budget.model_calls_used >= self.enforcer.model_calls_per_opportunity:
            return []
        gaps = self.store.list_gaps(opportunity.opportunity_id, run_id=run.run_id, status="open")
        card_gaps = {card: gap for gap in reversed(gaps) for card in gap.suggested_cards}
        used = {ref for task in tasks for ref in task.params.get("retained_passages", ())}
        reread_counts: dict[str, int] = {}
        for task in tasks:
            ref_doc = task.params.get("document_ref")
            if task.params.get("retained_passages") and ref_doc:
                reread_counts[ref_doc] = reread_counts.get(ref_doc, 0) + 1
        max_rereads = max(
            0, int(self.config.thresholds.budgets.get("retained_rereads_per_doc_max", 2)),
        )
        seen: set[str] = set()
        recoveries = []
        for observation in reversed(observations):
            if not observation.status.usable or not observation.article_reading:
                continue
            fields = observation.article_reading.get("missing_fields", ())
            for doc_id in observation.document_ids:
                if doc_id in seen or reread_counts.get(doc_id, 0) >= max_rereads:
                    continue
                seen.add(doc_id)
                missing = [item for item in fields if item.get("document_id") == doc_id
                           and _PAPER_FIELD_CARDS.get(item.get("field", "")) in card_gaps]
                document = self.store.find_document(doc_id) if missing else None
                if (document is None or document.run_id != run.run_id
                        or document.doc_type is not DocType.PAPER
                        or document.access_level not in _DEPTH_ORIGINAL_LEVELS
                        or (document.publish_date and document.publish_date > run.cutoff_date)
                        or (document.identifiers or {}).get("candidate_scope")
                        == "affiliation_diagnosis"):
                    continue
                try:
                    text = self.store.get_verified_document_text(doc_id)
                except StoreError:
                    continue
                unread = [part.reference(doc_id) for part in unseen_passages(
                    document, text, observations, self._reading_budget().max_document_chars,
                ) if part.passage_id not in used]
                for item in missing:
                    refs = execution_reread_passages(unread, lambda _: text, [item])
                    if not refs:
                        continue
                    key = util.digest_obj([
                        run.run_id, opportunity.opportunity_id, "retained", doc_id, sorted(refs),
                    ])
                    if self.store.find_task_by_key(run.run_id, key) is not None:
                        continue
                    card = _PAPER_FIELD_CARDS[item["field"]]
                    goal = (util.public_event_text(item.get("verify_next"), 180)
                            or card_gaps[card].description)
                    recoveries.append((key, OriginalRecovery(
                        "retained_passage", card, document.source_id, doc_id, doc_id, "", goal, 0,
                        {"document_ref": doc_id, "retained_passages": refs, "planned_read": True},
                    )))
                    break
        return recoveries

    def _depth_candidates(self, run: Run, options: Sequence[EvidenceOption],
                          specs: Mapping[str, FollowupSpec],
                          observations: Sequence[ToolObservation]) -> list[RetrievalCandidate]:
        """Bind depth routing to originals already read for this opportunity."""
        read_ids = owned_documents([observation for observation in observations
                                   if observation.status.usable])
        originals: set[str] = set()
        for option in options:
            if not option.estimated_requests:
                continue
            reference = specs[option.option_id][4].get("origin_document_id")
            if not reference or reference not in read_ids or reference in originals:
                continue
            document = self.store.find_document(reference)
            if (document is None or document.run_id != run.run_id
                    or document.access_level not in _DEPTH_ORIGINAL_LEVELS
                    or (document.publish_date and document.publish_date > run.cutoff_date)):
                continue
            try:
                if self.store.get_verified_document_text(reference).strip():
                    originals.add(reference)
            except StoreError:
                continue
        return [RetrievalCandidate(option, next((ref for ref in option.evidence_ids
                                                 if ref in originals), ""))
                for option in options]

    def _admit_depth_routes(
        self, run: Run, opportunity: Opportunity, options: Sequence[EvidenceOption],
        specs: Mapping[str, FollowupSpec], observations: Sequence[ToolObservation],
        claims: Sequence[Claim], gaps: Sequence[Gap], *, remaining: int, reserved: int,
    ) -> RetrievalDepthPlan:
        estimated = self._evidence_options_with_history(run, opportunity, options, claims)
        return route_retrieval_depth(
            self._depth_candidates(run, estimated, specs, observations), gaps,
            requests_remaining=remaining, reserved_requests=reserved,
        )

    def _select_adaptive_followups(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
        options: Sequence[EvidenceOption], window_options: Sequence[EvidenceOption],
        specs: Mapping[str, FollowupSpec], observations: Sequence[ToolObservation],
        used_cards: set[str], *, now: str,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, RetrievalRoute]]:
        """Route by question, then allocate the shared optional pool to distinct gaps."""
        run_id, opportunity_id = run.run_id, opportunity.opportunity_id
        claims = self.store.list_claims(opportunity_id, run_id)
        gaps = self.store.list_gaps(opportunity_id, run_id=run_id, status="open")
        budget = self.enforcer.budget(run_id, opportunity_id)
        spare = min(budget.requests_remaining,
                    self._q_spare_requests(run, opportunity, entity, claims))
        reserved = budget.requests_remaining - spare
        window = window_options[:1]  # Keep exact-title-before-team lifecycle order.
        plan = self._admit_depth_routes(
            run, opportunity, (*options, *window), specs, observations, claims, gaps,
            remaining=budget.requests_remaining, reserved=reserved,
        )
        routes = {route.option_id: route for route in plan.routes}
        window_ids = {option.option_id for option in window}
        tasks = self.store.list_tasks(opportunity_id, run_id)
        protected_papers = (tuple(option for option in plan.external_options
                                  if specs[option.option_id][4].get("matched_paper_index"))
                            if self._protect_paper_original(opportunity, tasks) else ())
        phases = (
            ("depth_reuse", plan.local_options, False),
            ("verified_paper_original", protected_papers, True),
            ("window", tuple(option for option in plan.external_options
                             if option.option_id in window_ids), False),
            ("depth_external", tuple(option for option in plan.external_options
                                     if option.option_id not in window_ids), True),
            ("depth_complement", plan.local_options + plan.external_options, False),
        )
        decisions: dict[str, dict[str, Any]] = {}
        selected_questions: set[tuple[str, str]] = set()
        new_cards: set[str] = set()
        available = plan.available_requests

        def question_key(key: str) -> tuple[str, str]:
            route, proof = routes[key], specs[key][4]
            # A result notice and a delivery/acceptance record answer different
            # lifecycle questions even when both use the same procurement card.
            lifecycle = (str(proof.get("stage") or "")
                         if proof["kind"] == "institution_procurement" else "")
            return route.gap_id or route.card_id, lifecycle

        for phase, pool, allow_model in phases:
            if len(decisions) >= EVIDENCE_FOLLOWUPS_PER_ROUND:
                break
            eligible = [option for option in pool
                        if option.option_id not in decisions and option.request_cost() <= available
                        and question_key(option.option_id) not in selected_questions
                        and (specs[option.option_id][6] != "search_records"
                             or option.card_id in used_cards | new_cards
                             or len(new_cards) < budget.cards_remaining)]
            if not eligible:
                continue
            chosen, decision = self._select_evidence_step(
                run, opportunity, round_index, eligible, claims, gaps, phase=phase,
                max_choices=1, now=now, request_limit=available, allow_model=allow_model,
                depth_routes=routes,
            )
            if not chosen:
                continue
            key = chosen[0]
            route = routes[key]
            cost = decision["selected"][0]["estimated_requests"]
            routes[key] = replace(route, estimated_requests=cost)
            decisions[key] = decision
            available -= cost
            selected_questions.add(question_key(key))
            if specs[key][6] == "search_records" and route.card_id not in used_cards:
                new_cards.add(route.card_id)
        if routes or plan.deferred:
            self.store.log_event(run_id, "gap_check", EventType.RETRIEVAL_DEPTH_ROUTED, {
                "round_index": round_index, "reserved_first_requests": reserved,
                "optional_requests": plan.available_requests,
                "selected": [routes[key].to_dict() for key in decisions],
                "deferred_counts": dict(Counter(route.reason for route in plan.deferred)),
            }, opportunity_id=opportunity_id, now=now)
        return decisions, routes

    def _has_adaptive_trace(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
        observations: Sequence[ToolObservation], tasks: Sequence[QueryTask],
        claims: Sequence[Claim], gaps: Sequence[Gap],
    ) -> bool:
        """Keep a wave open only if a fresh original can ground an affordable next hop."""
        if not self.adaptive_retrieval_depth or not gaps or round_index + 1 >= self.max_rounds:
            return False
        spare = self._q_spare_requests(run, opportunity, entity, claims)
        if not spare:
            return False
        roots = {task.task_id for task in tasks if task.params.get("retrieval_depth")
                 and (task.params.get("evidence_followup") or {}).get("round_index") == round_index}
        linked = roots | {task.task_id for task in tasks
                          if task.params.get("evidence_followup_search_task_id") in roots}
        fresh = {doc_id for obs in observations if obs.task_id in linked and obs.status.usable
                 for doc_id in obs.document_ids}
        fresh -= {doc_id for obs in observations if obs.task_id not in linked and obs.status.usable
                  for doc_id in obs.document_ids}
        if not fresh:
            return False
        specs, options, windows = self._compile_evidence_followups(
            run, opportunity, entity, round_index + 1, observations, tasks,
        )
        plan = self._admit_depth_routes(
            run, opportunity, (*options, *windows[:1]), specs, observations, claims, gaps,
            remaining=spare, reserved=0,
        )
        return any(route.mode == "trace" and route.dependency_document_id in fresh and route.gap_id
                   for route in plan.routes)

    def _select_legacy_followups(
        self, run: Run, opportunity: Opportunity, round_index: int,
        options: Sequence[EvidenceOption], window_options: Sequence[EvidenceOption],
        candidates: Mapping[str, FollowupSpec], used_cards: set[str], *, now: str,
    ) -> dict[str, dict[str, Any]]:
        """Retain the selection behavior for pre-routing configuration snapshots."""
        run_id, opportunity_id = run.run_id, opportunity.opportunity_id
        budget = self.enforcer.budget(run_id, opportunity_id)
        paired = all(o.kind in {
            "institution_procurement", "project_evidence", "industry_original", "issuer_disclosure",
        } for o in options)
        cap = EVIDENCE_FOLLOWUPS_PER_ROUND if paired else 1
        local_options = [option for option in options if option.estimated_requests == 0]
        chosen, decision = self._select_evidence_step(run, opportunity, round_index, local_options or options,
            self.store.list_claims(opportunity_id, run_id),
            self.store.list_gaps(opportunity_id, run_id=run_id, status="open"),
            phase="original", max_choices=min(2, len(local_options)) if local_options else cap, now=now)
        primary_choices = set(chosen)
        grant_options = [option for option in options if candidates[option.option_id][4].get("funding_acknowledgment")]
        preferred_grant = min(grant_options, key=lambda option: (
            candidates[option.option_id][4]["grant_priority"],
            candidates[option.option_id][4].get("stage") not in {"grant_campus", "grant_institution"}), default=None)
        named_grants = [option for option in options if option.kind == "named_funding_program"]
        chosen_cost = sum(option.request_cost() for option in options if option.option_id in chosen)
        if (preferred_grant and len(chosen) == 1 and budget.requests_remaining >= 5
                and chosen_cost + preferred_grant.request_cost() <= budget.requests_remaining
                and (not named_grants or candidates[preferred_grant.option_id][4]["grant_priority"] == 0
                     or candidates[chosen[0]][4]["kind"] == "named_funding_program")
                and preferred_grant.option_id != chosen[0]):
            extra, extra_decision = self._select_evidence_step(
                run, opportunity, round_index, [preferred_grant],
                self.store.list_claims(opportunity_id, run_id),
                self.store.list_gaps(opportunity_id, run_id=run_id, status="open"),
                phase="grant_original", max_choices=1, now=now)
            chosen = (*chosen, *extra)
        elif (opportunity.track is Track.ACADEMIC and len(chosen) == 1 and budget.requests_remaining >= 4
                and candidates[chosen[0]][4]["kind"] != "named_funding_program"):
            alternates = named_grants
            if alternates:
                extra, extra_decision = self._select_evidence_step(
                    run, opportunity, round_index, alternates,
                    self.store.list_claims(opportunity_id, run_id),
                    self.store.list_gaps(opportunity_id, run_id, status="open"),
                    phase="funding_program", max_choices=1, now=now)
                chosen = (*chosen, *extra)
            else:
                extra_decision = {}
        elif (opportunity.track is Track.INDUSTRY and len(chosen) == 1
              and budget.requests_remaining >= 5 and candidates[chosen[0]][4]["kind"] == "industry_original"):
            current_topic = candidates[chosen[0]][4].get("stage", "")
            complement = ("investment_" if current_topic.startswith("environmental_") else "environmental_")
            alternates = [option for option in options if option.option_id != chosen[0]
                          and option.kind == "industry_original"
                          and candidates[option.option_id][4].get("stage", "").startswith(complement)]
            if alternates:
                extra, extra_decision = self._select_evidence_step(
                    run, opportunity, round_index, alternates,
                    self.store.list_claims(opportunity_id, run_id),
                    self.store.list_gaps(opportunity_id, run_id=run_id, status="open"),
                    phase="issuer_complement", max_choices=1, now=now)
                chosen = (*chosen, *extra)
            else:
                extra_decision = {}
        else:
            extra_decision = {}
        window_decisions = {}
        if window_options:
            claims = self.store.list_claims(opportunity_id, run_id)
            gaps = self.store.list_gaps(opportunity_id, run_id=run_id, status="open")
            preferred = window_options[:1]  # Exact title before the independent team entry.
            window_choice, window_decision = self._select_evidence_step(
                run, opportunity, round_index, preferred, claims, gaps, phase="window", max_choices=1, now=now)
            if window_choice:
                window_key = window_choice[0]
                window_decisions[window_key] = window_decision
                original = (tuple(key for key in chosen if key in primary_choices) if local_options else chosen[:1])
                if original:
                    other = next(option for option in options if option.option_id == original[0])
                    required_cards = {card for card in (other.card_id if other.request_cost() else "", preferred[0].card_id)
                                      if card and card not in used_cards}
                    if (other.request_cost() + preferred[0].request_cost() > budget.requests_remaining
                            or len(required_cards) > budget.cards_remaining):
                        original = ()
                chosen = (*original, window_key)
        return {key: window_decisions.get(key, decision if key in primary_choices else extra_decision)
                for key in chosen}

    def _compile_evidence_followups(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
        observations: Sequence[ToolObservation], all_tasks: Sequence[QueryTask],
        *, open_gaps_only: bool = False,
    ) -> tuple[dict[str, FollowupSpec], list[EvidenceOption], list[EvidenceOption]]:
        """Build candidates that already satisfy the original and source constraints."""
        run_id, opportunity_id = run.run_id, opportunity.opportunity_id
        offline_only = getattr(self.registry, "offline_only", False)
        playbook = self.config.playbooks.get(opportunity.track.value)
        baseline = set(playbook.first_round) if playbook else set()
        budget = self.enforcer.budget(run_id, opportunity_id)
        used_cards = {task.card_id for task in all_tasks}
        window_tasks = [task for task in all_tasks
                        if (task.params.get("evidence_followup") or {}).get("kind") in _ACADEMIC_WINDOW_ROUTES]
        attempt_counts = attempts_by_card(all_tasks)
        candidates: dict[str, FollowupSpec] = {}
        options = []
        window_options = []
        unavailable = self._unavailable_search_sources(run, opportunity_id)
        originals = self._retained_depth_recoveries(run, opportunity, observations, all_tasks)
        originals.extend(self._pending_original_recoveries(
            run, opportunity, observations, all_tasks,
        ))
        for key, original in originals:
            source, identifier = original.source, original.identifier
            priority = original.read_params.get("task_priority", 0)
            dimensions = (paper_recovery_dimensions(priority) if original.kind == "paper_methods"
                          else self._card_dimensions(original.card))
            provenance = {"origin_document_id": original.origin_id, "identifier": identifier,
                          "kind": original.kind}
            if original.kind == "paper_methods":
                provenance["task_priority"] = priority
                if original.read_params.get("historical_paper"):
                    provenance["historical_paper"] = True
                if original.matched_paper_index:
                    provenance["matched_paper_index"] = True
            candidates[key] = (original.card, source, original.goal, original.url, provenance,
                               original.read_params, "read_document")
            options.append(EvidenceOption(key, original.card, original.kind, original.goal,
                (original.origin_id,), original.url, original.requests, dimensions,
                evidence_route("read_document", "", (source,), original.kind) if original.requests else None))
        specs = ()
        if not offline_only and self.config.policy.permitted("public_search"):
            if opportunity.track is Track.ACADEMIC:
                specs = self._evidence_followup_specs(run, opportunity, entity, observations)
            elif opportunity.opportunity_type == "project_research":
                specs = self._industry_evidence_specs(run, opportunity, entity)
            elif not opportunity.parent_opportunity_id:
                specs = self._industry_original_specs(run, opportunity, entity, observations)
        for card, source, gap, query, provenance, params in specs:
            if budget.requests_remaining < 2:
                break
            if source in unavailable and provenance.get("stage") != "grant_campus":
                continue
            if provenance["kind"] == ALIAS_ROUTE:
                declaration = self.config.sources.get(source)
                action = ActionProposal(
                    ActionName.SEARCH, card_id=card, tool="search_papers", target_gap=gap,
                    params={"query": query, "sources": [source]},
                )
                if (not declaration or not declaration.enabled_by_default
                        or declaration.connector != "crossref"
                        or self._sources_open(run_id, (source,))
                        or not self.config.policy.domain_allowed(declaration.url)
                        or coverage_blocker(self.config.cards[card],
                            entity, opportunity, self.config,
                                            claims=self.store.list_claims(opportunity_id, run_id))
                        or self.enforcer.check_action(
                            action, stage="gap_check", opportunity=opportunity, run_id=run_id,
                            card_attempts=attempt_counts,
                        )):
                    continue
            window_probe = provenance["kind"] in _ACADEMIC_WINDOW_ROUTES
            max_window_attempts = 2 if provenance["kind"] == "project_procurement" else 3
            if (provenance["kind"] in _PAPER_SEARCH_ROUTES
                    and attempt_counts.get(card, 0) >= self.enforcer.card_attempts_max):
                continue
            if window_probe and (len(window_tasks) >= max_window_attempts
                                 or attempt_counts.get(card, 0) >= self.enforcer.card_attempts_max):
                continue
            if window_probe and window_tasks and (provenance["identifier"] !=
                    window_tasks[0].params["evidence_followup"]["identifier"]):
                continue
            if card not in used_cards:
                if not budget.cards_remaining or (round_index + 1 < self.max_rounds and card not in baseline
                        and budget.cards_remaining <= len(baseline - used_cards)):
                    continue
            key = self._followup_key(run, opportunity, card, provenance)
            if key in candidates or self.store.find_task_by_key(run_id, key) is not None:
                continue
            paper_search = (
                provenance.get("stage") == "research_continuation"
                or provenance["kind"] in {ARCHIVE_KIND, ALIAS_ROUTE}
            )
            tool = "search_papers" if paper_search else "search_records"
            candidates[key] = (card, source, gap, query, provenance, params, tool)
            dimensions = tuple(provenance.get("target_dimensions") or self._card_dimensions(card))
            route_kind = ":".join(filter(None, (provenance["kind"], provenance.get("stage"))))
            target_options = window_options if window_probe else options
            option_kind = "research_grant_original" if provenance.get("funding_acknowledgment") else provenance["kind"]
            target_options.append(EvidenceOption(key, card, option_kind, gap,
                (provenance["origin_document_id"],),
                detail=(f'{provenance["route_reason"]}。{query}'
                        if provenance.get("route_reason") else query),
                target_dimensions=dimensions,
                estimated_requests=4 if provenance.get("stage") == "grant_campus" else 2,
                route=evidence_route(tool, card, (source,), route_kind)))
        if open_gaps_only:
            gaps = self.store.list_gaps(opportunity_id, run_id, status="open")
            cards = {card for gap in gaps for card in gap.suggested_cards}
            dimensions = {gap.dimension.value for gap in gaps if gap.dimension}
            options = [option for option in options if option.card_id in cards
                       or dimensions.intersection(option.target_dimensions)]
            window_options = [option for option in window_options if option.card_id in cards]
            keys = {option.option_id for option in (*options, *window_options)}
            candidates = {key: spec for key, spec in candidates.items() if key in keys}
        return candidates, options, window_options

    def _review_role_followups(self, run: Run, opportunity: Opportunity, entity: Entity,
                               observations: Sequence[ToolObservation]):
        """Route a cited team–action pair to the official responsibility still missing."""
        retained = {doc_id for obs in observations if obs.status.usable for doc_id in obs.document_ids}
        for lead in self._saved_evidence_review(run.run_id, opportunity.opportunity_id).get("need_leads", ()):
            if lead.get("kind") != "review_role":
                continue
            card = self.config.cards.get(lead.get("q_card", ""))
            source = next((sid for sid in ("S29", "S33") if card and sid in card.source_ids
                           and sid in self.config.sources), None)
            if source is None:
                continue
            value = lead["value"]
            citations = [(lead.get("document_id"), lead.get("quote")),
                         (lead.get("related_document_id"), lead.get("related_quote"))]
            if len({doc_id for doc_id, _ in citations}) != 2:
                continue
            for doc_id, quote in citations:
                if doc_id not in retained or not isinstance(quote, str) or value not in quote:
                    break
                try:
                    if not util.find_quote(quote, self.store.get_verified_document_text(doc_id)).found:
                        break
                except StoreError:
                    break
            else:
                who = entity.canonical_name
                unit = entity.primary_unit or opportunity.execution_unit
                query = f'"{value}" "{who}" "{unit}" 负责人 任命 项目分工 职责'
                origin, team = citations
                proof = {"kind": "review_role", "stage": "execution_role", "review_lead": True,
                         "origin_document_id": origin[0], "related_document_id": team[0],
                         "identifier": value, "quotes": [origin[1]], "related_quote": team[1],
                         "target_dimensions": ("willingness",),
                         "decision_source": lead.get("decision_source", "originals")}
                question = f"查正式任命或具名项目分工，核对{who}或其团队在{value}的实际职责。"
                yield card.card_id, source, question, query, proof, {}

    def _queue_review_followup(
        self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
        tasks: Sequence[QueryTask], observations: Sequence[ToolObservation], *, now: str,
    ) -> QueryTask | None:
        """Give a new cited evidence route an existing-budget slot before ordinary follow-ups."""
        slots = int(self.config.thresholds.budgets.get("review_followup_slots", 0))
        used = sum(bool((task.params.get("evidence_followup") or {}).get("review_slot")) for task in tasks)
        if slots <= used or not self.config.policy.permitted("public_search"):
            return None
        run_id, oid = run.run_id, opportunity.opportunity_id
        if not self._saved_evidence_review(run_id, oid).get("need_leads"):
            return None
        claims = self.store.list_claims(oid, run_id)
        if self._q_spare_requests(run, opportunity, entity, claims) < 2:
            return None
        attempted = {(task.tool, source, util.norm_for_match(task.params.get("query", "")).casefold())
                     for task in tasks if task.tool.startswith("search_") for source in task.sources}
        eligible = {card.card_id for card in coverage_cards(self.config, opportunity.track)
                    if not coverage_blocker(card, entity, opportunity, self.config, claims=claims)}
        specs = list(self._review_role_followups(run, opportunity, entity, observations))
        if opportunity.track == Track.ACADEMIC:
            specs.extend(row for row in self._evidence_followup_specs(run, opportunity, entity, observations)
                         if row[4].get("review_lead"))
        options = []
        candidates = {}
        counts = attempts_by_card(tasks)
        for card, source, question, query, proof, params in specs:
            tool = "search_papers" if proof.get("stage") == "research_continuation" else "search_records"
            if (card not in eligible or (run_id, source) in self._circuit_sources
                    or (tool, source, util.norm_for_match(query).casefold()) in attempted):
                continue
            action = ActionProposal(ActionName.SEARCH, card_id=card, tool=tool, target_gap=question,
                                    params={"query": query, "sources": [source]})
            # The reserved request is distinct from a routine retry and still uses the same total.
            if self.enforcer.check_action(action, stage="gap_check", opportunity=opportunity,
                                          run_id=run_id, card_attempts=counts, reserved_followup=True):
                continue
            key = self._followup_key(run, opportunity, card, proof)
            if key in candidates or self.store.find_task_by_key(run_id, key) is not None:
                continue
            candidates[key] = (card, source, question, query, proof, params, tool)
            evidence_ids = tuple(doc_id for doc_id in
                                 (proof["origin_document_id"], proof.get("related_document_id")) if doc_id)
            dimensions = tuple(proof.get("target_dimensions") or self._card_dimensions(card))
            options.append(EvidenceOption(key, card, proof["kind"], question, evidence_ids, detail=query,
                                          target_dimensions=dimensions, estimated_requests=2,
                                          route=evidence_route(tool, card, (source,), proof["kind"])))
        if not options:
            return None
        chosen, decision = self._select_evidence_step(
            run, opportunity, round_index, options, claims, self.store.list_gaps(oid, run_id, status="open"),
            phase="review_followup", max_choices=1, now=now,
        )
        if not chosen:
            return None
        key = chosen[0]
        card, source, question, query, proof, params, tool = candidates[key]
        proof = {**proof, "review_slot": True, "round_index": round_index}
        task = QueryTask(
            task_id=util.make_id("QT", key), run_id=run_id, opportunity_id=oid, card_id=card,
            target_gap=question, tool=tool, sources=(source,), idempotency_key=key,
            params={**params, "query": query, "max_results": 8, "evidence_decision": decision,
                    "evidence_followup": proof}, created_at=now, updated_at=now,
        )
        self.store.add_tasks([task], count_first_cards=True)
        self._log_evidence_followup(task, card, query, proof, round_index, now=now)
        return task

    def _log_evidence_followup(self, task: QueryTask, card_id: str, query: str,
                                 proof: Mapping[str, Any], round_index: int, *, now: str) -> None:
        self.store.log_event(task.run_id, "gap_check", EventType.FOLLOWUP_QUERY_PLANNED, {
            "task_id": task.task_id, "card_id": card_id, "target_gap": task.target_gap,
            "query": util.public_event_text(query), "sources": list(task.sources),
            "document_id": proof["origin_document_id"], "identifier": proof["identifier"],
            "scope": proof["kind"], "round_index": round_index, "final_round": round_index + 1 >= self.max_rounds,
            **({"retrieval_depth": task.params["retrieval_depth"]} if task.params.get("retrieval_depth") else {}),
            **({"review_slot": True, "related_document_id": proof.get("related_document_id")}
               if proof.get("review_slot") else {}),
            **({"route_reason": proof["route_reason"]} if proof.get("route_reason") else {}),
            **({"funding_route": proof.get("stage", "grant_number"), "recipient_priority": proof["grant_priority"]}
               if proof.get("funding_acknowledgment") else {}),
        }, opportunity_id=task.opportunity_id, task_id=task.task_id, now=now)

    def _run_evidence_followups(self, run: Run, opportunity: Opportunity, entity: Entity, round_index: int,
                                *, now: str, errors: list[str], allow_new: bool = True,
                                review_slot: bool = False, open_gaps_only: bool = False) -> bool:
        if self.cancel_token.cancelled or self._deadline_reached(run, self.clock()):
            return False
        run_id, opportunity_id = run.run_id, opportunity.opportunity_id
        all_tasks = self.store.list_tasks(opportunity_id, run_id)
        searches = [t for t in all_tasks if (t.params.get("evidence_followup") or {}).get("round_index") == round_index]
        if allow_new:
            searches = [task for task in searches
                        if bool(task.params["evidence_followup"].get("review_slot")) == review_slot]
        searches.sort(key=lambda task: task.params.get("retrieval_depth", {}).get("wave_order", 0))
        offline_only = getattr(self.registry, "offline_only", False)
        if offline_only:
            searches = [task for task in searches
                        if task.params.get("historical_paper") or task.params.get("retained_passages")]
        if not allow_new and not searches:
            return False
        observations = self.store.list_observations(run_id, opportunity_id)
        if allow_new and review_slot and not searches and not offline_only:
            task = self._queue_review_followup(run, opportunity, entity, round_index, all_tasks, observations, now=now)
            if task is not None:
                searches.append(task)
        if allow_new and not searches and not review_slot:
            candidates, options, window_options = self._compile_evidence_followups(
                run, opportunity, entity, round_index, observations, all_tasks,
                open_gaps_only=open_gaps_only,
            )
            used_cards = {task.card_id for task in all_tasks}
            depth_routes = {}
            if self.adaptive_retrieval_depth:
                decisions, depth_routes = self._select_adaptive_followups(
                    run, opportunity, entity, round_index, options, window_options, candidates,
                    observations, used_cards, now=now,
                )
            else:
                decisions = self._select_legacy_followups(
                    run, opportunity, round_index, options, window_options, candidates,
                    used_cards, now=now,
                )
            audits: list[tuple[QueryTask, str, str, dict[str, Any]]] = []
            for order, (key, selected_decision) in enumerate(decisions.items()):
                card, source, gap, query, provenance, params, tool = candidates[key]
                is_search = tool in {"search_records", "search_papers"}
                depth = ({**depth_routes[key].to_dict(), "wave_order": order}
                         if key in depth_routes else {})
                if (selected_comparison := selected_decision.get("comparison")) and selected_comparison["option_id"] != key:
                    selected_decision = {field: value for field, value in selected_decision.items()
                                         if field not in {"comparison", "compared_question"}}
                task = QueryTask(
                    task_id=util.make_id("QT", key), run_id=run_id, opportunity_id=opportunity_id,
                    card_id=card if is_search else "", target_gap=gap, tool=tool, sources=(source,), idempotency_key=key,
                    params={**params, **({"query": query, "max_results": 8} if is_search else {}),
                            "evidence_decision": selected_decision,
                            **({"retrieval_depth": depth} if depth else {}),
                            "evidence_followup": {**provenance, "card_id": card,
                                                  "round_index": round_index}},
                    query_version=1, status=TaskStatus.QUEUED, created_at=now, updated_at=now,
                )
                searches.append(task)
                audits.append((task, card, query, provenance))
            self.store.add_tasks(searches, count_first_cards=True)
            for task, card, query, provenance in audits:
                self._log_evidence_followup(task, card, query, provenance, round_index, now=now)
        if not searches:
            return False

        by_task = {obs.task_id: obs for obs in observations
                   if obs.stop_reason != RC.P_DUPLICATE_TASK or obs.request_count}
        linked_reads = {t.params["evidence_followup_search_task_id"]: t for t in all_tasks
                        if t.params.get("evidence_followup_search_task_id")}
        attempted = False
        for search in searches:
            if self.cancel_token.cancelled or self._deadline_reached(run, self.clock()):
                break
            observation = by_task.get(search.task_id)
            if observation is None and search.status is TaskStatus.QUEUED:
                results = self._execute_tasks([search], run, opportunity, entity, round_index, now=now, errors=errors)
                if not results:
                    continue
                result = results[0]
                observation = result.observation
                settlements = self._settle_executions(
                    run, opportunity, entity, results, round_index, now=now,
                )
                attempted = True
                if settlements is None:
                    break
                accepted = settlements[0]
                if not observation.items or observation.document_ids:
                    self.store.log_event(run_id, "verifying", EventType.EVIDENCE_FOLLOWUP_RESULT, {
                        "search_task_id": search.task_id,
                        "document_id": search.params["evidence_followup"]["origin_document_id"],
                        "documents": list(observation.document_ids), "status": observation.status.value,
                        "accepted": len(accepted),
                        "reason": observation.stop_reason,
                    }, opportunity_id=opportunity_id, task_id=search.task_id, now=now)
            if observation is None or observation.document_ids or not observation.items:
                continue
            read = linked_reads.get(search.task_id)
            if read and (read.task_id in by_task or read.status is not TaskStatus.QUEUED):
                continue
            if self.enforcer.budget(run_id, opportunity_id).requests_remaining <= 0:
                self.store.log_event(run_id, "executing", EventType.EVIDENCE_FOLLOWUP_RESULT, {
                    "search_task_id": search.task_id, "reason": RC.P_BUDGET_EXHAUSTED,
                    "document_id": search.params["evidence_followup"]["origin_document_id"],
                }, opportunity_id=opportunity_id, task_id=search.task_id, now=now)
                continue
            reads = [read] if read else self._auto_read_tasks(
                [SimpleNamespace(observation=observation, documents=())], run, opportunity, entity,
                now=now, followup_search=search)
            if reads:
                self._run_linked_reads(reads, run, opportunity, entity, round_index, now=now, errors=errors)
                attempted = True
        return attempted

    def _industry_original_specs(
        self, run: Run, opportunity: Opportunity, entity: Entity,
        observations: Sequence[ToolObservation],
    ) -> Iterator[tuple[str, str, str, str, dict[str, Any], dict[str, Any]]]:
        from ..tools.industry_originals import (
            environmental_decision_route,
            issuer_original_routes,
        )

        if not workflow_enabled(self.config, opportunity.track):
            return
        seen = set()
        ids = dict.fromkeys(
            doc_id for obs in observations
            if obs.tool == "read_document" and obs.run_id == run.run_id
            and obs.opportunity_id == opportunity.opportunity_id
            for doc_id in obs.document_ids
        )
        originals = [doc for doc_id in ids if (doc := self.store.find_document(doc_id)) is not None]
        originals.sort(key=lambda doc: doc.doc_type != DocType.ANNUAL_REPORT)
        quality = self.config.cards.get("Q13")
        for original in originals:
            if (original.run_id != run.run_id or not original.publish_date
                    or original.publish_date > run.cutoff_date):
                continue
            text = self.store.get_document_text(original.document_id) or ""
            routes = issuer_original_routes(
                original, text, entity.canonical_name, self.config.policy,
            )
            lookup = None
            if (routes and quality and "S11" in quality.source_ids and "S11" in self.config.sources
                    and (year := disclosure_period(original, text, entity.canonical_name))
                    and year not in seen):
                from .lead_followup import disclosure_search

                lookup = disclosure_search(
                    original, text, year, entity.canonical_name,
                    str(entity.attrs.get("stock_code") or ""),
                    [obs for obs in observations
                     if obs.opportunity_id == opportunity.opportunity_id],
                )
            if lookup:
                seen.add(year)
                query, params = lookup
                proof = {
                    "origin_document_id": original.document_id,
                    "identifier": f"{entity.canonical_name} {year}",
                    "kind": "issuer_disclosure", "stage": "sustainability", "year": year,
                    "target_dimensions": ("direction", "integration"),
                }
                yield "Q13", "S11", (
                    f"核对{year}年可持续发展、社会责任或 ESG 报告的研发测试部门与质控记录"
                ), query, proof, params
            if routes and (decision := environmental_decision_route(
                    observations, entity.canonical_name, self.config.policy, run.cutoff_date)):
                routes = {"environmental_decision": decision, **routes}
            for topic, route in routes.items():
                if topic in seen or route["source"] not in self.config.sources:
                    continue
                seen.add(topic)
                provenance = {
                    "origin_document_id": original.document_id, "identifier": entity.canonical_name,
                    "kind": "industry_original", "stage": topic,
                    "target_dimensions": route["dimensions"],
                }
                goal = "按已读原件回查发布方档案和技术项目"
                yield route["card"], route["source"], goal, route["query"], provenance, {}

    def _queue_campus_team(
        self, run: Run, opportunity: Opportunity, entity: Entity,
        observations: Sequence[ToolObservation], tasks: Sequence[QueryTask], gaps: Sequence[Gap],
        *, now: str,
    ) -> QueryTask | None:
        """Offer one independent official navigation route for a missing academic team link."""
        if (opportunity.track != Track.ACADEMIC
                or "S33" not in self.config.sources
                or not self.config.policy.permitted("public_search")
                or self._sources_open(run.run_id, ("S33",))
                or not any(gap.dimension is Dimension.DIRECTION for gap in gaps)):
            return None
        basis = campus_team_basis(
            tasks, observations, entity.primary_unit or "", self.config.policy,
        )
        if not basis:
            return None
        root, origin_task_id = basis
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        if self._q_spare_requests(run, opportunity, entity, claims) < 2:
            return None
        query = f'"{entity.canonical_name}" "{entity.primary_unit}" 高校站内搜索 院系目录'
        target = "沿校内搜索和院系目录核对本人团队，定位样品制备、表征方法、平台和各环节执行方"
        proposal = ActionProposal(
            ActionName.SEARCH, card_id="Q01", tool="search_records", target_gap=target,
            params={"query": query, "sources": ["S33"]},
        )
        if self.enforcer.check_action(
            proposal, stage="gap_check", opportunity=opportunity, run_id=run.run_id,
            card_attempts=attempts_by_card(tasks), reserved_followup=True,
        ):
            return None
        return self._queue_targeted_followup(
            run, opportunity, "Q01", f"team_campus:{root}:S33", query, ("S33",), {},
            target, now=now,
            discovery={"kind": "team_campus", "identifier": root, "origin_task_id": origin_task_id},
        )

    def _run_academic_discovery(self, run: Run, opportunity: Opportunity, entity: Entity,
                                round_index: int, *, now: str, errors: list[str]) -> bool:
        """Spend a bounded number of requests on official identity and paper originals."""
        if (opportunity.track is not Track.ACADEMIC or getattr(self.registry, "offline_only", False)
                or not self.config.policy.permitted("public_search") or self.cancel_token.cancelled
                or self._deadline_reached(run, self.clock())):
            return False
        run_id, oid = run.run_id, opportunity.opportunity_id
        tasks = self.store.list_tasks(oid, run_id)
        observations = self.store.list_observations(run_id, oid)
        by_task = {task.task_id: task for task in tasks}
        reference_reads = {obs.task_id for obs in observations if (read := by_task.get(obs.task_id))
                           and (search := by_task.get(read.params.get("evidence_followup_search_task_id")))
                           and (search.params.get("academic_discovery") or {}).get("kind") == "reference"}
        derived_papers = {doc_id for obs in observations if obs.task_id in reference_reads
                          for doc_id in obs.document_ids}
        documents = {doc_id: doc for obs in observations for doc_id in obs.document_ids
                     if (doc := self.store.find_document(doc_id))}
        attempted = False

        def remaining():
            return self.enforcer.budget(run_id, oid).requests_remaining

        unavailable = self._unavailable_search_sources(run, oid)

        def search(card, source, identifier, query, filters, target, proof, *, read=True):
            nonlocal attempted
            if (self.cancel_token.cancelled or source not in self.config.sources
                    or (source in unavailable
                        and not (source == "S33" and proof["kind"] == "profile"))
                    or remaining() < (2 if read else 1)):
                return None
            task = self._queue_targeted_followup(
                run, opportunity, card, f"{proof['kind']}:{identifier}:{source}", query, (source,),
                filters, target, now=now, discovery=proof)
            if task is None:
                return None
            attempted = True
            return self._execute_gap_search(run, opportunity, entity, task, round_index,
                                            now=now, errors=errors, read=read)

        name, unit = entity.canonical_name, entity.primary_unit
        from ..evidence.academic_originals import academic_profile_has_subject, university_original_matches
        from ..tools.connectors.academic_portal import campus_root, faculty_candidate_campus

        full_profiles = []
        profile_topics = []
        profile_aliases = []
        read_claims = self.store.list_claims(oid, run_id, status=ClaimStatus.ACCEPTED.value)
        personal_direction = next((claim for claim in read_claims if claim.judgment_key == "DIR-MENTION"
                                   and any(reason.startswith(PERSONAL_DIRECTION_REASON) for reason in claim.reasons)), None)
        if personal_direction:
            profile_topics.append(personal_direction.quote)
        identity_originals = {claim.document_id for claim in read_claims
                              if claim.judgment_key == "DIR-IDENTITY" and claim.support is Support.SUPPORT}
        q01 = {task.task_id for task in tasks if task.card_id == "Q01" and not task.params.get("academic_discovery")}
        profile_url = (entity.attrs or {}).get("profile_url")
        campuses = faculty_candidate_roots((item for obs in observations if obs.task_id in q01 for item in obs.items),
                                          entity, self.config)
        for obs in observations:
            read_task = by_task.get(obs.task_id)
            if not read_task or obs.tool != "read_document":
                continue
            origin = by_task.get(read_task.params.get("search_task_id")
                                 or read_task.params.get("evidence_followup_search_task_id"))
            profile_origin = origin and (origin.params.get("academic_discovery") or {}).get(
                "kind") in {"profile", "team_profile", "team_campus"}
            for doc_id in obs.document_ids:
                document = documents.get(doc_id)
                if not document or document.access_level.rank < AccessLevel.ARTICLE_TEXT.rank:
                    continue
                profile = self.store.get_document_text(doc_id) or ""
                root = campus_root(document.url, self.config.policy)
                if not root:
                    continue
                title = util.norm_for_match(document.title)
                published = util.parse_date(document.publish_date)
                cutoff = util.parse_date(run.cutoff_date)
                if published and cutoff and not util.in_window(published, cutoff, self.config.thresholds.default_window_months):
                    continue
                verified_profile = (doc_id in identity_originals
                                    and university_original_matches(document, profile, entity, self.config))
                from_profile_search = (profile_origin or read_task.params.get("search_task_id") in q01
                                       or read_task.params.get("url") == profile_url)
                if not verified_profile and (not from_profile_search or root not in campuses
                                             or (util.norm_for_match(name) not in title and not profile_origin)
                                             or len(profile) < 450):
                    continue
                # A registered directory hit or an explicitly named faculty page is a discovery source.
                faculty_path = re.search(r"/(?:faculty|people|staff|szdw|szll|jcrc|jzyg)(?:/|\.)",
                                         urlsplit(document.url).path, re.I)
                if verified_profile or document.source_id == "S33" or faculty_path or document.url == profile_url:
                    full_profiles.append(doc_id)
                    if alias := extract_bilingual_author_name(profile, name, (unit,)):
                        profile_aliases.append(alias)
                    profile_topics.extend(claim.fact for claim in read_claims
                                          if claim.document_id == doc_id and claim.dimension == Dimension.DIRECTION
                                          and claim.judgment_key != "DIR-IDENTITY")

        followed_profile = False
        if not full_profiles and not any((task.params.get("academic_discovery") or {}).get(
                                             "kind") in {"profile", "team_profile"}
                                         for task in tasks):
            indexed_campus = (
                recorded_institution_campus(observations, unit, self.config.policy) if unit else ""
            )
            for obs in observations:
                if obs.task_id not in q01:
                    continue
                candidates = [(item, host) for item in obs.items if item.source_id in {"S29", "S33"}
                              and (host := faculty_candidate_campus(
                                  unit, grant_campus_entry_url(item.url, self.config.policy), item.title, item.publisher,
                                  self.config.policy, directory_verified=item.source_id == "S33"))
                              and (not indexed_campus or host == indexed_campus)]
                if not candidates:
                    continue
                # A named department landing page is more precise than the lab's parent site.
                _, host = min(candidates, key=lambda pair: (
                    not bool(re.search(r"系|学院|faculty|department", pair[0].title, re.I)), pair[0].rank or 999))
                proof = {"kind": "profile", "identifier": host, "origin_task_id": obs.task_id}
                query = f'"{name}" "{unit}" 教授 师资队伍'
                result = search("Q01", "S33", host, query, {}, "沿确认的院系入口核对教师主页", proof)
                followed_profile = result is not None
                recovered = False
                if result:
                    read_ids = {task.task_id for task in self.store.list_tasks(oid, run_id)
                                if task.params.get("evidence_followup_search_task_id") == result.task_id}
                    for read in self.store.list_observations(run_id, oid):
                        if read.task_id not in read_ids | {result.task_id}:
                            continue
                        for doc_id in read.document_ids:
                            if (doc := self.store.find_document(doc_id)) and doc.access_level.rank >= AccessLevel.ARTICLE_TEXT.rank:
                                original = self.store.get_document_text(doc_id) or ""
                                recovered |= (academic_profile_has_subject(doc, original, entity)
                                              and university_original_matches(doc, original, entity, self.config))
                if not recovered:
                    query = f'"{name}" "{unit}" 研究方向 课题组 教师名录'
                    search("Q01", "S29", host, query, {}, "在已核同校域寻找其他主页或具名课题组记录", proof)
                break

        # An empty directory response has no candidate URL for the older
        # profile recovery route. Give the identity card one different probe.
        identity_searches = [task for task in tasks if task.card_id == "Q01"
                             and task.tool == "search_records"]
        if (name and unit and not full_profiles and not followed_profile
                and len(identity_searches) < self.enforcer.card_attempts_max):
            prior = next((obs for obs in observations if obs.task_id in q01
                          and obs.request_count > 0 and obs.status is not ObsStatus.BLOCKED), None)
            if prior:
                proof = {
                    "kind": "team_profile", "identifier": unit, "origin_task_id": prior.task_id,
                }
                query = academic_team_profile_query(name, unit, entity.material_direction or "")
                search("Q01", "S33", unit, query, {},
                       "在输入院校范围按姓名与研究方向定位本人团队原件", proof)

        if not full_profiles and not self.cancel_token.cancelled:
            gaps = self.store.list_gaps(oid, run_id, status="open")
            current_tasks = self.store.list_tasks(oid, run_id)
            current_observations = self.store.list_observations(run_id, oid)
            if team := self._queue_campus_team(
                run, opportunity, entity, current_observations, current_tasks, gaps, now=now,
            ):
                self._execute_gap_search(run, opportunity, entity, team, round_index, now=now,
                                         errors=errors)
                attempted = True

        # References are already actionable in the first round when an original is recovered.
        grant_reserve = 10 if not any(t.card_id == "Q05" and t.status is TaskStatus.DONE for t in tasks) else 5
        claimed_papers = {cl.document_id for cl in self.store.list_claims(oid, run_id)
                          if cl.status is ClaimStatus.ACCEPTED and cl.support is Support.SUPPORT
                          and cl.judgment_key in {"DIR-IDENTITY", "DIR-PARTIAL", "DIR-MATERIAL-TASK"}}
        matched_dois = {normal_doi(item.identifiers.get("doi")) for obs in observations for item in obs.items
                        if item.identifiers.get("author_affiliation_status") == "matched"
                        and normal_doi(item.identifiers.get("doi"))}
        reference_candidates = []
        for document in reversed(list(documents.values())):
            doi = normal_doi((document.identifiers or {}).get("doi"))
            if ((document.document_id not in claimed_papers and doi not in matched_dois)
                    or not document.publish_date or document.publish_date > run.cutoff_date
                    or document.document_id in derived_papers):
                continue
            seeds = paper_reference_seeds(document, self.store.get_document_text(document.document_id) or "")
            reference_candidates.extend((document.document_id, seed) for seed in seeds)

        existing_refs = {t.params["academic_discovery"]["identifier"].casefold() for t in tasks
                         if (t.params.get("academic_discovery") or {}).get("kind") == "reference"}
        for origin_id, seed in reference_candidates:
            if len(existing_refs) >= 2 or remaining() < grant_reserve + 2:
                break
            if seed.title.casefold() in existing_refs:
                continue
            existing_refs.add(seed.title.casefold())
            proof = {"kind": "reference", "identifier": seed.title, "origin_document_id": origin_id,
                     "line": seed.line, "quote": seed.quote}
            exact = {"doi": seed.doi} if seed.doi else {"paper_title": seed.title}
            observation = search("Q02", "S39", seed.title, seed.doi or seed.title, exact,
                                 "按参考文献题名或 DOI 核对公开论文方法", proof)
            if observation and not observation.items and remaining() >= grant_reserve + 2 and not seed.doi:
                search("Q02", "S29", seed.title, f'"{seed.title}"', {},
                       "在公开出版方查同题名的论文原件", proof)

        profile = "；".join(filter(None, (entity.material_direction or "", *profile_topics)))
        task_papers = [item for obs in observations for item in obs.items
                       if item.identifiers.get("author_affiliation_status") == "matched"
                       and (not item.publish_date or item.publish_date <= run.cutoff_date)
                       and paper_task_priority(item)]
        task_papers.sort(key=lambda item: (-paper_task_priority(item), item.rank or 999))
        topic_titles = tuple(dict.fromkeys([
            *(item.title for item in task_papers),
            *(seed.title for _, seed in reference_candidates[:12]),
        ]))[:12]
        topics = tuple(dict.fromkeys([*(material for item in task_papers
                                        if (material := paper_task_material(item))),
                                     *academic_material_topics(profile, topic_titles)]))
        if not any((t.params.get("academic_discovery") or {}).get("kind") == "material" for t in tasks):
            author = next(iter(profile_aliases), "") or discovery_pinyin_name(name) or name
            if topics and remaining() >= grant_reserve + 4 and author and unit:
                topic = topics[0]
                # When the verified inputs mention both, focus the literature on material and process.
                query = f"{topic} catalysis" if topic == "zeolite" and "heterogeneous catalysis" in topics else topic
                proof = {"kind": "material", "identifier": topic,
                         "origin_document_id": full_profiles[0] if full_profiles else
                         reference_candidates[0][0] if reference_candidates else
                         personal_direction.document_id if personal_direction else ""}
                obs = search("Q02", "S03", topic, query, {"author_name": author, "institution": unit},
                             "按材料主题筛查相关实物实验论文", proof, read=False)
                if obs and remaining() >= grant_reserve + 2:
                    ranked = [item for item in obs.items if item.identifiers.get("author_affiliation_status") == "matched"
                              and (doi := normal_doi(item.identifiers.get("doi"))) not in matched_dois
                              and doi and item.doc_type == DocType.PAPER
                              and (not item.publish_date or item.publish_date <= run.cutoff_date)]
                    ranked.sort(key=lambda item: (
                        -paper_task_priority(item), item.rank))
                    dois = [normal_doi(item.identifiers["doi"]) for item in ranked[:2]]
                    if dois:
                        search("Q02", "S39", dois[0], dois[0], {
                            "doi": dois[0],
                        }, "按主题命中 DOI 回读方法和补充信息",
                            {"kind": "material_original", "identifier": dois[0],
                             "origin_task_id": obs.task_id, "origin_item_id": ranked[0].item_id})
        cutoff = util.parse_date(run.cutoff_date)
        scope = self.config.thresholds.default_window_months
        if (not task_papers and remaining() >= grant_reserve + 3
                and not any((task.params.get("academic_discovery") or {}).get("kind") == "paper_attribution"
                            for task in tasks)):
            author_hits = []
            names = {util.norm_for_match(value).casefold() for value in
                     (name, *entity.aliases, *profile_aliases, discovery_pinyin_name(name)) if value}
            for observation in observations:
                filters = (observation.actual_params or {}).get("filters") or {}
                queried = str(filters.get("author_name") or "")
                if util.norm_for_match(queried).casefold() not in names or filters.get("institution") != unit:
                    continue
                for item in observation.items:
                    date = util.parse_date(item.publish_date)
                    doi = normal_doi(item.identifiers.get("doi"))
                    priority = paper_task_priority(item)
                    if (item.source_id in {"S03", "S04", "S31", "S32"} and doi and date and cutoff
                            and util.in_window(date, cutoff, scope) and priority >= 2 and item.snippet
                            and item.identifiers.get("author_affiliation_status") == "unverified"):
                        author_hits.append((priority, date, observation, item, doi))
            if author_hits:
                _, _, origin, item, doi = max(author_hits, key=lambda hit: (hit[0], hit[1], -(hit[3].rank or 999)))
                proof = {"kind": "paper_attribution", "identifier": doi,
                         "origin_task_id": origin.task_id, "origin_item_id": item.item_id}
                search("Q02", "S39", doi, doi, {"doi": doi},
                       "回读最相关的近期论文，核对作者、单位及实际实验承担方", proof)
        searched_topics = {str(item.get("identifier") or "").casefold() for task in tasks
                           if (item := task.params.get("academic_discovery") or {}).get("kind") == "paper_need"}
        budget = self.enforcer.budget(run_id, oid)
        has_person_anchor = bool(task_papers or personal_direction or entity.material_direction)

        def _is_clean_topic(value: str) -> bool:
            cleaned = util.norm_text(value)
            if not cleaned or len(cleaned) > 40:
                return False
            if any(sep in cleaned for sep in ("，", "。", "课题组", "研究方向", "荣获")):
                return False
            # Reject bare single-token ASCII abbreviations/formulas without domain context.
            if cleaned.isascii() and " " not in cleaned and len(cleaned) <= 6:
                return False
            return True

        topic = next(
            (value for value in topics
             if value.casefold() not in searched_topics and _is_clean_topic(value)),
            "",
        )
        if (has_person_anchor and topic and budget.requests_remaining > grant_reserve
                and budget.model_calls_used + 2 < self.enforcer.model_calls_per_opportunity
                and callable(getattr(self.planner, "inspect_article", None))
                and len(searched_topics) < int(
                    self.config.thresholds.budgets.get("paper_need_searches_max", 2)
                )):
            date_filters = {"to_publication_date": run.cutoff_date}
            if cutoff is not None:
                date_filters["from_publication_date"] = util.window_start(
                    cutoff, scope,
                ).isoformat()
            search("Q02", "S03", topic, topic, date_filters,
                   f"围绕{topic}查同行论文摘要，寻找可核实的需求苗头",
                   {"kind": "paper_need", "identifier": topic}, read=False)
        return attempted

    def _industry_evidence_specs(self, run: Run, opportunity: Opportunity, entity: Entity):
        from ..tools.connectors.project_trace import PROJECT_EVIDENCE_TOPICS
        from ..tools.project_scope import project_scope

        if "S41" not in self.config.sources:
            return
        original = opportunity.origin_document_id
        scope = project_scope(self.store, self.config, run, opportunity, entity, original, opportunity.title)
        if not scope or scope["kind"] not in {"permit", "declared", "environmental_approval"}:
            return
        for topic, (terms, _, dimensions) in PROJECT_EVIDENCE_TOPICS.items():
            query = f'"{scope["titles"][-1]}" "{scope["subject"]}" {terms}'
            provenance = {"origin_document_id": original, "identifier": scope["title"],
                          "kind": "project_evidence", "stage": topic, "target_dimensions": dimensions}
            params = {"project_seed_document_id": original, "project_seed_title": opportunity.title,
                      "project_evidence_topic": topic}
            yield "Q26", "S41", f"就同一工程及实施主体核对{terms}", query, provenance, params

    def _queue_open_paper_methods(self, run: Run, opportunity: Opportunity, *,
                                  now: str) -> QueryTask | None:
        """Queue one untried, attributable methods search from the retained observations."""
        if ("S39" not in self.config.sources or getattr(self.registry, "offline_only", False)
                or not self.config.policy.permitted("public_search")
                or (run.run_id, "S39") in self._circuit_sources
                or self.enforcer.budget(run.run_id, opportunity.opportunity_id).requests_remaining < 2):
            return None
        from ..academic_papers import is_literature_review
        from ..tools.connectors.publisher_papers import publisher_route

        gaps = self.store.list_gaps(opportunity.opportunity_id, run.run_id, status="open")
        if not any(gap.dimension in {Dimension.DIRECTION, Dimension.INTEGRATION,
                                    Dimension.PURCHASING_POWER} for gap in gaps):
            return None
        tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        searches = [task for task in tasks if task.card_id == "Q02" and task.sources == ("S39",)]
        if sum(bool((task.params.get("filters") or {}).get("origin_item_id"))
               for task in searches) >= self.enforcer.card_attempts_max:
            return None
        attempted = {identifier for task in searches if (filters := task.params.get("filters"))
                     for identifier in (normal_doi(filters.get("doi")), normal_pmcid(filters.get("pmcid")))
                     if identifier}
        observed = self.store.list_observations(run.run_id, opportunity.opportunity_id)
        if callable(getattr(self.registry, "historical_papers", None)):
            pending = self._pending_original_recoveries(run, opportunity, observed, tasks)
            if any(original.read_params.get("historical_paper") for _, original in pending):
                return None  # This round already has a verified local path to the article.

        documents = self._documents(run.run_id)
        focus = retained_paper_dois(
            self.store.list_claims(opportunity.opportunity_id, run.run_id), documents)
        publisher_reads = {
            task.params.get("url") for task in tasks
            if task.tool == "read_document" and task.sources == ("S39",)
            and not task.params.get("historical_paper") and task.params.get("url")
        }
        readable = set()
        missing: dict[str, set[str]] = {}
        for observation in observed:
            gaps_by_document = (observation.article_reading or {}).get("missing_fields", ())
            for document_id in observation.document_ids:
                document = documents.get(document_id)
                if document is None or document.doc_type != DocType.PAPER:
                    continue
                identifiers = document.identifiers or {}
                doi = normal_doi(identifiers.get("doi") or document.url)
                pmcid = normal_pmcid(identifiers.get("pmcid"))
                if document.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT,
                                            AccessLevel.MANUAL_TRANSCRIPTION}:
                    readable.update(filter(None, (doi, pmcid)))
                missing.setdefault(doi, set()).update(
                    field["field"] for field in gaps_by_document
                    if field.get("document_id") == document_id and field.get("field") in _PAPER_METHOD_FIELDS)

        cutoff = util.parse_date(run.cutoff_date)
        papers = []
        for observation in observed:
            for item in observation.items:
                if item.source_id not in {"S03", "S04", "S31", "S32"}:
                    continue
                if item.doc_type != DocType.PAPER or is_literature_review(item):
                    continue
                published = util.parse_date(item.publish_date)
                if published and not util.in_window(published, cutoff,
                                                     self.config.thresholds.default_window_months):
                    continue
                info = item.identifiers or {}
                if info.get("author_affiliation_status") != "matched":
                    continue
                doi, pmcid = normal_doi(info.get("doi")), normal_pmcid(info.get("pmcid"))
                oa_locs = list(info.get("oa_locations") or ())[:6]
                if doi in attempted or pmcid in attempted or doi in readable or pmcid in readable:
                    continue
                if not pmcid and not oa_locs and publisher_route(doi) in publisher_reads:
                    continue  # A DOI-only S39 search would return the same publisher URL.
                # Exact arXiv originals compete in the budget-ranked direct-read stage.
                if pmcid or (doi and not doi.startswith("10.48550/arxiv.")):
                    priority, fields = paper_task_priority(item), missing.get(doi, set())
                    has_route = bool(pmcid or publisher_route(doi) or oa_locs)
                    if not (priority or doi in focus or fields or has_route):
                        continue
                    papers.append((-priority, doi not in focus, -len(fields),
                                   not has_route, item.rank or 999,
                                   doi, pmcid, oa_locs, item.item_id))
        for _, _, _, _, _, doi, pmcid, oa_locs, item_id in sorted(papers, key=lambda r: r[:7]):
            filters: dict[str, Any] = {"doi": doi, "pmcid": pmcid, "origin_item_id": item_id}
            if oa_locs:
                filters["oa_locations"] = oa_locs
            task = self._queue_targeted_followup(
                run, opportunity, "Q02", doi or pmcid, doi or pmcid,
                ("S39",), filters,
                "按已核论文标识定位公开方法、作者分工与致谢", now=now,
            )
            if task is not None:
                return task
        return None

    def _queue_targeted_followup(self, run: Run, opportunity: Opportunity, card: str, identifier: str,
                                 query: str, sources: tuple[str, ...], filters: dict,
                                 target_gap: str, *, now: str, retry_of: QueryTask | None = None,
                                 retry_method: str = "", discovery: dict | None = None) -> QueryTask | None:
        key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                               "followup": identifier, "source": sources[0]})
        if self.store.find_task_by_key(run.run_id, key) is not None:
            return None
        params = {"query": query, "max_results": 10, "filters": filters}
        if discovery:
            params["academic_discovery"] = discovery
        if retry_of is not None:
            params.update(retry_of=retry_of.task_id, author_retry=retry_method, year=retry_of.params.get("year", ""))
        task = QueryTask(
            task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id, "FOLLOWUP", identifier),
            run_id=run.run_id, opportunity_id=opportunity.opportunity_id, card_id=card,
            target_gap=target_gap, tool="search_papers" if card == "Q02" and sources != ("S29",) else "search_records",
            sources=sources, params=params,
            idempotency_key=key, query_version=retry_of.query_version + 1 if retry_of else 1,
            status=TaskStatus.QUEUED, created_at=now, updated_at=now,
        )
        self.store.add_task(task)
        self._record_card_once(run.run_id, opportunity.opportunity_id, card_id=task.card_id)
        self.store.log_event(run.run_id, "planning", EventType.FOLLOWUP_QUERY_PLANNED, {
            "task_id": task.task_id, "card_id": card, "identifier": identifier,
            "query": util.public_event_text(query), "sources": list(sources),
            "target_gap": util.public_event_text(target_gap),
            **({"retry_of": retry_of.task_id, "retry_method": retry_method} if retry_of else {}),
            **({"academic_discovery": discovery} if discovery else {}),
        }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        return task

    def _procurement_followup_tasks(self, executions: Sequence[Any], run: Run,
                                    opportunity: Opportunity, entity: Entity, *, now: str) -> list[QueryTask]:
        if getattr(self.registry, "offline_only", False):
            return []
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if budget.cards_remaining <= 0 or budget.requests_remaining <= 0:
            return []
        for execution in executions:
            for document in execution.documents:
                if not document.publish_date or document.publish_date > run.cutoff_date:
                    continue
                anchor = notice_anchor(document, execution.texts.get(document.document_id, ""),
                                       entity=entity, opportunity=opportunity)
                if anchor is None:
                    continue
                source_order = ("S37",) if document.source_id == "S37" else ("S35", "S34", "S29")
                sources = tuple(sid for sid in source_order if sid in self.config.sources)
                if not sources:
                    continue
                key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                                       "procurement_ref": anchor.project_ref, "buyer": anchor.buyer})
                if self.store.find_task_by_key(run.run_id, key) is not None:
                    continue
                task = QueryTask(
                    task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id,
                                         "PROCUREMENT", anchor.buyer, anchor.project_ref),
                    run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
                    card_id="Q15", target_gap="按已读采购公告的原采购人和项目编号复核同一标包",
                    tool="search_records", sources=sources,
                    params={"query": f'"{anchor.project_ref}" "{anchor.buyer}" 更正 澄清 成交 中标',
                            "procurement_document_id": document.document_id},
                    idempotency_key=key, query_version=1, status=TaskStatus.QUEUED,
                    created_at=now, updated_at=now,
                )
                self.store.add_task(task)
                self._record_card_once(run.run_id, opportunity.opportunity_id, card_id=task.card_id)
                self.store.log_event(run.run_id, "planning", "procurement_followup_planned", {
                    "task_id": task.task_id, "document_id": document.document_id,
                    "buyer": anchor.buyer, "project_ref": anchor.project_ref,
                }, opportunity_id=opportunity.opportunity_id, now=now)
                return [task]
        return []

    def _discover_site_opportunities(self, run: Run, parent: Opportunity, entity: Entity,
                                     *, now: str) -> None:
        if (parent.track.value != "industry" or parent.parent_opportunity_id
                or parent.project_ref or not self.config.policy.permitted("public_search")
                or getattr(self.registry, "offline_only", False)):
            return
        observations = self.store.list_observations(run.run_id, parent.opportunity_id)
        if not observations:
            return
        candidates = [item for obs in observations for item in obs.items
                      if item.identifiers.get("discovery_route") == "official_company_article"]
        cutoff = util.parse_date(run.cutoff_date)
        if cutoff is None:
            return
        read_ids = dict.fromkeys(document_id for obs in observations for document_id in obs.document_ids)
        originals = {}
        government = []
        for document_id in read_ids:
            document = self.store.find_document(document_id)
            if (document is None or document.run_id != run.run_id
                    or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                    or not self.config.policy.domain_allowed(document.url)
                    or not util.in_window(util.parse_date(document.publish_date), cutoff,
                                          self.config.thresholds.default_window_months)):
                continue
            source = self.config.sources.get(document.source_id)
            if source is not None and source.connector == "company_site_directory":
                originals[(document.source_id, util.url_key(document.url))] = document
            if util.domain_of(document.url).endswith(".gov.cn") and document.title:
                government.append(document)
        leads = []
        for item in candidates:
            document = originals.get((item.source_id, util.url_key(item.url)))
            if document is None or not item.identifiers.get("entity_site"):
                continue
            unit = str(item.identifiers.get("execution_unit")
                       or item.identifiers.get("candidate_execution_unit") or "").strip()
            aliases = item.identifiers.get("candidate_execution_unit_mentions") or ()
            mentions = (unit, str(item.identifiers.get("execution_unit_mention") or ""), *aliases)
            leads.append((document, item.title, unit, mentions))
        corporate_name = util.norm_for_match(entity.canonical_name)
        if len(corporate_name) >= 6:
            subordinate = re.compile(re.escape(corporate_name)
                                     + r"([\u4e00-\u9fff]{2,16}?(?:厂|矿|研究院|实验室|检测中心|研发中心|生产基地))")
            for document in government:
                match = subordinate.search(util.norm_for_match(document.title))
                if match:
                    unit = match[1]
                    leads.append((document, document.title, unit, (unit,)))
        if not leads:
            return
        related = [opportunity for opportunity in self.store.list_opportunities(run.run_id)
                   if opportunity.entity_id == entity.entity_id]
        existing_units = {util.norm_for_match(opportunity.execution_unit) for opportunity in related}
        remaining = MAX_SITE_OPPORTUNITIES_PER_GROUP - sum(
            opportunity.opportunity_type == "site_research" for opportunity in related)
        if remaining <= 0:
            return
        for document, title, unit, mentions in leads:
            unit_key = util.norm_for_match(unit)
            if len(unit_key) < 4 or unit_key in existing_units:
                continue
            text = self.store.get_document_text(document.document_id)
            if not text:
                continue
            normalized_text = util.norm_for_match(text)
            grounded = util.distinct_ordered(str(name) for name in mentions if isinstance(name, str)
                                             and len(util.norm_for_match(name)) >= 3
                                             and util.norm_for_match(name) in normalized_text)
            if not grounded:
                continue
            if not title or not util.find_quote(title, text).found:
                prefix = util.norm_for_match((title or "").rstrip(".… "))
                headings = util.distinct_ordered(line for line in text.splitlines()
                                                 if len(prefix) >= 12 and util.norm_for_match(line).startswith(prefix))
                title = headings[0] if len(headings) == 1 else document.title
            project = re.search(r"(?:召开|举办|推进|启动|关于)([^，。；、（）]{6,60}?(?:中试平台|试验平台|工程|项目|产线|生产线))"
                                r"(?=项目|协调会|推进会|研讨会|建设|通过|验收|环境影响|$)", title)
            seq = self.store.next_opportunity_seq(run.run_id, entity.entity_id)
            child = Opportunity(
                opportunity_id=f"O-{entity.entity_id.split('-', 1)[-1]}-{seq:02d}",
                run_id=run.run_id, entity_id=entity.entity_id, track=parent.track,
                execution_unit=unit, site=unit, title=project[1] if project else title,
                experiment_stage="待定位", opportunity_type="site_research",
                parent_opportunity_id=parent.opportunity_id, stage="attribution",
                origin_document_id=document.document_id,
                unit_aliases=tuple(name for name in grounded if util.norm_for_match(name) != unit_key),
                created_at=now, updated_at=now,
            )
            self.store.add_opportunity(child)
            self.store.log_event(run.run_id, "attribution", EventType.SITE_OPPORTUNITY, {
                "site": unit, "child": child.opportunity_id, "document_id": document.document_id,
            }, opportunity_id=parent.opportunity_id, now=now)
            existing_units.add(unit_key)
            remaining -= 1
            if remaining == 0:
                return

    def _discover_budget_projects(self, run: Run, parent: Opportunity, entity: Entity, *, now: str) -> None:
        if (parent.track.value != "industry" or parent.parent_opportunity_id or parent.project_ref
                or "S41" not in self.config.sources or getattr(self.registry, "offline_only", False)
                or not self.config.policy.permitted("public_search")):
            return
        from ..tools.project_scope import disclosed_project_scopes, project_scope

        titles = {util.norm_for_match(o.title) for o in self.store.list_opportunities(run.run_id, track="industry")
                  if o.entity_id == entity.entity_id and o.opportunity_type == "project_research"}
        observations = self.store.list_observations(run.run_id, parent.opportunity_id)
        ids = dict.fromkeys(doc_id for obs in observations if obs.tool == "read_document" for doc_id in obs.document_ids)
        candidates = []
        for document_id in ids:
            document = self.store.find_document(document_id)
            if document is None:
                continue
            text = self.store.get_document_text(document_id) or ""
            candidates.extend((document, {"project_title": seed["title"], "stated_location": seed.get("site")})
                              for seed in disclosed_project_scopes(document, text, entity.canonical_name))
            if document.doc_type is DocType.ANNUAL_REPORT:
                candidates.extend((document, row) for row in (document.identifiers or {}).get("construction_budget_rows", ()))
        # Explicit permit and implementer bindings take priority over unlabeled accounting rows.
        candidates.sort(key=lambda pair: "row_quote" in pair[1])
        for document, row in candidates:
            document_id = document.document_id
            if len(titles) >= MAX_BUDGET_PROJECTS_PER_ISSUER:
                return
            title = row["project_title"]
            key = util.norm_for_match(title)
            if key in titles or re.search(r"办公楼|产业大厦|宿舍", title):
                continue
            from .retrieval_relevance import contrastive_semantic_match

            if contrastive_semantic_match(
                title,
                "材料实验室研发 中试验证 配方合成 表征测试 质控分析",
                "发电 电网 能源站 光伏 风电 储能 电力调度 办公楼 宿舍 基础设施建设",
            ) is False:
                continue
            scope = project_scope(self.store, self.config, run, parent, entity, document_id, title)
            if scope is None or (scope["kind"] == "environmental_approval" and not scope["laboratory_project"]):
                continue
            seq = self.store.next_opportunity_seq(run.run_id, entity.entity_id)
            child = Opportunity(
                opportunity_id=f"O-{entity.entity_id.split('-', 1)[-1]}-{seq:02d}",
                run_id=run.run_id, entity_id=entity.entity_id, track=parent.track,
                execution_unit=scope["subject"], site=row.get("stated_location") or None, title=title,
                experiment_stage="待核", opportunity_type="project_research",
                parent_opportunity_id=parent.opportunity_id, stage="attribution",
                project_ref=(scope.get("project_id") or None) if scope["kind"] == "budget" else None,
                origin_document_id=document_id, created_at=now, updated_at=now,
            )
            self.store.add_opportunity(child)
            if scope["kind"] == "budget" and self.config.policy.permitted("claim_submit"):
                from ..evidence.project_trace import (annual_project_budget_facts, annual_project_capital_facts,
                                                      annual_project_progress_facts)
                text = self.store.get_document_text(document_id) or ""
                context = VerifyContext(run_id=run.run_id, cutoff=util.parse_date(run.cutoff_date),
                                        config=self.config, store=self.store, opportunity=child, entity=entity,
                                        documents={document_id: document}, texts={document_id: text})
                proposals = annual_project_budget_facts(document, text, child, scope=scope)
                if self.config.thresholds.get("qualification.bounded_weak_evidence", False):
                    proposals.extend(annual_project_progress_facts(document, text, child, issuer=entity.canonical_name))
                if self.config.thresholds.get("qualification.bounded_partial_evidence", False):
                    proposals.extend(annual_project_capital_facts(document, text, child, issuer=entity.canonical_name))
                decisions, inserted = [], []
                for proposal in proposals:
                    decision = verify_claim(proposal, context, now=now)
                    decisions.append(decision)
                    if decision.claim is not None:
                        self.store.add_claims([decision.claim], inserted_claims=inserted)
                self._log_verification(run, child, decisions, inserted, now=now)
            titles.add(key)
            self.store.log_event(run.run_id, "attribution", EventType.BUDGET_PROJECT_DISCOVERED, {
                "child": child.opportunity_id, "project_title": title, "subject": child.execution_unit,
                "document_id": document_id, "origin_page": scope.get("origin_page"), "scope": scope["kind"],
                "subject_role": scope.get("subject_role"), "approval_ref": scope.get("approval_ref"),
            }, opportunity_id=parent.opportunity_id, now=now)

    def _bind_procurement_lots(self, run: Run, parent: Opportunity, entity: Entity, *, now: str,
                               discovered_from: Opportunity | None = None) -> None:
        academic = parent.track is Track.ACADEMIC
        if (parent.opportunity_type == "procurement_lot" or not self.config.policy.permitted("claim_submit")
                or academic and (discovered_from is not None or not workflow_enabled(self.config, Track.ACADEMIC))):
            return

        cutoff = util.parse_date(run.cutoff_date)
        origin = discovered_from or parent
        observations = self.store.list_observations(run.run_id, origin.opportunity_id)
        ids = dict.fromkeys(document_id for obs in observations if obs.tool == "read_document"
                            for document_id in obs.document_ids)
        lots = None
        for doc_id in ids:
            doc = self.store.find_document(doc_id)
            if (doc is None or doc.run_id != run.run_id or (not academic and doc.doc_type != DocType.PROCUREMENT_NOTICE)
                    or not doc.publish_date or doc.publish_date > run.cutoff_date):
                continue
            text = self.store.get_document_text(doc_id) or ""
            evidence = (official_academic_lot_event(doc, text, entity, parent, self.config) if academic else
                        official_lot_event(doc, text, entity, parent, cutoff=run.cutoff_date,
                                           include_scope=workflow_enabled(self.config, parent.track)))
            if evidence is None:
                continue
            anchor, proposal = evidence
            ref = util.norm_for_match(anchor.project_ref).casefold()
            buyer = util.norm_for_match(anchor.buyer).casefold()
            lot_ref = (anchor.lot_ref or "").casefold() if academic else ""
            lot_key = (buyer, ref, lot_ref)
            if discovered_from and (doc.source_id != "S42"
                    or buyer != util.norm_for_match(origin.buyer or "").casefold()
                    or ref == util.norm_for_match(origin.project_ref or "").casefold()):
                continue
            if parent.project_ref and util.norm_for_match(parent.project_ref).casefold() == ref:
                continue
            owning_id = parent.opportunity_id
            if (parent.opportunity_type == "project_research" and doc.source_id == "S42"
                    and not (doc.identifiers or {}).get("project_budget_matched")):
                owning_id = parent.parent_opportunity_id
            if lots is None:
                lots = {(util.norm_for_match(o.buyer).casefold(), util.norm_for_match(o.project_ref).casefold(),
                         (o.lot_ref or "").casefold() if academic else ""): o
                        for o in self.store.list_opportunities(run.run_id, track=parent.track.value)
                        if o.entity_id == entity.entity_id and o.buyer and o.project_ref}
            child = lots.get(lot_key)
            if child is not None:
                if child.opportunity_type != "procurement_lot" or child.parent_opportunity_id != owning_id:
                    continue
                prior = self.store.list_claims(child.opportunity_id, run.run_id)
                if any(cl.document_id == doc_id and cl.judgment_key == proposal.judgment_key for cl in prior):
                    continue
            else:
                seq = self.store.next_opportunity_seq(run.run_id, entity.entity_id)
                child = Opportunity(
                    opportunity_id=f"O-{entity.entity_id.split('-', 1)[-1]}-{seq:02d}",
                    run_id=run.run_id, entity_id=entity.entity_id, track=parent.track,
                    execution_unit=anchor.buyer if doc.source_id == "S42" else parent.execution_unit,
                    site=parent.site if owning_id == parent.opportunity_id else None, title=anchor.title,
                    experiment_stage=parent.experiment_stage, opportunity_type="procurement_lot",
                    buyer=anchor.buyer, project_ref=anchor.project_ref, window_tz=parent.window_tz,
                    parent_opportunity_id=owning_id, stage="attribution",
                    origin_document_id=doc_id, created_at=now, updated_at=now,
                    lot_ref=anchor.lot_ref or None if academic else None,
                )
            context = VerifyContext(run_id=run.run_id, cutoff=cutoff, config=self.config, store=self.store,
                                    opportunity=child, entity=entity, documents={doc_id: doc}, texts={doc_id: text})
            decision = verify_claim(proposal, context, now=now)
            new_lot = lot_key not in lots
            if not decision.accepted or decision.claim is None:
                self._log_verification(run, origin if new_lot else child, [decision], [], now=now)
                continue
            child.research_status = ResearchStatus.QUEUED
            child.updated_at = now
            self.store.add_opportunity(child)
            inserted: list[Claim] = []
            self.store.add_claims([decision.claim], inserted_claims=inserted)
            if academic and inserted:
                self._update_window(child, self.store.list_claims(child.opportunity_id, run.run_id),
                                    now=now, cutoff=run.cutoff_date)
            self._log_verification(run, child, [decision], inserted, now=now)
            lots[lot_key] = child
            if new_lot:
                self.store.log_event(run.run_id, "attribution", EventType.PROCUREMENT_LOT_DISCOVERED, {
                    "child": child.opportunity_id, "buyer": child.buyer, "project_ref": child.project_ref,
                    **({"lot_ref": child.lot_ref} if child.lot_ref else {}),
                    "document_id": doc_id, **({"claim_id": inserted[0].claim_id} if inserted else {}),
                }, opportunity_id=parent.opportunity_id, now=now)

    def _queue_site_origin_read(self, run: Run, opportunity: Opportunity, *, now: str) -> None:
        document_id = opportunity.origin_document_id
        if not document_id or not self.config.policy.permitted("public_search"):
            return
        document = self.store.find_document(document_id)
        if document is None or document.run_id != run.run_id:
            return
        key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                               "read": document.url, "source": document.source_id})
        if self.store.find_task_by_key(run.run_id, key) is not None:
            return
        task = QueryTask(
            task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id, "READ", document.url),
            run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
            card_id="READ", target_gap="复核执行基地的官方原件", tool="read_document",
            sources=(document.source_id,), params={"url": document.url, "source_id": document.source_id,
                                                   "expected_type": document.doc_type.value},
            idempotency_key=key, query_version=1, status=TaskStatus.QUEUED, created_at=now, updated_at=now,
        )
        self.store.add_task(task)
        self.store.log_event(run.run_id, "executing", EventType.READ_PLANNED, {
            "task_id": task.task_id, "url": document.url, "source_id": document.source_id,
            "title": util.public_event_text(document.title), "target_gap": task.target_gap,
            "origin_document_id": document.document_id,
        }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)

    def _queue_site_archive_search(self, run: Run, opportunity: Opportunity, entity: Entity, *, now: str) -> None:
        if ("S37" not in self.config.sources or getattr(self.registry, "offline_only", False)
                or not self.config.policy.permitted("public_search")
                or not re.search(r"(?:平台|工程|项目|产线|生产线)$", opportunity.title)):
            return
        # This publisher is a regional source. The date is from the group's original page.
        scope = f"{entity.canonical_name} {opportunity.execution_unit}"
        if not re.search(r"广东|广州|深圳|韶关", scope):
            return
        document = self.store.find_document(opportunity.origin_document_id)
        origin_date = util.parse_date(document.publish_date) if document and document.run_id == run.run_id else None
        cutoff = util.parse_date(run.cutoff_date)
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if (not cutoff or not origin_date or (cutoff - origin_date).days < 120
                or budget.cards_remaining <= 0 or budget.requests_remaining <= 0):
            return
        key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                               "archive": opportunity.title, "source": "S37"})
        if self.store.find_task_by_key(run.run_id, key) is not None:
            return
        query = f'"{opportunity.title}" "{opportunity.execution_unit}"'
        task = QueryTask(
            task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id, "Q14", "archive"),
            run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
            card_id="Q14", target_gap="按已读项目原件的日期追溯历史采购", tool="search_records",
            sources=("S37",), params={"query": query, "filters": {
                "project_title": opportunity.title, "project_origin_date": document.publish_date,
                "origin_document_id": document.document_id}},
            idempotency_key=key, query_version=1, status=TaskStatus.QUEUED, created_at=now, updated_at=now,
        )
        self.store.add_task(task)
        self._record_card_once(run.run_id, opportunity.opportunity_id, card_id=task.card_id)
        self.store.log_event(run.run_id, "planning", EventType.PROCUREMENT_FOLLOWUP_PLANNED, {
            "task_id": task.task_id, "document_id": document.document_id, "query": query,
        }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)

    def _queue_project_trace(self, run: Run, opportunity: Opportunity, entity: Entity,
                             document_id: str, title: str, *, now: str, source: str = "S41") -> QueryTask | None:
        if (source not in self.config.sources or getattr(self.registry, "offline_only", False)
                or not self.config.policy.permitted("public_search")):
            return None
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        if budget.cards_remaining <= 0 or budget.requests_remaining < 3:
            return None
        from ..tools.project_scope import project_scope

        scope = project_scope(self.store, self.config, run, opportunity, entity, document_id, title)
        if scope is None:
            return None
        sources = (source,)
        key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                               "project_trace": title, "source": source})
        if self.store.find_task_by_key(run.run_id, key) is not None:
            return None
        task = QueryTask(
            task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id, "PROJECT_TRACE", title, source),
            run_id=run.run_id, opportunity_id=opportunity.opportunity_id, card_id="Q26", tool="search_records",
            target_gap="按同一项目追溯验收、计量、运行和新采购公告", sources=sources,
            params={"query": f'"{title}" 验收 计量 运行 检测设备 采购意向', "max_results": 10,
                    "project_seed_document_id": document_id, "project_seed_title": title},
            idempotency_key=key, query_version=1, status=TaskStatus.QUEUED, created_at=now, updated_at=now)
        self.store.add_task(task)
        self._record_card_once(run.run_id, opportunity.opportunity_id, card_id=task.card_id)
        self.store.log_event(run.run_id, "planning", EventType.FOLLOWUP_QUERY_PLANNED, {
            "task_id": task.task_id, "document_id": document_id, "project_title": title,
            "origin_page": scope.get("origin_page"), "sources": sources,
        }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        return task

    def _queue_lab_search(self, run: Run, opportunity: Opportunity, *, now: str) -> None:
        if (self.config.sources.get("S40") is None or getattr(self.registry, "offline_only", False)
                or not self.config.policy.permitted("public_search")):
            return
        budget = self.enforcer.budget(run.run_id, opportunity.opportunity_id)
        tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        if budget.cards_remaining <= 0 or budget.requests_remaining <= 1 or any(t.card_id == "Q04" for t in tasks):
            return
        self._queue_targeted_followup(run, opportunity, "Q04", f"lab:{opportunity.execution_unit}",
                                      f'"{opportunity.execution_unit}" 检测实验室 仪器及运行记录', ("S40",), {},
                                      "定位同执行单元的实验室与在用设备原件", now=now)

    def _linked_read_tasks(self, run: Run, opportunity: Opportunity, *, now: str,
                           lot_claims: Sequence[Claim] = (),
                           documents: Sequence[DocumentVersion] = ()) -> list[QueryTask]:
        if (getattr(self.registry, "offline_only", False) or self.cancel_token.cancelled
                or not self.config.policy.permitted("public_search")):
            return []
        is_lot = opportunity.opportunity_type == "procurement_lot"
        limit = min(2 if is_lot else 1, self.enforcer.budget(run.run_id, opportunity.opportunity_id).requests_remaining)
        if limit <= 0:
            return []
        link_key = "attachment_parent_id" if is_lot else "lab_parent_id"
        existing = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        experiment_parents = {}
        if not is_lot and documents:
            probe_ids = {task.task_id for task in existing if task.card_id == PROBE_CARD and task.params.get("experiment_probe")}
            if probe_ids:
                probe_reads = {task.task_id: task.params["search_task_id"] for task in existing
                               if task.tool == "read_document" and task.params.get("search_task_id") in probe_ids}
                experiment_parents = {doc_id: probe_reads[obs.task_id] for obs in
                                      self.store.list_observations(run.run_id, opportunity.opportunity_id)
                                      if obs.task_id in probe_reads for doc_id in obs.document_ids}
        ready = [task for task in existing if task.params.get(link_key) and task.status is TaskStatus.QUEUED]
        present = {str(task.params.get("url") or "") for task in existing if task.tool == "read_document"}
        legacy_upgrade = set()
        if is_lot and present:
            revised = {task.params.get("url") for task in existing if task.params.get("read_format") == "ole_word_text"}
            attachments = [doc for doc in self.store.list_documents(run.run_id)
                           if doc.url in present and (doc.identifiers or {}).get("procurement_attachment")]
            readable = {doc.url for doc in attachments if doc.access_level != AccessLevel.METADATA}
            legacy_upgrade = {doc.url for doc in attachments if "旧版 OLE Word" in (doc.notes or "")} - readable - revised
        if is_lot:
            ids = dict.fromkeys(cl.document_id for cl in lot_claims if cl.status is ClaimStatus.ACCEPTED)
            if opportunity.parent_opportunity_id:
                for observation in self.store.list_observations(run.run_id, opportunity.parent_opportunity_id):
                    if observation.tool == "read_document":
                        ids.update(dict.fromkeys(observation.document_ids))
            for observation in self.store.list_observations(run.run_id, opportunity.opportunity_id):
                if observation.tool == "read_document":
                    ids.update(dict.fromkeys(observation.document_ids))
            documents = [doc for doc_id in ids if (doc := self.store.find_document(doc_id)) is not None]
        candidates = []
        for doc in documents:
            if doc.run_id != run.run_id:
                continue
            identifiers = doc.identifiers or {}
            if is_lot:
                if doc.doc_type != DocType.PROCUREMENT_NOTICE or not identifiers.get("procurement_attachments"):
                    continue
                text = self.store.get_document_text(doc.document_id) or ""
                binding = procurement_attachment_binding(doc, text, documents=documents,
                                                         text_for=self.store.get_document_text)
                if binding is None or not all(util.norm_for_match(value).casefold() == util.norm_for_match(expected).casefold()
                                              for value, expected in zip(binding, (opportunity.buyer, opportunity.project_ref))):
                    continue
                links = identifiers["procurement_attachments"]
            elif doc.source_id in {"S33", "S40"}:
                links = identifiers.get("lab_links") or ()
            elif doc.source_id == "S41" and any((identifiers.get("project_trace") or {}).get(key)
                                                 for key in ("bound", "parent_project_only")):
                links = identifiers.get("project_links") or ()
            else:
                continue
            for link in links:
                title = str(link.get("title") or "")
                if is_lot:
                    priority = {"delivery_acceptance": -3, "calibration": -2, "operating_log": -1,
                                "tender_specification": 0, "evaluation": 1, "contract": 2,
                                "publication": 3}.get(link.get("attachment_role"), 4)
                else:
                    priority = 0 if re.search(r"样品(?:管理|送样)|运行记录|设备清单", title) else 1
                    if doc.document_id in experiment_parents and re.search(r"运行记录|交接.*记录|批次.*台账", title):
                        priority = -1
                candidates.append((priority, doc, link))
        for _, doc, link in sorted(candidates, key=lambda value: value[0]):
            if len(ready) >= limit:
                break
            url = str(link.get("url") or "")
            word_file = is_lot and link.get("expected_type") == "doc"
            if (not url or (url in present and not (word_file and url in legacy_upgrade))
                    or not self.config.policy.domain_allowed(url)):
                continue
            key_fields = {"run": run.run_id, "opportunity": opportunity.opportunity_id,
                          "read": url, "source": doc.source_id}
            params = {"url": url, "source_id": doc.source_id, "max_chars": 60000 if is_lot else 28000,
                      "expected_type": str(link.get("expected_type") or "html"), link_key: doc.document_id}
            if doc.source_id == "S41":
                params["project_search_task_id"] = doc.identifiers["project_trace"]["search_task_id"]
                params["expected_type"] = DocType.PROJECT_RECORD.value
            if search_id := experiment_parents.get(doc.document_id):
                params["search_task_id"] = search_id
            task_id = util.make_id("QT", run.run_id, opportunity.opportunity_id, "READ", url)
            if word_file:
                key_fields["read_format"] = params["read_format"] = "ole_word_text"
                task_id = util.make_id("QT", run.run_id, opportunity.opportunity_id, "READ", url, params["read_format"])
            key = util.digest_obj(key_fields)
            if self.store.find_task_by_key(run.run_id, key) is not None:
                continue
            task = QueryTask(
                task_id=task_id,
                run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
                card_id="READ", target_gap="回读标包原公告附件" if is_lot else "回读实验室原件链接的运行资料",
                tool="read_document", sources=(doc.source_id,),
                params=params,
                idempotency_key=key, query_version=1, status=TaskStatus.QUEUED, created_at=now, updated_at=now)
            self.store.add_task(task)
            self.store.log_event(run.run_id, "executing", EventType.READ_PLANNED, {
                "task_id": task.task_id, "url": url, "source_id": doc.source_id, link_key: doc.document_id,
                "origin_document_id": doc.document_id, "title": util.public_event_text(link.get("title")),
                "target_gap": task.target_gap,
            }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
            present.add(url)
            legacy_upgrade.discard(url)
            ready.append(task)
        return ready[:limit]

    def _run_linked_reads(self, reads: Sequence[QueryTask], run: Run, opportunity: Opportunity,
                          entity: Entity, round_index: int, *, now: str,
                          errors: list[str]) -> None:
        executions = self._execute_tasks(reads, run, opportunity, entity, round_index, now=now, errors=errors)
        self._settle_executions(run, opportunity, entity, executions, round_index, now=now)

    def _faculty_identity_excerpts(self, run: Run, opportunity: Opportunity) -> tuple[str, ...]:
        """Supply active appointments already verified in this opportunity to read selection."""
        cutoff = util.parse_date(run.cutoff_date)
        return tuple(part.quote for claim in self.store.list_claims(opportunity.opportunity_id, run.run_id)
                     if claim.judgment_key == "DIR-IDENTITY" and claim.status is ClaimStatus.ACCEPTED
                     and claim.support is Support.SUPPORT
                     and (source := self.store.find_document(claim.document_id)) is not None
                     and grant_campus_entry_url(source.url, self.config.policy)
                     and cutoff and util.in_window(util.parse_date(source.publish_date), cutoff,
                                                   self.config.thresholds.default_window_months)
                     for part in claim.citations)

    def _auto_read_tasks(self, executions: Sequence[Any], run: Run,
                         opportunity: Opportunity, entity: Entity, *, now: str, alternate_lab: bool = False,
                         skip_hosts: set[str | None] | None = None,
                         followup_search: QueryTask | None = None,
                         max_reads: int | None = None) -> list[QueryTask]:
        """Turn live search hits without a document version into read tasks.

        This is the host-side deterministic "读原件" step: the planner is not
        required to emit ``read`` for every hit, but an online search result can
        only become evidence after its original document has been read.
        """
        read_limit = 1 if alternate_lab or followup_search else self.reads_per_round
        followup = followup_search.params.get("evidence_followup", {}) if followup_search else {}
        if max_reads is not None:
            read_limit = min(read_limit, max_reads)
        if read_limit <= 0 or not self.config.policy.permitted("public_search"):
            return []
        existing_tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        existing = {str(t.params.get("url") or "") for t in existing_tasks if t.tool == "read_document"}
        academic = opportunity.track is Track.ACADEMIC
        observations = self.store.list_observations(run.run_id, opportunity.opportunity_id)
        read_urls = covered_read_urls(observations, existing_tasks, self._documents(run.run_id), self.config.policy)
        faculty_roots = set()
        identity_excerpts = None
        if academic:
            read_urls.update(certificate_failed_originals(observations, existing_tasks, self.config.policy))
            faculty_roots = faculty_candidate_roots(
                (item for obs in (*observations, *(result.observation for result in executions)) for item in obs.items),
                entity, self.config)
        explored_attachment = any(t.params.get("experiment_attachment_exploration") for t in existing_tasks)
        lot_lookup = opportunity.opportunity_type == "procurement_lot"
        seen_notices = set()
        if lot_lookup:
            for claim in self.store.list_claims(opportunity.opportunity_id, run.run_id):
                if claim.status is not ClaimStatus.ACCEPTED:
                    continue
                doc = self.store.find_document(claim.document_id)
                if doc is not None:
                    existing.add(doc.url)
                    if notice_id := (doc.identifiers or {}).get("notice_id"):
                        seen_notices.add((doc.source_id, notice_id))
        from ..tools.academic_identity import author_name_keys

        author_keys = set()
        if academic:
            for name in (entity.canonical_name, *entity.aliases):
                author_keys.update(author_name_keys(name))
        cutoff = util.parse_date(run.cutoff_date) if academic else None
        window_start = (util.window_start(cutoff, self.config.thresholds.default_window_months)
                        if cutoff else None)
        candidates = []
        expanded = set()
        profile_url = str((entity.attrs or {}).get("profile_url") or "").strip()
        focused_tasks = ({task.task_id: task.params["experiment_probe"]
                          for task in existing_tasks
                          if task.card_id == PROBE_CARD and task.params.get("experiment_probe")}
                         if academic else {})
        probe_focuses = {}
        exploratory = set()
        searches = {task.task_id: task for task in existing_tasks}
        ambiguous: dict[tuple[int, str, str], retrieval_relevance.Relevance] = {}
        strong_candidates: set[tuple[int, str, str]] = set()
        if (followup_search is None and not alternate_lab and academic and profile_url and "S29" in self.config.sources
                and not getattr(self.registry, "offline_only", False)
                and self.config.policy.domain_allowed(profile_url)
                and util.official_cn_domain_rank(profile_url) < 3):
            item = ObservationItem(item_id="", title=entity.canonical_name,
                                   url=profile_url, source_id="S29")
            candidates.append((-3, False, -1, item, "html"))
        for index, result in enumerate(executions):
            observation = result.observation
            if result.documents or not observation.items:
                continue
            if (observation.actual_params or {}).get("source_queries"):
                expanded.add(index)
            queried_author = ((observation.actual_params or {}).get("filters") or {}).get("author_name")
            expected_authors = author_keys | (author_name_keys(queried_author)
                                               if academic and isinstance(queried_author, str) else set())
            probe_focus = None
            if probe_data := focused_tasks.get(observation.task_id):
                origin_id = probe_data["document_id"]
                if origin_id not in probe_focuses:
                    origin = self.store.find_document(origin_id)
                    probe_focuses[origin_id] = find_experiment_focus(
                        self.store.list_observations(run.run_id, opportunity.opportunity_id),
                        {origin_id: origin} if origin else {}, self.store.get_document_text,
                        cutoff=run.cutoff_date, document_id=origin_id)
                probe_focus = probe_focuses[origin_id]
            for item in observation.items:
                if not item.url or item.url in existing or not self.config.policy.domain_allowed(item.url):
                    continue
                if item.source_id == "S39" and archive_read_rejection(
                    item, observation, existing_tasks, run.cutoff_date,
                ):
                    continue
                if followup.get("kind") == "issuer_disclosure" and not same_period_disclosure(
                    item, followup.get("year", ""), run.cutoff_date,
                ):
                    continue
                if faculty_roots and unrelated_faculty_candidate(item, entity, self.config, faculty_roots):
                    if identity_excerpts is None:
                        identity_excerpts = self._faculty_identity_excerpts(run, opportunity)
                    if unrelated_faculty_candidate(item, entity, self.config, faculty_roots,
                                                    identity_excerpts=identity_excerpts):
                        continue
                probe_state = ""
                if probe_data:
                    if not probe_focus:
                        continue
                    probe_state = probe_item_state(probe_focus, item.title, item.snippet,
                                                   names=(entity.canonical_name, *entity.aliases),
                                                   unit=entity.primary_unit)
                    if probe_state == "irrelevant" or (cutoff and
                            (published := util.parse_date(item.publish_date)) and published > cutoff):
                        continue
                    if probe_state == "attachment_lead":
                        from ..tools.connectors.lab_operations import official_lab_url

                        if explored_attachment or item.source_id != "S40" or not official_lab_url(item.url, self.config.policy):
                            continue
                        exploratory.add((index, item.url))
                identity = (item.source_id, item.identifiers.get("notice_id"))
                if lot_lookup and identity in seen_notices:
                    continue
                if lot_lookup and item.source_id == "S29":
                    from ..tools.connectors.project_trace import project_publisher

                    if not project_publisher(item.url, self.config.policy):
                        continue
                if alternate_lab and (item.source_id != "S40" or urlsplit(item.url).hostname in (skip_hosts or ())):
                    continue
                declaration = self.config.sources.get(item.source_id)
                connector_type = getattr(declaration, "connector", "") if declaration else ""
                if connector_type not in READABLE_CONNECTORS and not item.identifiers.get("discovery_domain"):
                    continue
                if (academic and connector_type == "crossref" and item.doc_type == DocType.OTHER
                        and item.identifiers.get("type") in {"component", "peer-review"}):
                    continue
                academic_paper = (academic and connector_type in {"openalex", "crossref", "paper_mcp"}
                                  and item.doc_type in {DocType.PAPER, DocType.OTHER})
                affiliation_matched = item.identifiers.get("author_affiliation_status") == "matched"
                if academic_paper and not affiliation_matched:
                    authors = item.raw.get("authors") or []
                    if isinstance(authors, str):
                        authors = [authors]
                    indexed_authors = {key for author in authors if isinstance(author, str)
                                       for part in re.split(r"[;；]", author) for key in author_name_keys(part)}
                    if indexed_authors and expected_authors and indexed_authors.isdisjoint(expected_authors):
                        continue
                expected_type = DocType.PAPER.value if item.doc_type is DocType.PAPER else "html"
                priority = 1
                if connector_type in ("openalex", "crossref"):
                    expected_type = "json"
                    priority = 2
                elif connector_type == "paper_mcp" and item.doc_type == DocType.PAPER:
                    expected_type = DocType.PAPER.value
                elif connector_type == "open_paper_methods":
                    expected_type = DocType.PAPER.value
                    priority = -1
                elif connector_type == "project_trace":
                    expected_type = (DocType.PROCUREMENT_NOTICE.value if item.identifiers.get("evidence_topic") == "procurement"
                                     else DocType.PROJECT_RECORD.value)
                    priority = -1.7
                elif connector_type == "regional_projects":
                    expected_type = str(item.doc_type)
                    priority = -1.9 if item.identifiers.get("regional_project") else -0.75
                elif connector_type == "cnbm_procurement":
                    expected_type = "procurement"
                    priority = -1.6 if item.identifiers.get("match_scope") == "project_capacity" else -1.8
                elif (connector_type in {"shared_instrument", "lab_operations"} or
                      item.doc_type is DocType.FACILITY_NOTICE):
                    expected_type = DocType.FACILITY_NOTICE.value
                    priority = -0.5
                    if item.identifiers.get("candidate_scope") == "named_group_lead":
                        priority = -1.4
                    elif academic and item.identifiers.get("evidence_topic") in {
                            "equipment_budget", "equipment_procurement"}:
                        priority = -1.05
                elif item.doc_type == DocType.PROCUREMENT_NOTICE:
                    expected_type = "procurement"
                    priority = 0
                elif item.doc_type == DocType.ANNUAL_REPORT:
                    expected_type = DocType.ANNUAL_REPORT.value
                    priority = 0
                elif item.doc_type == DocType.NEWS:
                    expected_type = DocType.NEWS.value
                if academic and item.identifiers.get("search_mode") == "academic_named_grants":
                    priority = -0.8
                if (followup_search and followup_search.card_id == "Q05"
                        and item.identifiers.get("grant_reference")):
                    expected_type = DocType.PROJECT_RECORD.value
                if item.identifiers.get("discovery_route") == "official_faculty_directory":
                    priority = -2
                elif (item.identifiers.get("discovery_route") == "official_project_directory"

                        or connector_type in {"procurement_publisher", "chengezhao_procurement",
                                              "guangdong_public_trading", "grant_directory"}):
                    priority = -1
                if (not academic and not opportunity.parent_opportunity_id
                        and connector_type == "company_site_directory"
                        and (item.identifiers.get("execution_unit") or item.identifiers.get("candidate_execution_unit"))):
                    priority = -2
                elif not academic and expected_type == DocType.ANNUAL_REPORT.value:
                    priority = -1.5
                if lot_lookup and item.source_id == "S29":
                    expected_type = DocType.PROCUREMENT_NOTICE.value
                if probe_state:
                    priority = {"batch_lead": -0.7, "platform_lead": 0.3, "attachment_lead": 1.4}[probe_state]
                if academic_paper:
                    if affiliation_matched:
                        priority = (0.25 if item.snippet else 0.5) - 0.1 * paper_task_priority(item)
                    elif connector_type == "paper_mcp":
                        priority = 3
                paper_date = util.parse_date(item.publish_date) if item.doc_type == DocType.PAPER else None
                if academic_paper and cutoff and paper_date and paper_date > cutoff:
                    continue
                if (academic_paper and not affiliation_matched
                        and retrieval_relevance.is_off_domain_paper(item, entity)):
                    continue
                if (opportunity.track is Track.ACADEMIC and not academic_paper
                        and not (alternate_lab or followup_search)):
                    anchored_depts = retrieval_relevance.extract_anchored_departments(
                        entity, self.store.list_claims(opportunity.opportunity_id, run.run_id),
                    )
                    if retrieval_relevance.is_cross_department_hit(
                        item, entity, anchored_departments=anchored_depts,
                    ):
                        self.store.log_event(run.run_id, "executing", EventType.SEMANTIC_REVIEW, {
                            "kind": retrieval_relevance.KIND, "outcome": "excluded_cross_department",
                            "candidate_item_id": item.item_id, "source_id": item.source_id,
                        }, opportunity_id=opportunity.opportunity_id,
                            task_id=observation.task_id, now=now, publish=False)
                        continue
                if followup.get("kind") == ALIAS_ROUTE and (
                    not academic_paper or not affiliation_matched or not paper_date
                    or not util.in_window(paper_date, cutoff,
                        self.config.thresholds.default_window_months)
                    or item.raw.get("is_retracted") is True
                ):
                    continue
                outside_window = bool(paper_date and window_start and cutoff
                                      and not window_start <= paper_date <= cutoff)
                if not (alternate_lab or followup_search):
                    relevance = retrieval_relevance.assess_candidate(
                        item, observation, searches.get(observation.task_id), opportunity,
                        entity, self.config.policy, connector=connector_type,
                    )
                    if relevance and relevance.verdict == "unrelated":
                        self.store.log_event(run.run_id, "executing", EventType.SEMANTIC_REVIEW, {
                            "kind": retrieval_relevance.KIND, "outcome": "excluded_campus_context",
                            "candidate_item_id": item.item_id, "source_id": item.source_id,
                        }, opportunity_id=opportunity.opportunity_id,
                            task_id=observation.task_id, now=now, publish=False)
                        continue
                    if (relevance and relevance.verdict == "ambiguous"
                            and not (cutoff and (published := util.parse_date(item.publish_date))
                                     and published > cutoff)
                            and not observation.actual_params.get("fixture_requests")):
                        ambiguous[index, item.source_id, item.url] = relevance
                    elif relevance and relevance.verdict == "strong":
                        strong_candidates.add((index, item.source_id, item.url))
                candidates.append((priority, outside_window, index, item, expected_type))
        tasks: list[QueryTask] = []
        selected: Counter[tuple[int, str]] = Counter()
        selected_sites: set[str] = set()
        selected_facility_topics: set[tuple[str, str]] = set()
        selected_procurement_observations: set[int] = set()
        faculty_selected = False
        ordered = sorted(candidates, key=lambda candidate: candidate[:2])
        preferences = {}
        if (self.read_ranking == "rules" and not (alternate_lab or followup_search or lot_lookup)
                and opportunity.opportunity_type != "project_research"):
            questions = {}
            for index, result in enumerate(executions):
                task = searches.get(result.observation.task_id)
                if (task is not None and not any(task.params.get(field) for field in (
                        "evidence_followup", "experiment_probe", "academic_discovery", "project_seed_document_id"))
                        and not (task.params.get("filters") or {}).get("origin_document_id")):
                    questions[index] = task
            ordered, preferences = reorder_read_candidates(
                ordered, questions, entity=entity, opportunity=opportunity, cutoff=run.cutoff_date,
                thresholds=self.config.thresholds, use_local_embedding=True)
        if expanded:
            sources_by_observation: dict[int, set[str]] = {}
            for _, _, index, item, _ in ordered:
                if index in expanded:
                    sources_by_observation.setdefault(index, set()).add(item.source_id)
            seen_sources = set()
            preferred, deferred = [], []
            for candidate in ordered:
                _, _, index, item, _ = candidate
                key = (index, item.source_id)
                if len(sources_by_observation.get(index, ())) > 1 and key in seen_sources:
                    deferred.append(candidate)
                else:
                    preferred.append(candidate)
                    seen_sources.add(key)
            ordered = preferred + deferred

        def is_faculty(candidate: ReadCandidate) -> bool:
            _, _, index, item, _ = candidate
            return academic and (index == -1
                                 or item.identifiers.get("discovery_route") == "official_faculty_directory")

        faculty_slots = [i for i, candidate in enumerate(ordered) if is_faculty(candidate)]
        ranked_faculty = sorted((ordered[i] for i in faculty_slots), key=lambda candidate: (
            candidate[2] != -1,
            faculty_profile_rank(candidate[3], entity, self.config.policy),
        ))
        for slot, candidate in zip(faculty_slots, ranked_faculty, strict=True):
            ordered[slot] = candidate
        if self.low_yield_routing and ambiguous and strong_candidates:
            history = RouteHistory(opportunity, existing_tasks, observations)
            for index, result in enumerate(executions):
                search = searches.get(result.observation.task_id)
                if not search or not (low := history.low_counts(search.card_id, "read_document")):
                    continue
                for pos, (_, _, group, item, _) in enumerate(ordered):
                    weak = (index, item.source_id, item.url)
                    if group != index or weak not in ambiguous or low[item.source_id] < 2:
                        continue
                    preference = preferences.get((index, item.source_id, item.url))
                    if preference and (preference.hybrid_boost or preference.adjustment < 0):
                        continue
                    alternate = next((
                        offset for offset in range(pos + 1, len(ordered))
                        if ordered[offset][:3] == ordered[pos][:3]
                        and (peer := ordered[offset][3]).source_id != item.source_id
                        and (index, peer.source_id, peer.url) in strong_candidates
                        and not low[peer.source_id]
                    ), None)
                    if alternate is not None:
                        ordered[pos], ordered[alternate] = ordered[alternate], ordered[pos]
                        self.store.log_event(run.run_id, "executing", "retrieval_read_route", {
                            "reason": "low_yield_read_entry", "card_id": search.card_id,
                            "previous_source": item.source_id, "previous_item_id": item.item_id,
                            "preferred_source": peer.source_id, "preferred_item_id": peer.item_id,
                        }, opportunity_id=opportunity.opportunity_id,
                            task_id=search.task_id, now=now)
                        break
        review_considered = False
        for position in range(len(ordered)):
            candidate = ordered[position]
            priority, _, index, item, expected_type = candidate
            if len(tasks) >= read_limit:
                break
            is_exploratory = (index, item.url) in exploratory
            if is_exploratory and explored_attachment:
                continue
            evidence_topic = str(item.identifiers.get("evidence_topic") or "")
            regional_topic = evidence_topic if item.source_id == "S43" else ""
            observation_key = (index, regional_topic)
            scoped_project = followup_search and followup_search.params.get("project_evidence_topic")
            url_key = original_url_key(item.url, self.config.policy)
            if (selected[observation_key] >= (1 if regional_topic or scoped_project else self.reads_per_observation)
                    or item.url in existing or url_key in read_urls):
                continue
            faculty = is_faculty(candidate)
            if faculty and faculty_selected:
                continue
            facility_topic = ("" if evidence_topic else item.source_id, evidence_topic)
            if expected_type == DocType.FACILITY_NOTICE.value and facility_topic in selected_facility_topics:
                continue
            if (item.source_id == "S42" and index in selected_procurement_observations
                    and not lot_lookup and opportunity.opportunity_type != "project_research"):
                continue
            site = util.norm_for_match(str(item.identifiers.get("execution_unit")
                                           or item.identifiers.get("candidate_execution_unit") or "")) if priority == -2 else ""
            if site in selected_sites or (site and len(selected_sites) >= MAX_SITE_OPPORTUNITIES_PER_GROUP):
                continue
            if not review_considered and (index, item.source_id, item.url) in ambiguous:
                slots = min(read_limit - len(tasks),
                            self.reads_per_observation - selected[observation_key])
                review_considered = self._review_ordinary_read_choices(
                    ordered, position, slots, ambiguous, read_urls, existing,
                    searches[executions[index].observation.task_id], observations,
                    run, opportunity, entity, now=now, queued_reads=len(tasks),
                )
                if review_considered:
                    priority, _, index, item, expected_type = ordered[position]
            read_source = item.source_id
            if (academic and not followup_search and item.source_id == "S05" and "S29" in self.config.sources
                    and item.identifiers.get("discovery_route") == "academic_grant_profile_navigation"):
                read_source = "S29"
            params = {
                "url": item.url,
                "source_id": read_source,
                "expected_type": expected_type,
                "candidate_scope": str(item.identifiers.get("candidate_scope") or ""),
                "max_chars": (46000 if item.source_id == "S43" else 36000 if item.source_id == "S41" else
                              24000 if expected_type == DocType.ANNUAL_REPORT.value else 20000),
            }
            if index >= 0:
                params["search_task_id"] = executions[index].observation.task_id
            if is_exploratory:
                params["experiment_attachment_exploration"] = True
            if followup_search:
                params["evidence_followup_search_task_id"] = followup_search.task_id
                if (academic and expected_type == DocType.PAPER.value
                        and followup_search.params.get("gap_source_followup")):
                    params["paper_execution_focus"] = True
                if followup_search.params.get("procurement_scope") == "institution":
                    params["institution_procurement_search_task_id"] = followup_search.task_id
                    params["expected_type"] = DocType.PROCUREMENT_NOTICE.value
            if item.source_id == "S39" and item.identifiers.get("doi"):
                params["document_ref"] = item.identifiers["doi"]
            if lot_lookup and index >= 0:
                params["lot_search_task_id"] = executions[index].observation.task_id
            elif item.source_id in {"S41", "S42"} and index >= 0:
                params["project_search_task_id"] = executions[index].observation.task_id
            elif item.source_id == "S43" and index >= 0:
                params["regional_search_task_id"] = executions[index].observation.task_id
            key = util.digest_obj({"run": run.run_id,
                                   "opportunity": opportunity.opportunity_id,
                                   "read": item.url, "source": read_source})
            if self.store.find_task_by_key(run.run_id, key) is not None:
                continue
            task = QueryTask(
                task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id,
                                     "READ", item.url),
                run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
                card_id="READ", target_gap=(followup_search.target_gap if followup_search else
                                            "复核名单提供的官方主页" if index == -1 else "读原件"),
                tool="read_document", sources=(read_source,), params=params,
                depends_on=(params["search_task_id"],) if index >= 0 else (),
                idempotency_key=key, query_version=1, status=TaskStatus.QUEUED,
                created_at=now, updated_at=now,
            )
            self.store.add_task(task)
            explored_attachment = explored_attachment or is_exploratory
            existing.add(item.url)
            read_urls.add(url_key)
            if faculty:
                faculty_selected = True
            tasks.append(task)
            selected[observation_key] += 1
            if expected_type == DocType.FACILITY_NOTICE.value:
                selected_facility_topics.add(facility_topic)
            if item.source_id == "S42":
                selected_procurement_observations.add(index)
            if site:
                selected_sites.add(site)
            if read_source != item.source_id:
                read_reason = "基金检索命中依托单位主页，沿该官网回读公开正文，核对项目编号与角色"
            elif index < 0:
                read_reason = "名单提供的官方主页"
            elif faculty:
                read_reason = "按姓名、单位、研究方向和来源排序，回读首位师资目录候选"
            elif item.identifiers.get("author_affiliation_status") == "matched":
                read_reason = "候选作者和单位匹配，回读正文核对研究内容"
            elif item.source_id == "S39" and item.identifiers.get("doi"):
                read_reason = "已定位论文 DOI，回读开放方法与结果"
            elif is_exploratory:
                read_reason = "同机构的官方页面提供附件入口，回读核对批次运行记录"
            elif executions[index].observation.task_id in focused_tasks:
                read_reason = "有同类样品或表征平台线索，回读核对实际批次、时间点和执行方"
            else:
                read_reason = "回读检索命中的原文"
            target_gap = (self._reading_question(run.run_id, executions[index].observation)
                          if index >= 0 else "")
            preference = preferences.get((index, item.source_id, item.url))
            self.store.log_event(run.run_id, "executing", EventType.READ_PLANNED, {
                "task_id": task.task_id, "url": item.url, "source_id": read_source,
                **({"discovery_source_id": item.source_id} if read_source != item.source_id else {}),
                "title": util.public_event_text(item.title),
                "target_gap": util.public_event_text(target_gap or task.target_gap),
                "decision_summary": read_reason,
                **({"read_ranking": {"base_priority": priority, **preference.audit()}} if preference else {}),
                **({"search_task_id": params["search_task_id"]} if "search_task_id" in params else {}),
            }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        if not alternate_lab and len(tasks) < read_limit:
            # Preserve every normal read, including first/urgent originals, before exploring.
            lead = self._candidate_review_task(
                executions, observations, existing_tasks, tasks, run, opportunity, entity,
                read_urls=read_urls, now=now, followup_search=followup_search,
            )
            if lead is not None:
                tasks.append(lead)
        return tasks

    def _review_ordinary_read_choices(
        self, ordered: list[ReadCandidate], position: int, slots: int,
        ambiguous: Mapping[tuple[int, str, str], retrieval_relevance.Relevance],
        read_urls: set[str], existing: set[str], search: QueryTask,
        observations: Sequence[ToolObservation], run: Run, opportunity: Opportunity, entity: Entity,
        *, now: str, queued_reads: int,
    ) -> bool:
        """Review peers competing for a read and preserve all protected positions."""
        from .candidate_review import candidate_read_blocked

        priority, outside_window, index, item, expected_type = ordered[position]
        if (
            not 0 < slots < retrieval_relevance.MAX_CANDIDATES
            or outside_window or priority == -2
            or getattr(self.registry, "offline_only", False)
            or "read_document" not in self.config.policy.tool_allowlist
            or self._sources_open(run.run_id, (item.source_id,))
            or candidate_read_blocked(item.url, observations, ())
        ):
            return False
        batch: list[tuple[int, ObservationItem, retrieval_relevance.Relevance]] = []
        seen = set(read_urls)
        for offset in range(position, len(ordered)):
            peer_priority, peer_window, peer_index, peer, peer_type = ordered[offset]
            if (
                (peer_priority, peer_window, peer_index, peer.source_id, peer_type)
                != (priority, outside_window, index, item.source_id, expected_type)
                or peer.url in existing
                or candidate_read_blocked(peer.url, observations, ())
            ):
                continue
            relevance = ambiguous.get((peer_index, peer.source_id, peer.url))
            key = original_url_key(peer.url, self.config.policy)
            if relevance is None or key in seen:
                continue
            seen.add(key)
            batch.append((offset, peer, relevance))
            if len(batch) == retrieval_relevance.MAX_CANDIDATES:
                break
        if len(batch) <= slots:
            return False
        kind = retrieval_relevance.KIND
        if any(
            event["payload"].get("kind") == kind and "eligible" in event["payload"]
            for event in self.store.list_events(
                run.run_id, opportunity_id=opportunity.opportunity_id,
                event_type=EventType.SEMANTIC_REVIEW,
            )
        ):
            return True
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        if (self._check_round(run, opportunity, claims)
                or self._q_spare_requests(run, opportunity, entity, claims) <= queued_reads):
            return False
        audit: dict[str, Any] = {
            "kind": kind, "model_anchor_task_id": search.task_id, "model_requests": 0,
            "eligible": [{"number": number, "candidate_item_id": peer.item_id}
                         for number, (_, peer, _) in enumerate(batch, 1)],
        }
        selected = self._bounded_candidate_choice(
            run, opportunity, audit, retrieval_relevance.SYSTEM,
            retrieval_relevance.review_payload(search, [relevance for _, _, relevance in batch]),
            now=now,
        )
        if selected is not None:
            offset, chosen, _ = batch[selected]
            preferred = ordered[offset]
            for peer_index in range(selected, 0, -1):
                ordered[batch[peer_index][0]] = ordered[batch[peer_index - 1][0]]
            ordered[position] = preferred
            audit["selected_candidate_item_id"] = chosen.item_id
        self.store.log_event(run.run_id, "gap_check", EventType.SEMANTIC_REVIEW, audit,
                             opportunity_id=opportunity.opportunity_id,
                             task_id=search.task_id, now=now, publish=False)
        return True

    def _candidate_review_task(
        self, executions: Sequence[Any], observations: Sequence[ToolObservation],
        existing_tasks: Sequence[QueryTask], normal_reads: Sequence[QueryTask],
        run: Run, opportunity: Opportunity, entity: Entity, *,
        read_urls: set[str], now: str, followup_search: QueryTask | None,
    ) -> QueryTask | None:
        """Review a bounded shortlist and spend at most one spare original-read slot."""
        from .candidate_review import (
            KIND,
            MAX_CANDIDATES,
            POOL,
            SOURCE,
            SYSTEM,
            candidate_read_blocked,
            candidate_scope_allowed,
            eligible_candidates,
            review_payload,
        )

        if (
            not candidate_scope_allowed(opportunity)
            or self.cancel_token.cancelled or self._deadline_reached(run, self.clock())
            or getattr(self.registry, "offline_only", False)
            or self._sources_open(run.run_id, (SOURCE,))
            or not any(obs.actual_params.get(POOL) for obs in (
                *(execution.observation for execution in executions), *observations,
            ))
        ):
            return None
        run_id, oid = run.run_id, opportunity.opportunity_id
        claims = self.store.list_claims(oid, run_id)
        if self._check_round(run, opportunity, claims):
            return None
        if self._q_spare_requests(run, opportunity, entity, claims) <= len(normal_reads):
            return None
        if any(event["payload"].get("kind") == KIND for event in self.store.list_events(
            run_id, opportunity_id=oid, event_type=EventType.SEMANTIC_REVIEW,
        )):
            return None

        searches = {task.task_id: task for task in existing_tasks if task.tool == "search_records"}
        reads = [task for task in (*existing_tasks, *normal_reads) if task.tool == "read_document"]
        read_keys = {util.url_key(str(task.params.get("url") or "")) for task in reads}
        ordinary_hits = {util.url_key(item.url) for obs in (
            *observations, *(execution.observation for execution in executions),
        ) for item in obs.items}
        read_counts = Counter(task.params.get("search_task_id") for task in reads)
        source = self.config.sources.get(SOURCE)
        if source is None or source.connector != "bocha":
            return None
        _, refused = self.store.external_request_activity(run_id, oid)
        batch: list[tuple[QueryTask, ToolObservation, Mapping[str, Any]]] = []
        visited: set[str] = set()
        for obs in (*(execution.observation for execution in executions), *reversed(observations)):
            search = searches.get(obs.task_id)
            if (
                not search or obs.observation_id in visited
                or (followup_search and search.task_id != followup_search.task_id)
                or read_counts[search.task_id] >= self.reads_per_observation
                or not (card := self.config.cards.get(search.card_id))
                or SOURCE not in card.source_ids
            ):
                continue
            visited.add(obs.observation_id)
            for candidate in eligible_candidates(
                obs, search, opportunity, self.config.policy, run.cutoff_date, refused,
            ):
                url = candidate["url"]
                key = util.url_key(url)
                if (key in read_keys or key in ordinary_hits
                        or original_url_key(url, self.config.policy) in read_urls
                        or candidate_read_blocked(url, observations, ())):
                    continue
                read_keys.add(key)
                batch.append((search, obs, candidate))
                if len(batch) == MAX_CANDIDATES:
                    break
            if len(batch) == MAX_CANDIDATES:
                break
        if not batch:
            return None

        anchor = batch[0][0].task_id
        audit: dict[str, Any] = {
            "kind": KIND, "model_anchor_task_id": anchor, "model_requests": 0,
            "eligible": [{"number": number, "card_id": search.card_id,
                          "search_task_id": search.task_id, "observation_id": obs.observation_id,
                          "candidate_id": candidate["id"]}
                         for number, (search, obs, candidate) in enumerate(batch, 1)],
        }
        selected = self._bounded_candidate_choice(
            run, opportunity, audit, SYSTEM,
            review_payload([(search.card_id, candidate) for search, _, candidate in batch]),
            now=now,
        )
        if selected is None:
            self.store.log_event(run_id, "gap_check", EventType.SEMANTIC_REVIEW, audit,
                                 opportunity_id=oid, task_id=anchor, now=now, publish=False)
            return None
        search, obs, candidate = batch[selected]
        url = candidate["url"]
        marker = {"candidate_id": candidate["id"], "observation_id": obs.observation_id}
        key = util.digest_obj({"run": run_id, "opportunity": oid, "read": url, "source": SOURCE})
        task = QueryTask(
            task_id=util.make_id("QT", run_id, oid, "READ", url),
            run_id=run_id, opportunity_id=oid, card_id="READ",
            target_gap="复判同主体候选并核对可归属原件",
            tool="read_document", sources=(SOURCE,), depends_on=(search.task_id,),
            params={"url": url, "source_id": SOURCE, "expected_type": "html", "max_chars": 20000,
                    "search_task_id": search.task_id, KIND: marker},
            idempotency_key=key, query_version=1, status=TaskStatus.QUEUED,
            created_at=now, updated_at=now,
        )
        audit["selected"] = {
            "read_task_id": task.task_id, "search_task_id": search.task_id, **marker,
        }
        self.store.log_event(run_id, "gap_check", EventType.SEMANTIC_REVIEW, audit,
                             opportunity_id=oid, task_id=search.task_id, now=now, publish=False)
        self.store.add_task(task)
        self.store.log_event(run_id, "executing", EventType.READ_PLANNED, {
            "task_id": task.task_id, "source_id": SOURCE, "search_task_id": search.task_id,
            "target_gap": task.target_gap, "decision_summary": task.target_gap, KIND: marker,
        }, opportunity_id=oid, task_id=task.task_id, now=now)
        return task

    def _bounded_candidate_choice(
        self, run: Run, opportunity: Opportunity, audit: dict[str, Any], system: str,
        payload: str, *, now: str,
    ) -> int | None:
        """Make at most one transported candidate review using the active budget hook."""
        from .candidate_review import selected_index

        run_id, oid = run.run_id, opportunity.opportunity_id
        anchor = audit["model_anchor_task_id"]
        kind = audit["kind"]
        chat = getattr(self.planner, "_chat", None)
        hook = getattr(self.planner, "_model_call_hook", None)
        set_hook = getattr(self.planner, "set_model_call_hook", None)
        set_scope = getattr(self.planner, "set_request_scope", None)
        scope = getattr(self.planner, "_request_scope", None)
        llm = getattr(self.planner, "llm", None)
        budget = self.enforcer.budget(run_id, oid)
        selected = None
        if not all(map(callable, (chat, hook, set_hook, set_scope))) or llm is None:
            audit["outcome"] = "fallback_no_budgeted_model"
        elif budget.model_calls_used + 2 >= self.enforcer.model_calls_per_opportunity:
            audit["outcome"] = "fallback_model_reserve"
        else:
            self.store.log_event(run_id, "gap_check", EventType.SEMANTIC_REVIEW, {
                **audit, "outcome": "started",
            }, opportunity_id=oid, task_id=anchor, now=now, publish=False)

            def reserve() -> None:
                if audit["model_requests"]:
                    raise ModelBudgetExceeded(1, 1)
                hook()
                audit["model_requests"] += 1

            def one_call(system: str, payload: str) -> Any:
                return chat(system, payload, max_tokens=min(128, llm.reading_max_tokens),
                            timeout=llm.reading_timeout)

            set_hook(reserve)
            set_scope(RequestScope(
                self.store, run_id, oid, anchor, self.scheduling or Scheduling(),
                self.cancel_token, self._time_remaining,
            ))
            try:
                reply = self._auxiliary_model_call(
                    run, opportunity, kind, one_call, system, payload, now=now, task_id=anchor,
                )
                if audit["model_requests"] == 1:
                    selected, audit["outcome"] = selected_index(reply, len(audit["eligible"]))
                else:
                    audit["outcome"] = "fallback_no_model_request"
            except RunCancelled:
                raise
            except ModelBudgetExceeded:
                audit["outcome"] = "fallback_model_budget"
            except Exception as exc:  # noqa: BLE001 - preserve the read plan on model failure.
                audit.update(outcome="fallback_model_error", error=type(exc).__name__)
            finally:
                set_hook(hook)
                set_scope(scope)

        return selected

    def _reading_question(self, run_id: str, observation: ToolObservation) -> str:
        try:
            task = self.store.get_task(observation.task_id, run_id)
        except StoreError:
            return ""
        read_card = task_question_card(task)
        paper_focus = PAPER_EXECUTION_FOCUS if task.params.get("paper_execution_focus") else ""
        origin = (task.params.get("evidence_followup_search_task_id")
                  or task.params.get("search_task_id") or task.params.get("article_search_task_id"))
        if origin and not read_card:
            try:
                task = self.store.get_task(origin, run_id)
            except StoreError:
                pass
        card = self.config.cards.get(read_card or task_question_card(task))
        target = task.target_gap if task.target_gap != "读原件" else ""
        facts = card.expected_facts if card else ()
        fact_limit = 6 if card and card.source_queries else 4
        decision = task.params.get("evidence_decision") or {}
        comparison = decision.get("comparison") or {}
        return "\n".join(part for part in (paper_focus, target, decision.get("expected_change"), comparison.get("discriminator"),
                                          "、".join(facts[:fact_limit])) if part)

    def _reading_context_for_execution(self, run: Run, opportunity: Opportunity,
                                       entity: Entity, result: Any, *,
                                        now: str) -> ReadingContext | None:
        from ..evidence.issuer_facts import issuer_report_proposals

        if self.cancel_token.cancelled:
            raise RunCancelled(self.cancel_token.reason)
        observation = result.observation
        if not result.documents:
            return None
        if all((doc.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"
               for doc in result.documents):
            return None
        if not self.config.policy.permitted("claim_submit"):
            self.store.log_event(run.run_id, "verifying", "claim_submit_denied", {
                "observation_id": observation.observation_id,
                "reason": RC.P_CLAIM_SUBMIT_DENIED,
            }, opportunity_id=opportunity.opportunity_id, now=now)
            return None
        result_documents = {d.document_id: d for d in result.documents}
        result_texts = dict(result.texts or {})
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        question = self._reading_question(run.run_id, observation)
        rule_proposals = [proposal for doc in result.documents if doc.doc_type is DocType.ANNUAL_REPORT
                          for proposal in issuer_report_proposals(
                              doc, result_texts.get(doc.document_id, ""), entity, opportunity, self.config)]
        rule_facts: tuple[Claim, ...] = ()
        if rule_proposals:
            # Verify against the delivered original without advancing the ledger's claim sequence.
            verify_context = VerifyContext(
                run_id=run.run_id, cutoff=util.parse_date(run.cutoff_date), config=self.config,
                store=None, opportunity=opportunity, entity=entity,
                documents=result_documents, texts=result_texts,
            )
            rule_facts = tuple(decision.claim for decision in verify_batch(rule_proposals, verify_context, now=now)
                               if decision.accepted and decision.claim is not None)
        if rule_facts:
            question = ("优先核对年报尚未覆盖的研发投入比例、项目经费及用途、实际执行单元、"
                        "已实施的技术流程、设备在用和数据接口。财务数字按报告期与集团或单体口径核对。\n"
                        + question)
        paper_questions = []
        source_card = ""
        if opportunity.track is Track.ACADEMIC and any(doc.doc_type is DocType.PAPER for doc in result.documents):
            gaps = self.store.list_gaps(opportunity.opportunity_id, run.run_id, status="open")
            try:
                source_task = self.store.get_task(observation.task_id, run.run_id)
                source_card = task_question_card(source_task)
                origin = (source_task.params.get("evidence_followup_search_task_id")
                          or source_task.params.get("search_task_id"))
                if origin and not source_card:
                    source_card = task_question_card(self.store.get_task(origin, run.run_id))
            except StoreError:
                pass
            playbook = self.config.playbooks.get(opportunity.track.value)
            cards = dict.fromkeys((
                *((source_card,) if source_card else ()),
                "Q03", "Q04", "Q28",
                *(card for gap in gaps for card in gap.suggested_cards),
                *(playbook.first_round if playbook and not gaps else ()),
            ))
            for card_id in cards:
                card = self.config.cards.get(card_id)
                if card and len(paper_questions) < 7:
                    question_text = "、".join(card.expected_facts)[:160] or card.task
                    paper_questions.append((card_id, question_text))
            if all(topic_only_abstract(doc) for doc in result.documents):
                question += "\n围绕材料和实验场景，找可向评估对象核实的需求苗头。"
            else:
                question += ("\n围绕同一个材料或样品，核对计算候选是否做成实体、如何制备、如何测量及哪一方执行。"
                             "从方法、作者贡献或致谢追查仪器、场站、合作方、项目编号。"
                             "提取已报告的批次、手工逐件处理、重复劳动与程序化步骤，再核对等待、重测和反馈。")
        return build_reading_context(
            run=run, opportunity=opportunity, entity=entity, observation=observation,
            documents=result_documents, texts=result_texts, claims=claims,
            question=question, paper_questions=tuple(paper_questions),
            rule_verified_facts=rule_facts,
            requested_passages=tuple(observation.actual_params.get("retained_passages") or ()))

    def _can_inspect_article(self, context: ReadingContext) -> bool:
        return (callable(getattr(self.planner, "inspect_article", None))
                and context.opportunity.track is Track.ACADEMIC
                and bool(context.documents)
                and all(doc.doc_type is DocType.PAPER
                        and doc.access_level in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT, AccessLevel.ABSTRACT}
                        and context.text_for(doc.document_id)
                        for doc in context.documents.values()))

    def _can_inspect_document(self, context: ReadingContext) -> bool:
        char_budget = getattr(getattr(self.planner, "context_budget", None), "max_document_chars", 4000)
        return (callable(getattr(self.planner, "inspect_document", None))
                and any(doc.doc_type is not DocType.PAPER
                        and doc.access_level in (AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT)
                        and (self._is_academic_web_original(context, doc)
                             or (bool(context.question) and len(context.text_for(doc.document_id)) > char_budget))
                        for doc in context.documents.values()))

    @staticmethod
    def _is_academic_web_original(context: ReadingContext, document: DocumentVersion) -> bool:
        return (context.opportunity.track is Track.ACADEMIC and bool(context.text_for(document.document_id))
                and bool((document.identifiers or {}).get("html_body_scope")
                         or document.source_id in {"S29", "S33"} and document.doc_type in {DocType.NEWS, DocType.OTHER}))

    def _read_claim_proposals(self, context: ReadingContext, *,
                              allow_additional: bool, review: bool = False) -> tuple[Sequence[Any], dict[str, Any]]:
        if review:
            reading = self.planner.review_evidence(context)
        elif self._can_inspect_article(context):
            reading = self.planner.inspect_article(context, allow_additional_read=allow_additional)
        elif self._can_inspect_document(context):
            reading = self.planner.inspect_document(context, allow_additional_read=allow_additional)
        else:
            return self.planner.propose_claims(context), {}
        leads = []
        for lead in reading.leads:
            document = context.documents[lead["document_id"]]
            leads.append({**lead, "title": document.title,
                          "doi": normal_doi((document.identifiers or {}).get("doi"))})
        return reading.claims, {"leads": leads,
                                "inspected_passages": list(reading.inspected_passages),
                                "additional_reads": reading.additional_reads,
                                 "workflow_groups": getattr(reading, "workflow_groups", 0),
                                "role_check": getattr(reading, "role_check", ""),
                                 "reviewed_document_ids": getattr(reading, "reviewed_document_ids", None),
                                "claim_rejections": dict(getattr(reading, "claim_rejections", ())),
                                "missing_fields": list(getattr(reading, "missing_fields", ())),
                                "decision_summary": util.public_event_text(reading.decision_summary, sys.maxsize),
                                "section_refs": [util.public_event_text(ref) for ref in reading.section_refs[:6]],
                                "impact": reading.impact}

    def _read_original(self, context: ReadingContext, *, allow_additional: bool, now: str,
                       review: bool = False, rejection_recheck: bool = False,
                       ) -> tuple[Sequence[Any], dict[str, Any]]:
        self.cancel_token.check()
        planner_name = str(getattr(self.planner, "name", "") or "")
        if planner_name in ("", "heuristic"):
            return self._read_claim_proposals(context, allow_additional=allow_additional)
        run_id = context.run.run_id
        opportunity_id = context.opportunity.opportunity_id
        observation = context.observation
        task_id = observation.task_id or None
        scope = {"opportunity_id": opportunity_id, "task_id": task_id}
        kind = "evidence_review" if review else "reading"
        details: dict[str, Any] = {"planner": planner_name, "kind": kind,
                                   "observation_id": observation.observation_id}
        if context.rule_verified_facts:
            details["rule_verified_facts"] = [
                {"document_id": fact.document_id, "judgment_key": fact.judgment_key}
                for fact in context.rule_verified_facts
            ]
        self.store.log_event(run_id, "verifying", EventType.MODEL_CALL_STARTED, details, **scope, now=now)
        started = time.perf_counter()
        article_reading: dict[str, Any] = {}
        summary = impact = error = ""
        try:
            with self._model_stream(run_id, opportunity_id, "verifying", kind=kind, task_id=task_id):
                proposals, article_reading = self._read_claim_proposals(
                    context, allow_additional=allow_additional, review=review)
            self.cancel_token.check()
            error = util.public_event_text(getattr(self.planner, "last_error", ""), 200)
            if article_reading:
                summary = article_reading["decision_summary"]
                impact = article_reading["impact"]
            else:
                summary = util.public_event_text(getattr(self.planner, "reading_summary", ""), sys.maxsize)
                if error:
                    impact = "rules_reading"
        except RunCancelled as exc:
            self.store.log_event(run_id, "verifying", EventType.MODEL_CALL_CANCELLED, {
                **details, "reason": util.public_event_text(exc.reason),
            }, **scope, now=self.clock())
            raise
        except ModelBudgetExceeded as exc:
            fallback = None if review else getattr(self.planner, "fallback", None)
            proposals = fallback.propose_claims(context) if fallback is not None else []
            error = util.public_event_text(str(exc), 200)
            impact = "rules_reading" if fallback is not None else "no_reading_proposals"
        except Exception as exc:
            proposals = []
            error = util.public_event_text(f"{type(exc).__name__}: {exc}", 200)
        fallback_used = impact in {"rules_reading", "kept_first_read"}
        details.update(duration_ms=int((time.perf_counter() - started) * 1000), actions=len(proposals),
                       error=error, fallback=fallback_used,
                       impact=impact or ("no_reading_proposals" if not proposals else ""),
                       target_gap=util.public_event_text(context.question, 240), decision_summary=summary,
                       document_refs=[f"{doc.document_id} {util.public_event_text(doc.title, 90)}"
                                      for doc in context.documents.values()])
        if article_reading:
            details.update(article_passages=len(article_reading["inspected_passages"]),
                           additional_reads=article_reading["additional_reads"],
                           article_leads=len(article_reading["leads"]), section_refs=article_reading["section_refs"],
                           missing_fields=article_reading["missing_fields"],
                           lead_labels=[util.public_event_text(lead["value"], 75) for lead in article_reading["leads"][:4]])
            if article_reading["claim_rejections"]:
                details["claim_rejections"] = article_reading["claim_rejections"]
        if rejection_recheck:
            details = {
                "kind": RECHECK_KIND, "observation_id": observation.observation_id,
                "duration_ms": details["duration_ms"], "actions": len(proposals),
                "fallback": fallback_used, "failed": bool(error),
            }
        self.store.log_event(run_id, "verifying", EventType.MODEL_CALL_FINISHED, details, **scope, now=self.clock())
        if fallback_used:
            self.store.log_event(run_id, "verifying", EventType.LLM_FALLBACK, details, **scope, now=self.clock())
        if review and (fallback_used or error):
            article_reading = {**article_reading, "review_unavailable": True}
        return proposals, article_reading

    def _review_reading_proposals(self, context: ReadingContext, proposals: Sequence[ClaimProposal], *,
                                  now: str, allow_model: bool = True, check_scoring: bool = False,
                                  rejection_recheck: bool = False) -> SemanticReview:
        rubric = self.config.rubric
        profile_directions = set()
        if context.opportunity.track is Track.ACADEMIC:
            from ..evidence.academic_originals import (
                academic_profile_has_subject, academic_snapshot_available, academic_snapshot_day,
                university_original_matches,
            )

            verified_profiles = set()
            allow_undated = self.config.thresholds.get("time_windows.allow_undated_evidence", False)
            for doc_id, doc in context.documents.items():
                original = context.texts.get(doc_id, "")
                if (doc.source_id in {"S29", "S33"} and not doc.publish_date
                        and (academic_snapshot_available(doc, context.run.cutoff_date) if allow_undated
                             else academic_snapshot_day(doc, context.run.cutoff_date) is not None)
                        and academic_profile_has_subject(doc, original, context.entity)
                        and university_original_matches(doc, original, context.entity, self.config)):
                    verified_profiles.add(doc_id)
            profile_directions = {index for index, proposal in enumerate(proposals)
                                  if proposal.judgment_key == "DIR-MENTION" and proposal.document_id in verified_profiles
                                  and proposal.support in {Support.SUPPORT, Support.BACKGROUND}}
        experiments = {}
        if allow_model:
            for index, proposal in enumerate(proposals):
                if proposal.dimension is not Dimension.DIRECTION or proposal.support is not Support.SUPPORT:
                    continue
                key = rubric.judgment_keys.get(proposal.judgment_key)
                doc = context.documents.get(proposal.document_id)
                if key is not None and doc is not None and requires_experiment_evidence(
                        doc, proposal.dimension, rubric.fact_classes[key.fact_class].level_hint, proposal.fact):
                    experiments[index] = key.description
        if not proposals or (not experiments and not check_scoring and not profile_directions
                             and not needs_semantic_review(proposals)):
            return SemanticReview(tuple(proposals), ())
        run, opportunity = context.run, context.opportunity
        scope = (run.run_id, opportunity.opportunity_id)
        chat = getattr(self.planner, "_chat_claims", None)
        budget = self.enforcer.budget(*scope)
        reserve = 0 if rejection_recheck else 2
        remaining = self.enforcer.model_calls_per_opportunity - budget.model_calls_used
        use_model = allow_model and callable(chat) and remaining > reserve
        task_id = context.observation.task_id
        attempted = False

        def model(system, payload):
            nonlocal attempted
            if rejection_recheck:
                if attempted:
                    raise ModelBudgetExceeded(1, 1)
                attempted = True
                return self._auxiliary_model_call(
                    run, opportunity, "semantic_review", chat, system, payload, now=now,
                    task_id=task_id,
                )
            key = (*scope, util.sha256_text(payload))
            if key not in self._semantic_reviews:
                result = self._auxiliary_model_call(run, opportunity, "semantic_review", chat, system,
                                                    payload, now=now, task_id=task_id)
                if not isinstance(result, Mapping) or not result.get("reviews"):
                    return result
                self._semantic_reviews[key] = result
            return self._semantic_reviews[key]

        criteria = {key: spec.description for key, spec in rubric.judgment_keys.items()} if check_scoring else {}
        if check_scoring:
            for key, spec in rubric.judgment_keys.items():
                if spec.dimension == Dimension.PAIN.value and spec.base_anchor >= 2:
                    criteria[key] = (f"{spec.description}。必须是实际实验工序的周转、重复操作或工作负荷。"
                                     "性能误差、精度、分辨率和样品性质不足以证明工序负担。")
        if context.opportunity.track is Track.ACADEMIC:
            weak_paper_criteria = {
                "AUT-MENTION": ("判断研究环节的自动化弱档。原件若同时说明实测数据如何取得，以及算法实际"
                                "怎样处理同一测量数据，已经满足此档。实际程序控制也可支持此档。"
                                "归属限于所述研究。纯仿真、仪器名称、外协地点或只设想的功能仅作背景。"),
                "PAIN-RULE-ONLY": ("引文直接披露同一实物研究的手工逐件处理、重复人工操作或工作负担。"
                                   "一档只支持该流程值得核实，不推断积压、周转或目标方亲自操作。"),
            }
            for proposal in proposals:
                if (proposal.judgment_key in weak_paper_criteria
                        and (document := context.documents.get(proposal.document_id))
                        and document.doc_type is DocType.PAPER):
                    criteria[proposal.judgment_key] = weak_paper_criteria[proposal.judgment_key]
        if profile_directions:
            criteria["DIR-MENTION"] = ("引文如实记载本人正在研究或明确列出的研究方向、研究对象或方法。"
                                      "仅有署名、职务、历史成果目录、仪器清单、荣誉、项目数量或金额，只作相应背景。")
        review = review_high_impact(proposals, context, model=model if use_model else None,
                                    scoring_criteria=criteria, experiment_criteria=experiments,
                                    reconsider_background=profile_directions)
        if review.model_status in {"unavailable", "invalid"}:
            self.store.log_event(run.run_id, "verifying", EventType.LLM_FALLBACK, {
                "kind": "semantic_review", "impact": "rules_review",
            }, opportunity_id=opportunity.opportunity_id, task_id=task_id, now=self.clock())
        if review.decisions or review.model_status != "not_requested":
            model_findings = {
                "model_status": review.model_status,
                "narrowed": sum(row["status"] == "narrowed" for row in review.decisions),
                "promoted": sum(row["status"] == "promoted" for row in review.decisions),
                "withheld": sum(row["status"] == "withheld" for row in review.decisions),
                "polarity_vetoes": sum(
                    row["verdict"] == "contradicted" for row in review.decisions
                ),
            }
            if not rejection_recheck:
                model_findings["findings"] = list(review.decisions)
            self.store.log_event(
                run.run_id, "verifying", EventType.SEMANTIC_REVIEW, model_findings,
                opportunity_id=opportunity.opportunity_id, task_id=task_id, now=now,
            )
        return review

    def _recheck_personal_directions(self, run: Run, opportunity: Opportunity, entity: Entity, *, now: str) -> int:
        """Retry a saved direction when another original now proves both appointments."""

        if opportunity.track is not Track.ACADEMIC or not self.config.policy.permitted("claim_submit"):
            return 0
        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        confirmed = {claim.document_id for claim in claims if claim.judgment_key == "DIR-IDENTITY"
                     and claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT}
        if not confirmed:
            return 0
        accepted = {(claim.document_id, claim.quote) for claim in claims if claim.judgment_key == "DIR-MENTION"
                    and claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT}
        candidates = {}
        for claim in claims:
            key = (claim.document_id, claim.quote)
            if (claim.judgment_key == "DIR-MENTION" and claim.reason_code == RC.R_UNIT_MISMATCH
                    and claim.support is Support.SUPPORT and (confirmed - {claim.document_id}) and key not in accepted):
                candidates.setdefault(key, claim)
        if not candidates:
            return 0
        documents = self._documents(run.run_id)
        texts = {}
        for doc_id, _ in candidates:
            try:
                texts[doc_id] = self.store.get_verified_document_text(doc_id)
            except StoreError:
                continue
        context = VerifyContext(run.run_id, util.parse_date(run.cutoff_date), self.config, self.store,
                                opportunity, entity, documents, texts)
        recovered = []
        for previous in candidates.values():
            if previous.document_id not in texts:
                continue
            proposal = ClaimProposal(
                judgment_key=previous.judgment_key, dimension=previous.dimension, fact=previous.fact,
                quote=previous.quote, locator=previous.locator, document_id=previous.document_id,
                source_id=previous.source_id, proposed_anchor=1, applicable_unit=previous.applicable_unit,
                claim_scope=previous.claim_scope, fact_class=previous.fact_class,
                additional_citations=previous.additional_citations)
            decision = verify_claim(proposal, context, now=now)
            if (decision.accepted and decision.claim.validated_anchor == 1
                    and any(reason.startswith(PERSONAL_DIRECTION_REASON) for reason in decision.claim.reasons)):
                updated = replace(decision.claim, claim_id=previous.claim_id, created_at=previous.created_at)
                self.store.update_claim(updated)
                recovered.append(replace(decision, claim=updated))
        self._log_verification(run, opportunity, recovered, [item.claim for item in recovered], now=now)
        return len(recovered)

    def _saved_evidence_review(self, run_id: str, opportunity_id: str) -> dict:
        rows = self.store.list_events(run_id, opportunity_id=opportunity_id,
                                      event_type=EventType.EVIDENCE_REVIEW.value)
        if not rows:
            return {}
        latest = dict(rows[-1]["payload"])
        leads = {}
        for event in reversed(rows):
            for lead in event["payload"].get("need_leads", ()):
                if isinstance(lead, Mapping) and all(
                    isinstance(lead.get(field), str) and lead[field]
                    for field in ("document_id", "value", "verify_next")
                ):
                    leads.setdefault((lead["document_id"], lead["value"]), lead)
        if leads:
            latest["need_leads"] = list(leads.values())[:2]
        return latest

    def _paper_review_passages(self, documents: Mapping[str, DocumentVersion],
                               texts: Mapping[str, str], observations: Sequence[ToolObservation],
                               claims: Sequence[Claim]) -> tuple[str, ...]:
        """Match ledger citations to previously inspected sections of the same original."""
        from .reading_passages import document_passages

        papers = {doc_id for doc_id, doc in documents.items() if doc.doc_type is DocType.PAPER
                  and doc.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}}
        limit = self._reading_budget().max_document_chars
        known: dict[str, set[str]] = {doc_id: set() for doc_id in papers}
        for observation in observations:
            refs = (observation.article_reading or {}).get("inspected_passages", ())
            for doc_id in papers.intersection(observation.document_ids):
                known[doc_id].update(ref for ref in refs
                                     if isinstance(ref, str) and ref.startswith(f"{doc_id}:"))
        preferred = []
        for doc_id in documents:
            if doc_id not in papers or not known[doc_id]:
                continue
            document, text = documents[doc_id], texts.get(doc_id, "")
            ranked = document_passages(doc_id, text, document.identifiers or {}, limit)
            relevant = [part for part in ranked if part.passage_id in known[doc_id]
                        and part.section not in ("页首", "摘要", "索引或元数据")]
            candidates = [claim for claim in claims if claim.document_id == doc_id
                          and claim.judgment_key in {"DIR-PARTIAL", "DIR-MATERIAL-TASK", "DIR-BATCH-HINT"}]
            candidates.sort(key=lambda claim: claim.status is not ClaimStatus.ACCEPTED)
            for claim in candidates:
                for citation in claim.citations:
                    part = next((part for part in relevant if util.find_quote(
                        citation.quote, text[part.start:part.end]).found), None)
                    if part is not None:
                        preferred.append(part.passage_id)
            preferred.extend(part.passage_id for part in relevant)
        return tuple(dict.fromkeys(preferred))

    def _review_saved_evidence(self, run: Run, opportunity: Opportunity, entity: Entity,
                               score: OpportunityScore | None, *, now: str) -> int:
        """Let the model reconsider missing dimensions against this opportunity's saved originals."""
        if (not callable(getattr(self.planner, "review_evidence", None)) or score is None or score.complete
                or not self.config.policy.permitted("claim_submit") or self.cancel_token.cancelled
                or self._deadline_reached(run, self.clock())):
            return 0
        run_id, oid = run.run_id, opportunity.opportunity_id
        if self.enforcer.budget(run_id, oid).model_calls_used >= self.enforcer.model_calls_per_opportunity:
            return 0
        reviews = self.store.list_events(run_id, opportunity_id=oid, event_type=EventType.EVIDENCE_REVIEW.value)
        review_limit = int(self.config.thresholds.budgets.get("saved_evidence_reviews_max", 3))
        if len(reviews) >= review_limit:
            return 0

        observations = self.store.list_observations(run_id, oid)
        available = self._documents(run_id)
        history = [row["payload"] for row in reviews]
        reviewed_ids = {doc_id for row in history if not row.get("review_card_id")
                        for doc_id in (row.get("document_ids") or ())}
        reviewed_versions = {available[doc_id].content_fingerprint or doc_id
                             for doc_id in reviewed_ids if doc_id in available}
        claims = self.store.list_claims(oid, run_id)
        anchors = {item.dimension: item.anchor for item in score.dimensions.values()}
        document_ids = tuple(dict.fromkeys(filter(None, (opportunity.origin_document_id,
            *(doc_id for observation in reversed(observations) for doc_id in observation.document_ids)))))
        abstract_cap = self.config.thresholds.get("access_levels.anchor_caps.abstract", 5)
        judgments = self.config.rubric.judgment_keys
        rejected_ids = {claim.document_id for claim in claims
                        if claim.status in {ClaimStatus.REJECTED, ClaimStatus.GAP}
                        and claim.reason_code in {RC.R_ANCHOR_UNSUPPORTED, RC.R_ACCESS_LEVEL_INSUFFICIENT}
                        and (judgment := judgments.get(claim.judgment_key)) is not None
                        and min(abstract_cap, judgment.base_anchor) > (anchors.get(claim.dimension) or 0)}
        fresh_ids = {doc_id for doc_id in document_ids if doc_id in available
                     and (available[doc_id].content_fingerprint or doc_id) not in reviewed_versions}
        recheck_abstracts = [doc_id for doc_id in document_ids if doc_id in rejected_ids and doc_id in fresh_ids
                             and available[doc_id].access_level is AccessLevel.ABSTRACT]
        documents, texts, fingerprints = {}, {}, set()
        limit = min(4, getattr(getattr(self.planner, "context_budget", None), "max_documents", 4))
        if limit < 1:
            return 0
        passage_limit = self._reading_budget().max_document_chars
        focus_review = None
        if (self.config.thresholds.budgets.get("focus_saved_q_reviews", False)
                and (review_limit <= 2 or len(reviews) < review_limit - 1)):
            focus_review = plan_q_review(
                self.config, opportunity, entity, score, observations, available, claims, history,
                self.store.get_verified_document_text, cutoff=run.cutoff_date, document_limit=limit,
                passage_limit=passage_limit,
            )
        abstract_included = False
        # Keep focused originals available for other questions, but give unseen
        # versions the first slots in the bounded general review.
        focused_versions = {
            available[doc_id].content_fingerprint or doc_id
            for row in history if row.get("review_card_id")
            for doc_id in (row.get("document_ids") or ()) if doc_id in available
        }
        fresh_order = sorted(
            (doc_id for doc_id in document_ids if doc_id in fresh_ids),
            key=lambda doc_id: (
                available[doc_id].content_fingerprint or doc_id
            ) in focused_versions,
        )
        ordered_ids = (focus_review.document_ids if focus_review else dict.fromkeys((
            *recheck_abstracts, *fresh_order,
            *(doc_id for doc_id in document_ids if doc_id in reviewed_ids),
        )))
        for doc_id in ordered_ids:
            document = available.get(doc_id)
            if (document is None or topic_only_abstract(document)
                    or (document.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"):
                continue
            fingerprint = document.content_fingerprint or doc_id
            if fingerprint in fingerprints:
                continue
            is_abstract = document.access_level is AccessLevel.ABSTRACT
            if is_abstract:
                if not focus_review and (abstract_included or doc_id not in recheck_abstracts):
                    continue
            elif document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}:
                continue
            try:
                text = self.store.get_verified_document_text(doc_id)
            except StoreError:
                continue
            if not text.strip():
                continue
            documents[doc_id], texts[doc_id] = document, text
            fingerprints.add(fingerprint)
            abstract_included = abstract_included or is_abstract
            if len(documents) >= limit:
                break
        if focus_review:
            preferred = q_review_passages(
                focus_review, self.config, documents, texts, claims,
                limit=passage_limit, prior_reviews=history,
            )
        else:
            preferred = self._paper_review_passages(documents, texts, observations, claims)
        if not documents or (not focus_review and (not fresh_ids.intersection(documents)
                or (len(documents) < 2 and not (abstract_included or preferred)))):
            return 0
        lead = focus_review.lead if focus_review else None
        if lead and not preferred:
            return 0

        from ..evidence.gap import BUSINESS_GAP_CODES, G_MISSING_DIMENSION, build_gaps

        gaps = build_gaps(opportunity, score, claims, self.config, run_id=run_id)
        focus = sorted((gap for gap in gaps if gap.reason_code in BUSINESS_GAP_CODES
                        or gap.reason_code in {G_WINDOW_UNKNOWN, G_MISSING_DIMENSION}),
                       key=lambda gap: -gap.priority)[:3]
        if focus_review:
            focus = [gap for gap in gaps if focus_review.card.card_id in gap.suggested_cards]
        if lead:
            focus = [gap for gap in focus if gap.dimension is lead.dimension]
        missing_labels = [dimension.value_cn for dimension, anchor in anchors.items() if anchor is None]
        questions = "；".join(util.public_event_text(gap.description, 95) for gap in focus)
        if preferred and (anchors.get(Dimension.DIRECTION) or 0) < 3:
            questions = ("核对 Q02、Q03 中同一材料的制样、表征和署名归属，确认分工或列为待核。" + questions)
        observation = ToolObservation(util.make_id("OBS", run_id, oid, "evidence_review", *documents),
                                      run_id, oid, "", "read_document", document_ids=tuple(documents), request_count=0)
        reading = build_reading_context(run=run, opportunity=opportunity, entity=entity, observation=observation,
            documents=documents, texts=texts, claims=claims,
            question=f"尚缺证据的维度有{'、'.join(missing_labels)}。本轮待核问题包括：{questions}",
            preferred_passages=preferred)
        if focus_review:
            from ..academic_papers import paper_study_attributed

            card = focus_review.card
            question = " ".join((card.task, *card.expected_facts[:5], card.query_templates.get("en", "")))
            repairs = recovery_plan(self.config, opportunity, score, claims)
            allowed = focus_review.judgment_keys
            for dim, repair in repairs.items():
                if repair.document_id not in documents or not any(
                    self.config.rubric.judgment_keys[k].dimension == dim.value for k in allowed
                ):
                    continue
                if repair.keys and not set(repair.keys).intersection(allowed):
                    continue
                question = f"{dim.value_cn}。{repair.instruction} {question}"
            study_docs = tuple(doc_id for doc_id, document in documents.items()
                               if document.doc_type is DocType.PAPER
                               and paper_study_attributed(document, (), entity, opportunity,
                                                          observations, self.config))
            applicable_cards = coverage_cards(self.config, opportunity.track)
            direction = score.dimensions.get("direction")
            direction_card = next(
                (candidate.card_id for candidate in applicable_cards
                 if "DIR-PARTIAL" in candidate.judgment_keys),
                "",
            ) if study_docs and opportunity.track is Track.ACADEMIC and (
                direction is None or direction.anchor in {None, 1}) else ""
            followup_cards = tuple(
                (candidate.card_id, candidate.task) for candidate in applicable_cards
                if (candidate.card_id in {card.card_id, direction_card}
                    or opportunity.track is Track.ACADEMIC
                    and "PUR-PROJECT-FUND" in candidate.judgment_keys)
            )
            reading = replace(reading, question=f"{card.card_id} {question}",
                              paper_questions=followup_cards,
                              review_card=card, review_judgment_keys=focus_review.judgment_keys,
                              review_attributed_papers=study_docs, review_direction_card_id=direction_card)
            if focus_review.role:
                role = focus_review.role
                reading = replace(reading, review_role={"unit": role.unit, "action_document": role.action_id,
                                                       "team_document": role.team_id})
        proposals, review = self._read_original(reading, allow_additional=False, now=now, review=True)
        self.cancel_token.check()
        issuer_proposals: list[ClaimProposal] = []
        if focus_review:
            proposals = [proposal for proposal in proposals
                         if (proposal.judgment_key in focus_review.judgment_keys
                             or (reading.review_direction_card_id and proposal.judgment_key == "DIR-PARTIAL"
                                 and proposal.document_id in reading.review_attributed_papers))]
            if lead:
                proposals = [
                    proposal for proposal in proposals
                    if proposal.document_id in texts
                    and lead.contains_citations(proposal, texts[proposal.document_id])
                ]
            elif "AUT-MENTION" in focus_review.judgment_keys:
                from ..evidence.issuer_facts import (
                    issuer_automation_mention_proposal, overlaps_issuer_automation_mention,
                )

                issuer_proposals = [
                    proposal for doc_id, document in documents.items()
                    if (proposal := issuer_automation_mention_proposal(
                        document, texts[doc_id], entity, opportunity
                    )) is not None
                ]
                proposals = [*issuer_proposals, *(proposal for proposal in proposals
                             if not any(overlaps_issuer_automation_mention(proposal, original)
                                        for original in issuer_proposals))]
        prior = {(claim.document_id, claim.judgment_key, claim.support,
                  tuple(util.norm_for_match(citation.quote) for citation in claim.citations))
                 for claim in claims if claim.status is ClaimStatus.ACCEPTED}
        attempted = {
            event["payload"].get("prior_claim_id")
            for event in self.store.list_events(
                run_id, opportunity_id=oid, event_type=EventType.SEMANTIC_REVIEW.value,
            )
            if event["payload"].get("kind") == RECHECK_KIND
            and event["payload"].get("outcome") == "started"
        }
        attempted_claims = tuple(claim for claim in claims if claim.claim_id in attempted)
        proposals = [
            proposal for proposal in proposals
            if (proposal.document_id, proposal.judgment_key, proposal.support,
                tuple(util.norm_for_match(citation.quote) for citation in proposal.citations))
            not in prior
            and not any(
                proposal.document_id == claim.document_id
                and proposal.judgment_key == claim.judgment_key
                and proposal.support is claim.support
                and util.norm_for_match(claim.quote) in util.norm_for_match(proposal.quote)
                for claim in attempted_claims
            )]
        semantic = self._review_reading_proposals(reading, proposals, now=now, check_scoring=True)
        verification = VerifyContext(run_id=run_id, cutoff=util.parse_date(run.cutoff_date), config=self.config,
            store=self.store, opportunity=opportunity, entity=entity, documents=documents, texts=texts,
            experiment_reviews=semantic.experiment_reviews, scoring_reviews=semantic.scoring_reviews)
        decisions = verify_batch(semantic.proposals, verification, now=now)
        reviewed = review.get("reviewed_document_ids")
        if reviewed is None:
            reviewed = tuple(documents) if review else ()
        recovered: dict[str, str] = {}
        if focus_review and not lead:
            previous = [
                claim for claim in reversed(claims)
                if claim.document_id in reviewed and claim.judgment_key in focus_review.judgment_keys
                and claim.status in {ClaimStatus.GAP, ClaimStatus.REJECTED} and claim.support is Support.SUPPORT
                and claim.reason_code in {RC.R_REVIEW_REQUIRED, RC.R_ANCHOR_UNSUPPORTED}
                and claim.claim_id not in attempted
                and not hard_rejection(ClaimDecision(
                    claim.status, claim.reason_code, claim.reasons, claim,
                ))
            ]
            for saved in previous[:3]:
                matching_index = next((
                    index for index, decision in enumerate(decisions)
                    if decision.accepted and (claim := decision.claim) is not None
                    and claim.support is Support.SUPPORT and (claim.validated_anchor or 0) > 0
                    and claim.document_id == saved.document_id and claim.judgment_key == saved.judgment_key
                    and claim.quote == saved.quote and claim.additional_citations == saved.additional_citations
                ), None)
                if matching_index is None:
                    # Do not replay an older candidate over a fresh semantic veto.
                    if review.get("review_unavailable") or any(
                        p.document_id == saved.document_id and p.judgment_key == saved.judgment_key
                        for p in proposals
                    ) or any(
                        reason.startswith("semantic_")
                        for reason in review.get("claim_rejections", {})
                    ):
                        continue
                    fields = saved.to_dict()
                    candidate = ClaimProposal.from_dict({
                        key: fields[key] for key in ClaimProposal.__dataclass_fields__ if key in fields
                    })
                    checked = verify_claim(candidate, verification, now=now)
                else:
                    checked = decisions[matching_index]
                if not checked.accepted or checked.claim is None or (checked.claim.validated_anchor or 0) <= 0:
                    continue
                restored = replace(checked.claim, claim_id=saved.claim_id, created_at=saved.created_at,
                                   supersedes=saved.supersedes)
                checked = replace(checked, claim=restored)
                recovered[saved.claim_id] = saved.reason_code
                if matching_index is None:
                    decisions.append(checked)
                else:
                    decisions[matching_index] = checked
        if focus_review:
            for decision in decisions:
                if (decision.accepted and decision.claim is not None
                        and decision.claim.support is Support.SUPPORT
                        and (decision.claim.validated_anchor or 0) > 0):
                    decision.claim.review_card_id = (
                        focus_review.card.card_id if decision.claim.judgment_key in focus_review.judgment_keys
                        else reading.review_direction_card_id
                    )
        checked_claims = [item.claim for item in decisions if item.claim is not None]
        persisted = [claim for claim in checked_claims if claim.claim_id in recovered]
        for claim in persisted:
            self.store.update_claim(claim)
        self.store.add_claims([claim for claim in checked_claims if claim.claim_id not in recovered],
                              inserted_claims=persisted)
        accepted = [claim for claim in persisted if claim.status is ClaimStatus.ACCEPTED]
        self._log_verification(run, opportunity, decisions, persisted, now=now)
        leads = list(review.get("leads", ()))
        if focus_review and focus_review.role:
            role = focus_review.role
            question = review.get("role_check")
            leads.insert(0, {"kind": "review_role", "document_id": role.action_id, "quote": role.action_quote,
                             "value": role.unit, "q_card": focus_review.card.card_id,
                             "related_document_id": role.team_id, "related_quote": role.team_quote,
                             "verify_next": question or "核对正式任命、项目分工或职责记录中的执行方。",
                             "decision_source": "model" if question else "originals"})
        recovery_action = ""
        review_dims = {
            judgments[key].dimension for key in focus_review.judgment_keys
        } if focus_review else set()
        if focus_review and not any(c.review_card_id for c in accepted):
            if not reviewed or review.get("review_unavailable") or semantic.model_status not in {
                "used", "not_requested"
            }:
                recovery_action = "unavailable"
            elif proposals and not semantic.scoring_reviews:
                recovery_action = "semantic"
            elif review.get("claim_rejections"):
                recovery_action = "manual"
            else:
                recovery_action = "other_source"
        self.store.log_event(run_id, "gap_check", EventType.EVIDENCE_REVIEW, {
            **({"recovery_action": recovery_action} if recovery_action else {}),
            **({"recovery_dimension": next(iter(review_dims))}
               if recovery_action and len(review_dims) == 1 else {}),
            "document_ids": list(reviewed), "new_document_ids": [doc_id for doc_id in reviewed if doc_id in fresh_ids],
            "focus_gap_ids": [gap.gap_id for gap in focus], "summary": review.get("decision_summary", ""),
            "reused_passages": [ref for ref in review.get("inspected_passages", ()) if ref in preferred],
            "proposed": len(decisions), "accepted": len(accepted),
            "claim_ids": [claim.claim_id for claim in accepted],
            "reason_counts": dict(Counter(item.reason_code for item in decisions)),
            "claim_rejections": review.get("claim_rejections", {}),
            "workflow_groups": review.get("workflow_groups", 0),
            **({"saved_lead": {
                "document_id": focus_review.document_ids[0], "dimension": lead.dimension.value,
                "start": lead.start + 1, "end": lead.end,
            }} if lead and focus_review else {}),
            **({"issuer_automation_documents": [proposal.document_id for proposal in issuer_proposals]}
               if issuer_proposals else {}),
            **({"review_card_id": focus_review.card.card_id, "review_keys": list(focus_review.judgment_keys),
                "attributed_paper_ids": list(reading.review_attributed_papers),
                "need_leads": leads, "role_review": bool(focus_review.role),
                "inspected_passages": review.get("inspected_passages", ()),
                "scoring_claim_ids": [claim.claim_id for claim in accepted if claim.review_card_id],
                "recovered_claim_ids": list(recovered), "recovered_claim_prior_reasons": recovered}
               if focus_review else {}),
        }, opportunity_id=oid, now=now)
        return len(accepted)

    def _recheck_rejection(
        self, reading: ReadingContext, proposals: Sequence[ClaimProposal],
        decisions: list[ClaimDecision], *, now: str,
    ) -> None:
        """Reread one bound original and independently verify one candidate."""
        from .candidate_review import KIND as CANDIDATE_REVIEW
        from .candidate_review import POOL

        run, opportunity, observation = reading.run, reading.opportunity, reading.observation
        run_id, oid = run.run_id, opportunity.opportunity_id
        if ((observation.run_id, observation.opportunity_id) != (run_id, oid)
                or not self.config.policy.permitted("claim_submit")
                or self._deadline_reached(run, self.clock())):
            return
        hook = getattr(self.planner, "_model_call_hook", None)
        set_hook = getattr(self.planner, "set_model_call_hook", None)
        set_scope = getattr(self.planner, "set_request_scope", None)
        if not (callable(hook) and callable(set_hook)
                and callable(set_scope)
                and callable(getattr(self.planner, "review_evidence", None))
                and callable(getattr(self.planner, "_chat_claims", None))):
            return
        verification = VerifyContext(
            run_id=run_id, cutoff=util.parse_date(run.cutoff_date), config=self.config,
            store=self.store, opportunity=opportunity, entity=reading.entity,
            documents=reading.documents, texts=reading.texts, current_observations=(observation,),
        )
        admitted = (
            *reading.claims, *(row.claim for row in decisions if row.accepted and row.claim),
        )
        seen_citations = set()
        for position, decision in enumerate(decisions):
            prior = decision.claim
            if prior is None:
                continue
            identity = (prior.document_id, prior.judgment_key, prior.citations)
            if identity in seen_citations:
                continue
            seen_citations.add(identity)
            repair = rejection_recovery(decision, opportunity, self.config)
            if repair is None:
                continue
            doc = reading.documents.get(prior.document_id)
            text = reading.texts.get(prior.document_id, "")
            if (doc is None or prior.document_id not in observation.document_ids
                    or any(claim.document_id == prior.document_id
                           and claim.judgment_key == prior.judgment_key
                           and claim.quote == prior.quote
                           and claim.additional_citations == prior.additional_citations
                           for claim in reading.claims)
                    or any(claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT
                           and claim.document_id == prior.document_id
                           and claim.judgment_key == prior.judgment_key
                           and prior.quote in claim.quote for claim in admitted)):
                continue
            excerpts = rejection_passages(
                doc, text, prior, limit=self.planner.context_budget.max_document_chars,
            )
            if not excerpts:
                continue
            if repair.action == CONTEXT:
                if (opportunity.project_ref and not util.citations_match_project_ref(
                        (prior.quote,), opportunity.project_ref)):
                    continue
                if (opportunity.lot_ref and util.norm_for_match(opportunity.lot_ref)
                        not in util.norm_for_match(prior.quote)):
                    continue
                original = next((candidate for candidate in proposals
                                 if candidate.document_id == prior.document_id
                                 and candidate.judgment_key == prior.judgment_key
                                 and candidate.claim_scope == "unknown"
                                 and candidate.quote == prior.quote), None)
                if original is None or original.candidate_opportunity_id not in (None, "", oid):
                    continue
                scope = self.config.rubric.judgment_keys[prior.judgment_key].scope
                probe = verify_claim(replace(original, claim_scope=scope), verification, now=now)
                if not (probe.accepted or rejection_kind(probe) == WORDING
                        or "AXIS_SEMANTIC_PENDING" in probe.reasons):
                    continue

            break
        else:
            return

        task = None
        if observation.task_id:
            try:
                task = self.store.get_task(observation.task_id, run_id)
            except StoreError:
                pass
        origin = task.params.get(CANDIDATE_REVIEW) if task else None
        audit = {
            "kind": RECHECK_KIND, "category": repair.action, "prior_reason": decision.reason_code,
            "document_id": prior.document_id, "judgment_key": prior.judgment_key,
            "observation_id": observation.observation_id, "prior_claim_id": prior.claim_id,
            "passage_id": excerpts[0], "candidate_review_origin": isinstance(origin, Mapping),
            "reader_requests": 0, "semantic_requests": 0,
        }
        if isinstance(origin, Mapping):
            for search in self.store.list_observations(run_id, oid):
                if search.observation_id != origin.get("observation_id"):
                    continue
                audit["admission_observation_id"] = search.observation_id
                for row in search.actual_params.get(POOL) or ():
                    if (isinstance(row, Mapping) and row.get("id") == origin.get("candidate_id")
                            and row.get("review_basis") in {
                        "technical_terms", "technical_paraphrase", "topic_unconfirmed",
                    }):
                        audit["admission_basis"] = row["review_basis"]
                        break
                break

        def log(outcome: str) -> None:
            self.store.log_event(
                run_id, "verifying", EventType.SEMANTIC_REVIEW, {**audit, "outcome": outcome},
                opportunity_id=oid, task_id=observation.task_id or None, now=now, publish=False,
            )

        used = self.enforcer.budget(run_id, oid).model_calls_used
        attempt_key = util.make_id("RECHECK", oid)
        if used + 2 > self.enforcer.model_calls_per_opportunity:
            skip_key = util.make_id("RECHECK-SKIP", oid, observation.observation_id)
            if self.store.claim_idempotency(run_id, skip_key, RECHECK_KIND, now=now):
                log("budget_exhausted")
            return
        if not self.store.claim_idempotency(run_id, attempt_key, RECHECK_KIND, now=now):
            return
        log("started")
        outcome = "unavailable"
        phase = "reader_requests"

        def reserve() -> None:
            if audit[phase]:
                raise ModelBudgetExceeded(1, 1)
            hook()
            audit[phase] += 1

        limited = replace(
            reading, documents={doc.document_id: doc}, texts={doc.document_id: text},
            items=(), claims=(prior,), question=repair.instruction, rule_verified_facts=(),
            preferred_passages=excerpts, requested_passages=excerpts, already_seen=frozenset(),
            review_card=None, review_judgment_keys=repair.keys,
        )
        request_scope = getattr(self.planner, "_request_scope", None)
        set_hook(reserve)
        set_scope(RequestScope(
            self.store, run_id, oid, observation.task_id or None, self.scheduling or Scheduling(),
            self.cancel_token, self._time_remaining,
        ))
        try:
            reread, details = self._read_original(
                limited, allow_additional=False, now=now, review=True, rejection_recheck=True,
            )
            if audit[phase] != 1 or details.get("review_unavailable"):
                return
            candidate = next((proposal for proposal in reread
                              if matches_recheck(
                                  proposal, prior, action=repair.action,
                                  opportunity=opportunity, entity=reading.entity,
                              )), None)
            if candidate is None:
                outcome = "no_bound_candidate"
                return
            if candidate.quote != prior.quote and any(
                claim is not None and claim.document_id == candidate.document_id
                and claim.judgment_key == candidate.judgment_key
                and claim.citations == candidate.citations
                for claim in (*reading.claims, *(row.claim for row in decisions))
            ):
                outcome = "duplicate_candidate"
                return
            phase = "semantic_requests"
            independent = self._review_reading_proposals(
                limited, [candidate], now=now, check_scoring=True, rejection_recheck=True,
            )
            if (audit[phase] != 1 or independent.model_status != "used"
                    or candidate not in independent.proposals
                    or candidate not in independent.scoring_reviews):
                outcome = "independent_review_unconfirmed"
                return
            checked = verify_claim(candidate, replace(
                verification, documents=limited.documents, texts=limited.texts,
                experiment_reviews=independent.experiment_reviews,
                scoring_reviews=independent.scoring_reviews,
            ), now=now)
            audit["final_reason"] = checked.reason_code
            if (checked.accepted and checked.claim is not None
                    and checked.claim.support is Support.SUPPORT
                    and (repair.action != WORDING
                         or WORKFLOW_EQUIVALENCE_SUPPORTED in checked.reasons)
                    and (checked.claim.validated_anchor or 0) > 0):
                if checked.claim.quote == prior.quote:
                    # The ledger has one row per document, judgment and exact citation.
                    checked.claim.claim_id = prior.claim_id
                    checked.claim.created_at = prior.created_at
                    decisions[position] = checked
                else:
                    checked.claim.supersedes = prior.claim_id
                    decisions.append(checked)
                audit["recovered_claim_id"] = checked.claim.claim_id
                outcome = "verified"
            else:
                outcome = "still_pending"
        except RunCancelled:
            outcome = "cancelled"
            raise
        finally:
            set_hook(hook)
            set_scope(request_scope)
            log(outcome)

    def _claims_for_executions(self, run: Run, opportunity: Opportunity, entity: Entity,
                               executions: Sequence[Any], *, now: str) -> list[list[ClaimDecision]]:
        """Read originals concurrently, then verify evidence in input order."""
        if not executions:
            return []
        results: list[list[ClaimDecision]] = [[] for _ in executions]
        targets = []
        for position, execution in enumerate(executions):
            if (self.config.policy.permitted("claim_submit") and execution.documents
                    and (all(doc.source_id in {"S41", "S42"} for doc in execution.documents)
                         or (opportunity.opportunity_type == "procurement_lot"
                             and not any((doc.identifiers or {}).get("procurement_attachment")
                                         for doc in execution.documents)))):
                results[position] = self._claims_for_execution(run, opportunity, entity, execution,
                                                               now=now, proposals=())
                continue
            context = self._reading_context_for_execution(run, opportunity, entity,
                                                          execution, now=now)
            if context is not None:
                targets.append((position, execution, context))
        if not targets:
            return results
        planner_name = str(getattr(self.planner, "name", "") or "")
        uses_model = planner_name not in ("", "heuristic")

        reread_task = ""
        if uses_model:
            used = self.enforcer.budget(run.run_id, opportunity.opportunity_id).model_calls_used
            if used + len(targets) + 2 <= self.enforcer.model_calls_per_opportunity:
                eligible = [context for _, _, context in targets
                            if self._can_inspect_article(context) or self._can_inspect_document(context)]
                if eligible:
                    selected = max(eligible, key=lambda context: (
                        context.question.startswith(PAPER_EXECUTION_FOCUS),
                        self._can_inspect_article(context) and any(
                            doc.access_level in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
                            for doc in context.documents.values()),
                    ))
                    reread_task = selected.observation.task_id

        def read(context: ReadingContext):
            return self._read_original(context, allow_additional=context.observation.task_id == reread_task,
                                       now=self.clock())

        if uses_model:
            prepare = getattr(self.planner, "prepare_async", None)
            if callable(prepare):
                prepare()
            try:
                workers = max(1, min(4, int(os.environ.get(
                    "MCA_LLM_READING_CONCURRENCY", "2") or 2)))
            except ValueError:
                workers = 2
            with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
                readings = list(pool.map(read, (context for _, _, context in targets)))
        else:
            readings = [read(context) for _, _, context in targets]

        current_observations = tuple(execution.observation for execution in executions
                                     if execution.observation.tool == "search_papers")
        for (position, execution, context), (proposals, article_reading) in zip(targets, readings):
            if article_reading:
                execution.observation.article_reading = article_reading
            review = self._review_reading_proposals(context, proposals, now=now)
            results[position] = self._claims_for_execution(
                run, opportunity, entity, execution, now=now, proposals=review.proposals,
                experiment_reviews=review.experiment_reviews, scoring_reviews=review.scoring_reviews,
                current_observations=current_observations)
            self._recheck_rejection(context, review.proposals, results[position], now=now)
        return results

    def _claims_for_execution(self, run: Run, opportunity: Opportunity, entity: Entity,
                              result: Any, *, now: str,
                               proposals: Sequence[Any],
                              experiment_reviews: tuple[ExperimentReview, ...] = (),
                              scoring_reviews: tuple[ClaimProposal, ...] = (),
                              current_observations: tuple[ToolObservation, ...] = (),
                               submission_trace: list[tuple[str, Any]] | None = None) -> list[ClaimDecision]:
        from ..evidence.project_trace import (annual_project_capital_facts, annual_project_progress_facts,
                                              project_trace_facts)
        from ..evidence.academic_originals import (university_original_facts, university_research_funding_fact,
                                                   university_sample_method_fact)
        from ..evidence.issuer_facts import site_automation_trial_fact
        from ..evidence.issuer_facts import issuer_report_proposals, overlaps_issuer_automation_mention

        observation = result.observation
        result_documents = {d.document_id: d for d in result.documents}
        result_texts = dict(result.texts or {})
        catalog_facts = []
        issuer_mentions = []
        bounded_evidence = self.config.thresholds.get("qualification.bounded_weak_evidence", False)
        partial_evidence = self.config.thresholds.get("qualification.bounded_partial_evidence", False)
        paper_observations = None
        for document_id, document in result_documents.items():
            text = result_texts.get(document_id, "")
            for fact in issuer_report_proposals(document, text, entity, opportunity, self.config):
                (issuer_mentions if fact.judgment_key == "AUT-MENTION" else catalog_facts).append(fact)
            catalog_facts.extend(public_grant_facts(document, entity, text))
            if award := verified_grant_award_fact(document, text, entity, opportunity):
                catalog_facts.append(award)
            if opportunity.track == Track.ACADEMIC and document.doc_type == DocType.PAPER:
                digital_workflow = self.config.thresholds.get("qualification.bounded_joint_paper_digital_workflow", False)
                if paper_observations is None and (digital_workflow or document.identifiers.get("methods_available")):
                    paper_observations = self.store.list_observations(run.run_id, opportunity.opportunity_id)
                if document.identifiers.get("methods_available"):
                    method = indexed_paper_method_fact(document, text, entity, paper_observations)
                    if method is not None:
                        catalog_facts.append(method)
                if digital_workflow:
                    catalog_facts.extend(joint_paper_evidence(
                        document, text, entity, opportunity, self.config, observations=paper_observations))
            catalog_facts.extend(shared_inventory_facts(document, text, entity))
            catalog_facts.extend(procurement_attachment_facts(document, text, opportunity))
            catalog_facts.extend(project_trace_facts(document, text, opportunity))
            catalog_facts.extend(university_original_facts(document, text, entity, opportunity))
            if bounded_evidence:
                research_funding = university_research_funding_fact(document, text, entity, opportunity, self.config)
                if research_funding is not None:
                    catalog_facts.append(research_funding)
                catalog_facts.extend(annual_project_progress_facts(document, text, opportunity,
                                                                  issuer=entity.canonical_name))
            if partial_evidence:
                sample_method = university_sample_method_fact(document, text, entity, opportunity, self.config)
                if sample_method is not None:
                    catalog_facts.append(sample_method)
                trial = site_automation_trial_fact(document, text, entity, opportunity, self.config)
                if trial is not None:
                    catalog_facts.append(trial)
                catalog_facts.extend(annual_project_capital_facts(document, text, opportunity,
                                                                 issuer=entity.canonical_name))
            if opportunity.opportunity_type == "procurement_lot":
                event = official_lot_event(document, text, entity, opportunity, cutoff=run.cutoff_date,
                                           include_scope=workflow_enabled(self.config, opportunity.track))
                if event:
                    anchor, proposal = event
                    norm = lambda value: util.norm_for_match(str(value or "")).casefold()
                    if (norm(anchor.buyer), norm(anchor.project_ref)) == (norm(opportunity.buyer), norm(opportunity.project_ref)):
                        catalog_facts.append(proposal)
        # These rule readers preserve attributable rows and historical amounts as background.
        claimed_rows = {(fact.document_id, fact.judgment_key, util.norm_for_match(fact.quote))
                        for fact in catalog_facts}
        catalog_facts.extend(issuer_mentions)
        proposals = [*catalog_facts, *(proposal for proposal in proposals if (
            proposal.document_id, proposal.judgment_key, util.norm_for_match(proposal.quote)) not in claimed_rows
            and not any(overlaps_issuer_automation_mention(proposal, original)
                        for original in issuer_mentions)
            and (result_documents.get(proposal.document_id) is None
                 or result_documents[proposal.document_id].source_id not in {"S41", "S42"}))]
        if submission_trace is not None:
            submission_trace.extend(("catalog" if index < len(catalog_facts) else "reader", proposal)
                                    for index, proposal in enumerate(proposals))
        if not proposals:
            return []
        all_documents = {**self._documents(run.run_id), **result_documents}
        all_texts = {**self.store.list_document_texts(run.run_id), **result_texts}
        context = VerifyContext(
            run_id=run.run_id, cutoff=util.parse_date(run.cutoff_date), config=self.config,
            store=self.store, opportunity=opportunity, entity=entity,
            documents=all_documents, texts=all_texts, experiment_reviews=experiment_reviews,
            scoring_reviews=scoring_reviews, current_observations=current_observations)
        return verify_batch(proposals, context, now=now)

    def _log_verification(self, run: Run, opportunity: Opportunity, decisions: Sequence[ClaimDecision],
                          inserted: Sequence[Claim], *, now: str,
                          observation: ToolObservation | None = None) -> None:
        reader_counts: Counter[str] = Counter()
        reader_rejections = (
            (observation.article_reading or {}).get("claim_rejections") if observation else None
        )
        if isinstance(reader_rejections, Mapping):
            for reason, count in reader_rejections.items():
                if type(count) is int and count > 0:
                    reader_counts[reader_rejection_kind(reason)] += count
        if not decisions and not reader_counts:
            return
        from ..evidence.academic_originals import PROFILE_SNAPSHOT

        counts = Counter(d.reason_code for d in decisions)
        self.store.log_event(run.run_id, "verifying", EventType.CLAIMS_VERIFIED, {
            "proposed": len(decisions), "accepted": sum(d.accepted for d in decisions),
            "claim_ids": [d.claim.claim_id for d in decisions if d.claim],
            "accepted_claims": [{"claim_id": claim.claim_id, "document_id": claim.document_id}
                                for claim in inserted if claim.status is ClaimStatus.ACCEPTED],
            "profile_findings": [util.public_event_text(claim.fact, 210) for claim in inserted
                                 if claim.status is ClaimStatus.ACCEPTED and PROFILE_SNAPSHOT in claim.reasons][:10],
            "reason_codes": sorted(counts), "reason_counts": dict(counts),
            "rejection_counts": dict(Counter(
                rejection_kind(decision) for decision in decisions if not decision.accepted
            )),
            "reader_rejection_counts": dict(reader_counts),
            **({"observation_id": observation.observation_id} if observation else {}),
        }, opportunity_id=opportunity.opportunity_id,
            task_id=observation.task_id if observation else None, now=now)

    def _verify_retained_lot_dossier(self, run: Run, opportunity: Opportunity, entity: Entity, *, now: str) -> None:
        if not self.config.policy.permitted("claim_submit"):
            return
        from ..evidence.lot_dossier import lot_dossier_facts

        claims = self.store.list_claims(opportunity.opportunity_id, run.run_id)
        eligible = {cl.document_id for cl in claims if cl.status is ClaimStatus.ACCEPTED}
        for opp_id in filter(None, (opportunity.opportunity_id, opportunity.parent_opportunity_id)):
            for observation in self.store.list_observations(run.run_id, opp_id):
                if observation.tool == "read_document":
                    eligible.update(observation.document_ids)
        documents = {doc_id: doc for doc_id in sorted(eligible)
                     if (doc := self.store.find_document(doc_id)) is not None}
        texts = {doc_id: self.store.get_document_text(doc_id) or "" for doc_id in documents}
        prior = {(cl.document_id, cl.judgment_key, util.norm_for_match(cl.quote)) for cl in claims}
        proposals = [fact for doc_id, doc in documents.items()
                     for fact in lot_dossier_facts(doc, texts[doc_id], opportunity, self.config,
                                                  documents=documents.values(), text_for=texts.get)
                     if (fact.document_id, fact.judgment_key, util.norm_for_match(fact.quote)) not in prior]
        if not proposals:
            return
        context = VerifyContext(run_id=run.run_id, cutoff=util.parse_date(run.cutoff_date), config=self.config,
                                store=self.store, opportunity=opportunity, entity=entity,
                                documents=documents, texts=texts)
        decisions = verify_batch(proposals, context, now=now)
        inserted: list[Claim] = []
        self.store.add_claims([d.claim for d in decisions if d.claim is not None], inserted_claims=inserted)
        self._log_verification(run, opportunity, decisions, inserted, now=now)

    def _settle_executions(
        self, run: Run, opportunity: Opportunity, entity: Entity,
        executions: Sequence[ExecutionResult], round_index: int, *, now: str,
        primary_collection: bool = False,
    ) -> list[list[Claim]] | None:
        """Settle returned results, deferring unfinished verification on cancellation."""
        accepted: list[list[Claim]] = []
        try:
            self.cancel_token.check()
            decisions = self._claims_for_executions(run, opportunity, entity, executions, now=now)
            for execution, batch in zip(executions, decisions):
                self.cancel_token.check()
                accepted.append(self._persist_execution(
                    execution, batch, run, opportunity, round_index, now=now,
                    primary_collection=primary_collection,
                ))
        except RunCancelled as exc:
            self.cancel_token.cancel(exc.reason)
            for execution in executions[len(accepted):]:
                self._persist_execution(
                    execution, (), run, opportunity, round_index, now=now,
                    primary_collection=primary_collection, defer_verification=True,
                )
            return None
        return accepted

    def _persist_execution(
        self, result: Any, decisions: Sequence[ClaimDecision], run: Run,
        opportunity: Opportunity, round_index: int, *, now: str, primary_collection: bool = False,
        defer_verification: bool = False,
    ) -> list[Claim]:
        observation = result.observation
        state: dict[str, Any] = {"round_index": round_index, "task_id": observation.task_id}
        if (primary_collection and self.academic_engine == "langgraph"
                and opportunity.track is Track.ACADEMIC):
            state["round_execution"] = {
                "observation_id": observation.observation_id,
                "document_ids": [document.document_id for document in result.documents],
            }
        checkpoint = Checkpoint(
            checkpoint_id=util.make_id("CP", run.run_id, opportunity.opportunity_id,
                                       round_index, observation.task_id),
            run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
            stage="executing", state=state,
            created_at=now)
        observation.read_at = now
        if defer_verification and observation.document_ids:
            observation.read_at = None
            observation.actual_params["verification_deferred"] = True
        inserted_claims: list[Claim] = []
        is_retained_read = bool(observation.actual_params.get("retained_passages"))
        task = self.store.get_task(observation.task_id, run.run_id)
        task.status = (TaskStatus.BLOCKED if observation.status is ObsStatus.BLOCKED
                       else TaskStatus.DONE)
        task.attempts = int(task.attempts or 0) + 1
        task.updated_at = now
        task.stop_reason = observation.stop_reason
        route_rows = []
        retrieval_tools = {"search_records", "search_papers", "read_document"}
        if self.low_yield_routing and task.tool in retrieval_tools:
            sent = self._route_sent_counts(task) if observation.request_count else Counter()
            route_rows = route_outcomes(
                task, observation, sent, result.documents, (), opportunity,
                self.store.get_entity(opportunity.entity_id, run.run_id),
                    self.config, run.cutoff_date,
            )
            if defer_verification:
                for row in route_rows:
                    row["state"] = "pending_verification"
            observation.actual_params[OUTCOMES] = route_rows
        inserted = self.store.record_observation(
            observation, () if is_retained_read else result.documents,
            {} if is_retained_read else result.texts, checkpoint,
            claims=[d.claim for d in decisions if d.claim is not None],
            inserted_claims=inserted_claims, completed_task=task,
        )
        accepted = [claim for claim in inserted_claims if claim.status is ClaimStatus.ACCEPTED]
        if route_rows and accepted:
            route_rows = route_outcomes(
                task, observation, sent, result.documents, accepted, opportunity,
                self.store.get_entity(opportunity.entity_id, run.run_id),
                    self.config, run.cutoff_date,
            )
        self.store.log_event(run.run_id, "executing", "observation", {
            "task_id": task.task_id, "observation_id": observation.observation_id,
            "tool": observation.tool, "status": observation.status.value,
            "items": observation.item_count, "documents": list(observation.document_ids),
            "per_source": observation.per_source, "requests": observation.request_count,
            "retry_count": observation.retry_count, "claims_inserted": inserted,
            "stop_reason": observation.stop_reason,
            **({OUTCOMES: route_rows} if route_rows else {}),
            **({"committed_at": dispatch_timestamp()} if self.scheduling else {}),
            **({"verification_deferred": True} if observation.read_at is None else {}),
            **{key: observation.actual_params[key]
                                       for key in ("relevance_filtered", "relevance_rejected")
               if key in observation.actual_params},
        }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        if defer_verification:
            return accepted
        self._log_verification(run, opportunity, decisions, inserted_claims, now=now, observation=observation)
        if task.params.get("planned_read"):
            examined = list((observation.article_reading or {}).get("inspected_passages", ()))[:3]
            self.store.log_event(run.run_id, "verifying", EventType.PLANNED_READ_RESULT, {
                "status": observation.status.value, "target_gap": util.public_event_text(task.target_gap, 140),
                "observation_id": observation.observation_id, "documents": list(observation.document_ids),
                "examined_passages": examined, "round_index": round_index,
                **({"model_reviewed_requested_passages": bool(examined)} if is_retained_read else {}),
                "accepted": len(accepted), "reason": observation.stop_reason,
            }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        if origin_id := task.params.get("evidence_followup_search_task_id"):
            origin = self.store.get_task(origin_id, run.run_id)
            self.store.log_event(run.run_id, "verifying", EventType.EVIDENCE_FOLLOWUP_RESULT, {
                "search_task_id": origin_id, "read_task_id": task.task_id,
                "document_id": (origin.params.get("evidence_followup") or
                                origin.params.get("academic_discovery") or {}).get("origin_document_id", ""),
                "documents": list(observation.document_ids), "status": observation.status.value,
                "accepted": len(accepted),
                "reason": observation.stop_reason,
            }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        decision_task = task
        if parent_id := (task.params.get("evidence_followup_search_task_id") or task.params.get("search_task_id")
                         or task.params.get("article_search_task_id")):
            try:
                decision_task = self.store.get_task(parent_id, run.run_id)
            except StoreError:
                pass
        if decision := decision_task.params.get("evidence_decision"):
            self.store.log_event(run.run_id, "verifying", EventType.EVIDENCE_DECISION_RESULT, {
                "decision_id": decision["decision_id"], "card_id": decision_task.card_id,
                "search_task_id": decision_task.task_id, "tool": task.tool,
                "status": observation.status.value, "items": observation.item_count,
                "documents": list(observation.document_ids), "requests": observation.request_count,
                "accepted": [{"claim_id": claim.claim_id, "judgment_key": claim.judgment_key,
                              "support": claim.support.value, "document_id": claim.document_id,
                              "fact": util.public_event_text(claim.fact, limit=145)} for claim in accepted],
                "unaccepted": dict(Counter(d.reason_code for d in decisions if not d.accepted)),
                "outcome": ("有新增已核事实" if accepted else "核验通过，无新增落账" if any(d.accepted for d in decisions)
                            else "已读原件，关键结论仍待核" if observation.document_ids
                            else "有候选，待回读核验" if observation.item_count else "当前入口未取得对应原件"),
                "stop_reason": observation.stop_reason,
            }, opportunity_id=opportunity.opportunity_id, task_id=task.task_id, now=now)
        return accepted

    # ------------------------------------------------------------------ #
    # verification / window / lifecycle
    # ------------------------------------------------------------------ #
    def _verify_conflicts(self, opportunity: Opportunity, run_id: str, *,
                          now: str) -> list[Claim]:

        claims = self.store.list_claims(opportunity.opportunity_id, run_id)
        documents = self._documents(run_id)
        conflicts = detect_conflicts(opportunity.opportunity_id, claims, documents,
                                     run_id=run_id, now=now)
        for conflict in conflicts:
            if conflict.status == "open" and self.store.find_conflict(conflict.conflict_id, run_id):
                continue
            self.store.add_conflict(conflict)
            for claim_id in conflict.claim_ids:
                claim = self.store.find_claim(claim_id, run_id)
                if claim is None:
                    continue
                claim.status = ClaimStatus.CONFLICT
                if RC.R_CONFLICT not in claim.reasons:
                    claim.reasons = tuple(claim.reasons) + (RC.R_CONFLICT,)
                claim.reason_code = RC.R_CONFLICT
                self.store.update_claim(claim)
            self.store.log_event(run_id, "verifying", "conflict", {
                "conflict_id": conflict.conflict_id,
                "judgment_key": conflict.judgment_key,
                "claim_ids": list(conflict.claim_ids),
            }, opportunity_id=opportunity.opportunity_id, now=now)
        return self.store.list_claims(opportunity.opportunity_id, run_id)

    def _update_window(self, opportunity: Opportunity, claims: Sequence[Claim], *,
                       now: str, cutoff: str | None = None) -> Opportunity | None:
        """Apply procurement / research lifecycle facts to *this* opportunity."""
        window_map = self.config.thresholds.get("window_event_map", {}) or {}
        willingness_map = self.config.thresholds.get("window_willingness_map", {}) or {}
        documents = self._documents(opportunity.run_id)
        academic_entity = (self.store.get_entity(opportunity.entity_id, opportunity.run_id)
                           if opportunity.track is Track.ACADEMIC else None)
        events: list[tuple[str, str, str, str | None]] = []  # date,status,claim,deadline
        procurement_events: list[tuple[str, str, str, str | None]] = []
        ignored = 0
        for claim in claims:
            if claim.status is not ClaimStatus.ACCEPTED:
                continue
            if claim.support is Support.BACKGROUND:
                continue
            is_procurement = claim.fact_class == "willingness.procurement_event"
            if is_procurement:
                status = window_map.get(claim.judgment_key)
                if not status:
                    continue
                if not self._window_claim_matches(opportunity, claim):
                    if claim.support is not Support.BACKGROUND:
                        claim.support = Support.BACKGROUND
                        claim.reasons = tuple(claim.reasons) + ("N_WINDOW_UNMATCHED_SCOPE",)
                        self.store.update_claim(claim)
                    ignored += 1
                    continue
            else:
                status = willingness_map.get(claim.fact_class)
                if not status or (claim.validated_anchor or 0) < 3:
                    continue
            doc = documents.get(claim.document_id)
            if (not is_procurement and academic_entity and doc and workflow_enabled(self.config, Track.ACADEMIC)
                    and academic_construction_background(doc, self.store.get_document_text(claim.document_id) or "",
                                                         claim, academic_entity)):
                continue
            if not is_procurement and opportunity.track == Track.INDUSTRY and workflow_enabled(self.config, Track.INDUSTRY):
                if industry_construction_scope(opportunity, doc, claim, cutoff) is None:
                    continue
                status = WindowStatus.INTENT.value
            date = util.iso_date(doc.publish_date) if doc else None
            if not date or (cutoff and date > cutoff):
                continue
            cited_deadlines = ({day for citation in claim.citations
                                if (day := util.extract_deadline(citation.quote))}
                               if status not in TERMINAL_WINDOWS else set())
            if len(cited_deadlines) > 1:
                continue
            deadline = next(iter(cited_deadlines), None)
            if (opportunity.opportunity_type == "procurement_lot" and is_procurement
                    and status == "open_solicitation" and not deadline):
                deadline = util.extract_deadline(self.store.get_document_text(claim.document_id) or "")
                if not deadline:
                    continue
            event = (date, str(status), claim.claim_id, deadline)
            (procurement_events if is_procurement else events).append(event)
        if ignored:
            self.store.log_event(opportunity.run_id, "verifying", "window_event_unmatched", {
                "reason": "机会未绑定同一项目/标包，不据此关闭本机会",
                "ignored_claims": ignored,
            }, opportunity_id=opportunity.opportunity_id, now=now)
        events = procurement_events or events
        if not events:
            return None

        terminal = [event for event in events if event[1] in TERMINAL_WINDOWS]
        latest_date = max(event[0] for event in terminal or events)
        same_day = [event for event in events if event[0] == latest_date]
        statuses = {event[1] for event in same_day}
        ambiguous_deadline = self._apply_deadline(opportunity, events, now=now)
        _date, new_status, claim_id, _deadline = sorted(same_day)[-1]
        if len(statuses) > 1:
            self.store.log_event(opportunity.run_id, "verifying", "window_ambiguous", {
                "date": latest_date, "statuses": sorted(statuses),
                "claim_ids": [event[2] for event in same_day],
            }, opportunity_id=opportunity.opportunity_id, now=now)
            parsed = WindowStatus.UNKNOWN
        elif (opportunity.window_status.terminal_for_new_purchase
              and opportunity.opportunity_type != "procurement_lot"):
            return self._maybe_followup(opportunity, claims, now=now)
        elif ambiguous_deadline:
            parsed = WindowStatus.UNKNOWN
        else:
            try:
                parsed = WindowStatus(new_status)
            except ValueError:
                return None
            if (parsed in PROCUREMENT_DEADLINE_WINDOWS
                    and util.deadline_state(opportunity.window_deadline, cutoff) == "expired"):
                parsed = WindowStatus.CLOSED_PENDING_RESULT
        if opportunity.window_status is not parsed:
            old = opportunity.window_status
            opportunity.window_status = parsed
            opportunity.updated_at = now
            self.store.update_opportunity(opportunity)
            self.store.log_event(opportunity.run_id, "verifying", "window_event", {
                "from": old.value, "to": parsed.value, "claim_id": claim_id,
                "terminal": parsed.terminal_for_new_purchase,
            }, opportunity_id=opportunity.opportunity_id, now=now)
        if parsed.terminal_for_new_purchase:
            return self._maybe_followup(opportunity, claims, now=now)
        return None

    def _apply_deadline(self, opportunity: Opportunity,
                        events: Sequence[tuple[str, str, str, str | None]], *, now: str) -> bool:
        dated = [event for event in events if event[3]]
        if not dated:
            return False
        notice_date = max(event[0] for event in dated)
        latest = [event for event in dated if event[0] == notice_date]
        deadlines = {event[3] for event in latest}
        if len(deadlines) > 1:
            self.store.log_event(opportunity.run_id, "verifying", "window_ambiguous", {
                "date": notice_date, "deadlines": sorted(deadlines),
                "claim_ids": [event[2] for event in latest],
            }, opportunity_id=opportunity.opportunity_id, now=now)
        deadline = next(iter(deadlines)) if len(deadlines) == 1 else None
        if opportunity.window_deadline == deadline:
            return len(deadlines) > 1
        opportunity.window_deadline = deadline
        opportunity.updated_at = now
        self.store.update_opportunity(opportunity)
        self.store.log_event(opportunity.run_id, "verifying", "window_deadline", {
            "window_deadline": deadline, "window_tz": opportunity.window_tz,
            "notice_date": notice_date, "claim_ids": [event[2] for event in latest],
        }, opportunity_id=opportunity.opportunity_id, now=now)
        return len(deadlines) > 1

    def _maybe_followup(self, opportunity: Opportunity, claims: Sequence[Claim], *,
                        now: str) -> Opportunity | None:
        if opportunity.window_status not in TERMINAL_WINDOWS:
            return None
        for claim in claims:
            if claim.status is not ClaimStatus.ACCEPTED or claim.support is not Support.SUPPORT:
                continue
            if claim.fact_class not in {"willingness.owned_task",
                                        "willingness.timeline_hint",
                                        "willingness.formal_active"}:
                continue
            references = {ref for citation in claim.citations if (ref := util.extract_project_ref(citation.quote))}
            if len(references) != 1:
                continue
            reference = references.pop()
            if not reference or reference == (opportunity.project_ref or ""):
                continue
            existing = [o for o in self.store.list_opportunities(opportunity.run_id)
                        if o.entity_id == opportunity.entity_id
                        and (o.project_ref or "") == reference]
            if existing:
                continue
            seq = self.store.next_opportunity_seq(opportunity.run_id, opportunity.entity_id)
            suffix = opportunity.entity_id.split("-", 1)[-1]
            child = Opportunity(
                opportunity_id=f"O-{suffix}-{seq:02d}",
                run_id=opportunity.run_id, entity_id=opportunity.entity_id,
                track=opportunity.track, execution_unit=opportunity.execution_unit,
                experiment_stage=opportunity.experiment_stage,
                opportunity_type="followup_task", buyer=opportunity.buyer,
                project_ref=reference, parent_opportunity_id=opportunity.opportunity_id,
                title=f"{opportunity.execution_unit}：独立后续机会（{reference}）",
                site=opportunity.site, usage_department=opportunity.usage_department,
                instrument_manager=opportunity.instrument_manager,
                budget_owner=opportunity.budget_owner,
                security_reviewer=opportunity.security_reviewer,
                stage="attribution", research_status=ResearchStatus.QUEUED,
                window_status=WindowStatus.UNKNOWN,
                window_tz=opportunity.window_tz,
                notes=(f"由父机会 {opportunity.opportunity_id} 关闭窗口后的独立任务证据创建："
                       f"{claim.claim_id}"),
                created_at=now, updated_at=now)
            self.store.add_opportunity(child)
            self.store.log_event(opportunity.run_id, "verifying", "followup_opportunity", {
                "parent": opportunity.opportunity_id, "child": child.opportunity_id,
                "project_ref": reference, "claim_id": claim.claim_id,
            }, opportunity_id=opportunity.opportunity_id, now=now)
            return child
        return None

    @staticmethod
    def _window_claim_matches(opportunity: Opportunity, claim: Claim) -> bool:
        quotes = [part.quote for part in claim.citations]
        return (util.citations_match_project_ref(quotes, opportunity.project_ref)
                and (not opportunity.lot_ref or labelled_lot_refs("\n".join(quotes)) == {opportunity.lot_ref.casefold()}))

    @staticmethod
    def _has_ban(claims: Sequence[Claim]) -> bool:
        return any(c.status is ClaimStatus.ACCEPTED
                   and c.fact_class == "compliance.rebuttal_blocked" for c in claims)

    # ------------------------------------------------------------------ #
    # stop condition helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _procurement_deadline_expired(run: Run, opportunity: Opportunity) -> bool:
        return (opportunity.window_status in PROCUREMENT_DEADLINE_WINDOWS
                and util.deadline_state(opportunity.window_deadline, run.cutoff_date) == "expired")

    def _time_remaining(self, now: str | None = None) -> float | None:
        minutes = self.config.thresholds.budgets.get("wall_clock_minutes")
        started = util.parse_datetime(self._batch_started_at) if self._batch_started_at else None
        current = util.parse_datetime(now or self.clock())
        if not minutes or started is None or current is None:
            return None
        return float(minutes) * 60 - (current - started).total_seconds()

    def _deadline_reached(self, run: Run, now: str) -> bool:
        """Batch wall-clock budget, measured from the actual batch start."""
        remaining = self._time_remaining(now)
        return remaining is not None and remaining <= 0

    def _lead_keys(self, observations: Sequence[ToolObservation]) -> set[str]:
        """Distinct URLs and exact references already surfaced for this opportunity."""
        keys: set[str] = set()
        for observation in observations or ():
            for item in observation.items or ():
                doi = normal_doi(item.identifiers.get("doi")) if item.doc_type == DocType.PAPER else ""
                key = f"doi:{doi}" if doi else original_url_key(item.url, self.config.policy)
                if key:
                    keys.add(key)
            for lead in getattr(observation, "article_reading", {}).get("leads", ()):
                keys.add(f'article:{lead["document_id"]}:{lead["kind"]}:{lead["value"].casefold()}')
        return keys

    def _record_card_once(self, run_id: str, opportunity_id: str, *, card_id: str) -> None:
        """卡只在首次发出时计入卡预算；同卡重试只消耗请求次数。

        约定：调用方必须先把任务写入账本再调用本方法（现有 6 处调用都遵循），
        这样"该卡的第一个任务"就是账本里计数为 1 的那一次。
        """
        if not card_id:
            return
        tasks = self.store.list_tasks(opportunity_id, run_id)
        if sum(1 for task in tasks if task.card_id == card_id) <= 1:
            self.enforcer.record_card(run_id, opportunity_id)

    def _queue_transient_retries(self, run: Run, opportunity: Opportunity, *,
                                 now: str, limit: int = 2) -> list[QueryTask]:
        """把"暂时性失败"的任务原样重排一次（异常/限流/超时）。

        零命中属于查询问题，必须换查询词或换入口，交给规划器按 ``card_state``
        重写；这里只处理不换查询就能救回来的那类，避免同一张卡被无声丢弃。
        """
        tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        observations = {observation.task_id: observation for observation in
                        self.store.list_observations(run.run_id, opportunity.opportunity_id)}
        if self.enforcer.budget(run.run_id, opportunity.opportunity_id).requests_remaining <= 0:
            return []
        attempts = attempts_by_card(tasks)
        pending = {task.card_id for task in tasks if task.status is TaskStatus.QUEUED}
        # 同一张卡只要有一次可用观察，就不再为它的其它失败尝试排队重试。
        usable_cards = {
            task.card_id for task in tasks
            if (observation := observations.get(task.task_id)) is not None
            and observation.status.usable
        }
        queued: list[QueryTask] = []
        for task in tasks:
            if len(queued) >= limit:
                break
            if self._is_evidence_followup(task) or task.params.get("experiment_probe"):
                continue
            if task.status not in (TaskStatus.FAILED, TaskStatus.DONE):
                continue
            if not task.card_id or task.card_id in pending or task.card_id == "READ":
                continue
            if task.card_id in usable_cards:
                continue
            observation = observations.get(task.task_id)
            if observation is None:
                continue
            if (full_q_coverage(self.config, opportunity) and "q_coverage_rank" in task.params
                    and not observation.request_count):
                continue  # The first-probe route owns this card until a request is sent.
            kind, hint = classify_failure(
                status=observation.status.value,
                stop_reason=str(observation.stop_reason or ""),
                error=str(observation.error or ""),
                items=len(observation.items or ()),
                documents=len(observation.document_ids or ()),
            )
            if kind != RETRY_SAME or attempts.get(task.card_id, 0) >= self.enforcer.card_attempts_max:
                continue
            version = int(task.query_version or 1) + 1
            key = util.digest_obj({"run": run.run_id, "opportunity": opportunity.opportunity_id,
                                   "retry_of": task.task_id, "version": version})
            if self.store.find_task_by_key(run.run_id, key) is not None:
                continue
            retry = QueryTask(
                task_id=util.make_id("QT", run.run_id, opportunity.opportunity_id,
                                     task.card_id, "RETRY", version),
                run_id=run.run_id, opportunity_id=opportunity.opportunity_id,
                card_id=task.card_id, target_gap=task.target_gap, tool=task.tool,
                sources=task.sources, params={key: value for key, value in task.params.items()
                    if key not in {"q_coverage_rank", "q_coverage_reserve", "q_first_source"}},
                depends_on=task.depends_on, budget_requests=1, query_version=version,
                idempotency_key=key, status=TaskStatus.QUEUED, created_at=now, updated_at=now,
            )
            self.store.add_task(retry)
            self._record_card_once(run.run_id, opportunity.opportunity_id, card_id=task.card_id)
            self.store.log_event(run.run_id, "planning", "card_retry_planned", {
                "card_id": task.card_id, "retry_of": task.task_id, "task_id": retry.task_id,
                "attempt": int(task.query_version or 1) + 1, "hint": hint,
            }, opportunity_id=opportunity.opportunity_id, task_id=retry.task_id, now=now)
            queued.append(retry)
        return queued

    def _repeat_source_hit(self, run_id: str, opportunity_id: str) -> bool:
        limit = int(self.config.thresholds.stop_conditions.get("repeat_source_limit", 2))
        zeros: Counter[str] = Counter()
        for observation in self.store.list_observations(run_id, opportunity_id):
            if observation.items:
                continue
            for source_id, status in (observation.per_source or {}).items():
                value = status.get("status") if isinstance(status, Mapping) else None
                if value in (None, "empty", "blocked", "unknown_empty", "degraded"):
                    zeros[str(source_id)] += 1
        return any(count >= limit for count in zeros.values())

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _documents(self, run_id: str) -> dict[str, DocumentVersion]:
        return {doc.document_id: doc for doc in self.store.list_documents(run_id)}

    def _sanitize_query(self, params: dict, proposal, run: Run, opportunity: Opportunity,
                        entity: Entity, card_id: str, *, now: str,
                        rejection: list[str] | None = None) -> dict | None:
        """Repair obviously-unusable search text before it reaches a provider.

        A rendered template with an empty slot (``“”``) or a query without the
        target's name recalls only unit-level pages, which the relevance gate
        then rejects wholesale.  Returning ``None`` marks the action invalid so
        the round can spend its card somewhere useful instead.
        """
        query = params.get("query")
        is_search = (proposal.action.value == "search"
                     or str(proposal.tool or "").startswith("search"))
        if not isinstance(query, str) or not is_search:
            return params
        audit = proposal.query_audit if isinstance(proposal, QueryAction) else None
        preserve_anchor = audit is not None and audit.verified_anchor
        names = () if preserve_anchor else (entity.canonical_name, *(entity.aliases or ()))
        cleaned, tags = sanitize_search_query(
            query, names=names,
            unit=("" if preserve_anchor
                  else str(entity.primary_unit or opportunity.execution_unit or "")),
        )
        # "Anchor first, then expand with anchors": once the scholar's school/department
        # is anchored, inject it into broad university-level cards so searches do not
        # pull unrelated departments from the same university.
        if (cleaned and not preserve_anchor and opportunity.track is Track.ACADEMIC
                and card_id in {"Q04", "Q06", "Q14", "Q24", "Q27", "Q28", "Q29", "Q30"}
                and not (params.get("filters") or {}).get("origin_document_id")):
            anchored_depts = retrieval_relevance.extract_anchored_departments(
                entity, self.store.list_claims(opportunity.opportunity_id, run.run_id),
            )
            if anchored_depts:
                dept = anchored_depts[0]
                if dept.casefold() not in cleaned.casefold() and len(cleaned) + len(dept) + 1 <= 240:
                    cleaned = f"{cleaned} {dept}".strip()
                    tags = (*tags, "department_anchored")
        if cleaned == query:
            return params
        if not audit:
            self.store.log_event(run.run_id, "planning", EventType.QUERY_SANITIZED, {
                "card_id": card_id, "tags": list(tags),
                "before": util.clip(util.redact_pii(query), 200),
                "after": util.clip(util.redact_pii(cleaned), 200),
            }, opportunity_id=opportunity.opportunity_id, now=now)
        if not cleaned:
            if rejection is not None:
                rejection.append(RC.P_ACTION_INVALID + ":query_empty")
            return None
        params["query"] = cleaned
        return params

    def _build_task(self, proposal, run: Run, opportunity: Opportunity,
                    entity: Entity, now: str,
                    rejection: list[str] | None = None, *, experiment_probe: bool = False,
                    coverage_revisit: Mapping[str, Any] | None = None) -> QueryTask | None:
        params = json.loads(util.canonical_json(proposal.params or {}))
        for field in ("evidence_followup", "evidence_followup_search_task_id", "evidence_decision",
                      "academic_discovery", "verification_deferred",
                      "institution_procurement_search_task_id", "procurement_scope", "procurement_stage",
                      "experiment_attachment_exploration", "retained_passages", "planned_read",
                      "affiliation_candidate_id", "affiliation_observation_id", "q_coverage_rank",
                      "q_coverage_reserve", "q_coverage_optional_reserve", "q_coverage_revisit",
                      "q_first_source", "gap_source_followup",
                      "paper_read_request_reserve",
                      "revisit_basis", "retrieval_depth"):
            params.pop(field, None)
        if params.get("candidate_scope") == "affiliation_diagnosis":
            params.pop("candidate_scope")
        if not experiment_probe:
            params.pop("experiment_probe", None)
        if proposal.expected_evidence:
            params.setdefault("expected_evidence", list(proposal.expected_evidence))
        card_id = proposal.card_id or ""
        card = self.config.cards.get(card_id)
        if (card and card.source_queries and proposal.action is ActionName.SEARCH
                and not experiment_probe and coverage_revisit is None):
            sources = params.get("sources") or card.source_ids
            params["sources"] = util.distinct_ordered((*sources, *card.source_queries))
        if (opportunity.opportunity_type == "site_research" and opportunity.origin_document_id
                and card_id in {"Q08", "Q12", "Q14", "Q16", "Q26"}):
            query = str(params.get("query") or "")
            site_names = (opportunity.execution_unit, *opportunity.unit_aliases)
            if all(util.norm_for_match(name) not in util.norm_for_match(query) for name in site_names):
                query = f'"{opportunity.execution_unit}" {query}'.strip()
            if re.search(r"(?:平台|工程|项目|产线|生产线)$", opportunity.title):
                params.setdefault("filters", {}).setdefault("project_title", opportunity.title)
                if card_id in {"Q12", "Q14"} and opportunity.title not in query:
                    query = f'"{opportunity.title}" {query}'
            params["query"] = query
        if not experiment_probe:
            params = self._sanitize_query(params, proposal, run, opportunity, entity,
                                          card_id, now=now, rejection=rejection)
        if params is None:
            return None
        all_tasks = self.store.list_tasks(opportunity.opportunity_id, run.run_id)
        if proposal.depends_on and not {task.task_id for task in all_tasks}.issuperset(
            proposal.depends_on,
        ):
            if rejection is not None:
                rejection.append(RC.P_DEPENDENCY_UNMET)
            return None
        observed = {observation.task_id: observation for observation in
                    self.store.list_observations(run.run_id, opportunity.opportunity_id)}
        if proposal.action is ActionName.READ and isinstance(params.get("url"), str):
            url = original_url_key(params["url"], self.config.policy)
            history = tuple(observed.values())
            if url in covered_read_urls(history, all_tasks, self._documents(run.run_id), self.config.policy):
                if rejection is not None:
                    rejection.append(RC.P_DUPLICATE_TASK)
                self.store.log_event(run.run_id, "planning", EventType.ORIGINAL_ALREADY_READ, {
                    "url": util.public_event_text(url), "card_id": card_id,
                }, opportunity_id=opportunity.opportunity_id, now=now)
                return None
            if opportunity.track is Track.ACADEMIC:
                if url in certificate_failed_originals(history, all_tasks, self.config.policy):
                    if rejection is not None:
                        rejection.append(RC.P_DUPLICATE_TASK)
                    return None
                hits = [item for observation in history for item in observation.items]
                roots = faculty_candidate_roots(hits, entity, self.config)
                matching_hits = [item for item in hits if original_url_key(item.url, self.config.policy) == url]
                if matching_hits and all(unrelated_faculty_candidate(item, entity, self.config, roots)
                                         for item in matching_hits):
                    excerpts = self._faculty_identity_excerpts(run, opportunity)
                    if all(unrelated_faculty_candidate(item, entity, self.config, roots, identity_excerpts=excerpts)
                           for item in matching_hits):
                        if rejection is not None:
                            rejection.append(RC.P_DEPENDENCY_UNMET)
                        return None
        existing = [t for t in all_tasks if t.card_id == card_id]
        for task in existing:
            if util.canonical_json(task.params) != util.canonical_json(params):
                continue
            previous = observed.get(task.task_id)
            # 同样参数已经产出了可用观察，才算重复；上次失败/零命中允许作为重试再发
            # （查询版本 +1），这样"同一张卡重试"不会被去重逻辑吃掉。
            if previous is None or previous.status.usable:
                return None
        if coverage_revisit is not None:
            params["q_coverage_revisit"] = dict(coverage_revisit)
        version = (max((t.query_version for t in existing), default=0) + 1)
        task_id = util.make_id("QT", run.run_id, opportunity.opportunity_id, card_id,
                               version, util.canonical_json(params))
        idempotency_key = util.digest_obj({
            "run": run.run_id, "opportunity": opportunity.opportunity_id,
            "card": card_id, "version": version, "params": params,
        })
        if isinstance(proposal, QueryAction) and (audit := proposal.query_audit):
            query = str(params.get("query") or "")
            self.store.log_event(run.run_id, "planning", EventType.QUERY_SANITIZED, {
                "kind": "rewrite_gate", "card_id": card_id,
                "mode": audit.mode, "reason": audit.reason,
                "term_origins": list(audit.term_origins),
                "normalizations": list(audit.normalizations),
                "suggested_sha256": audit.suggested_sha256,
                "accepted_query_sha256": audit.accepted_query_sha256,
                "task_query_sha256": util.sha256_text(query),
            }, opportunity_id=opportunity.opportunity_id, task_id=task_id, now=now)
        return QueryTask(
            task_id=task_id, run_id=run.run_id,
            opportunity_id=opportunity.opportunity_id, card_id=card_id,
            target_gap=proposal.target_gap, tool=proposal.tool or "search_records",
            sources=tuple(params.get("sources") or ()), params=params,
            depends_on=tuple(proposal.depends_on), budget_requests=1,
            query_version=version, idempotency_key=idempotency_key,
            status=TaskStatus.QUEUED, created_at=now, updated_at=now,
        )

    def _evaluate(self, opportunity: Opportunity, claims: Sequence[Claim],
                  documents: Mapping[str, DocumentVersion], *,
                  cutoff: str) -> OpportunityScore | None:
        try:
            from ..decision.scoring import evaluate_opportunity
            entity = self.store.get_entity(opportunity.entity_id, opportunity.run_id)
            return evaluate_opportunity(opportunity, list(claims), documents, self.config,
                                        now=self.clock(), entity=entity, cutoff=cutoff)
        except Exception as exc:
            self.store.log_event(opportunity.run_id, "gap_check", "evaluate_error", {
                "error": str(exc)[:300]}, opportunity_id=opportunity.opportunity_id,
                now=self.clock())
            return None

    def _build_gaps(self, opportunity: Opportunity, score: OpportunityScore | None,
                    claims: Sequence[Claim], run_id: str, *, now: str) -> list[Gap]:
        try:
            from ..evidence.gap import build_gaps
            self.store.close_gaps(opportunity.opportunity_id, run_id)
            gaps = build_gaps(opportunity, score, list(claims), self.config, run_id=run_id)
            recovery = {}
            if score and gaps:
                plan = recovery_plan(self.config, opportunity, score, claims)
                last_review = self._saved_evidence_review(run_id, opportunity.opportunity_id)
                recovery = apply_recovery(gaps, plan, last_review)
            self.store.save_gaps(gaps)
            self.store.log_event(run_id, "gap_check", "gaps", {
                "gap_ids": [g.gap_id for g in gaps],
                **({"recovery_actions": recovery} if recovery else {}),
                "reasons": sorted({g.reason_code for g in gaps}),
            }, opportunity_id=opportunity.opportunity_id, now=now)
            return gaps
        except Exception as exc:
            self.store.log_event(run_id, "gap_check", "gap_error", {
                "error": str(exc)[:300]}, opportunity_id=opportunity.opportunity_id, now=now)
            return []

    # ------------------------------------------------------------------ #
    # freeze / snapshot
    # ------------------------------------------------------------------ #
    def _freeze(self, run: Run, opportunity: Opportunity, entity: Entity, *,
                stop_reason: str, rounds: int, errors: list[str]) -> OpportunityRunResult:
        now = self.clock()
        run_id = run.run_id
        claims = self.store.list_claims(opportunity.opportunity_id, run_id)
        documents = self._documents(run_id)
        from ..decision.scoring import evaluate_opportunity
        from ..decision.tiers import tier_for
        score = evaluate_opportunity(opportunity, claims, documents, self.config,
                                     now=now, entity=entity, cutoff=run.cutoff_date)
        try:
            score.tier = tier_for(score, opportunity, claims, self.config, cutoff=run.cutoff_date)
        except Exception as exc:
            score.tier = None
            self.store.log_event(run_id, "freezing", "tier_error", {
                "error": str(exc)[:300]}, opportunity_id=opportunity.opportunity_id, now=now)
        self.store.save_score(score)
        lot_closed = (opportunity.opportunity_type == "procurement_lot"
                      and opportunity.window_status.terminal_for_new_purchase)
        if lot_closed:
            self.store.close_gaps(opportunity_id=opportunity.opportunity_id, run_id=run_id)
            gaps = []
        else:
            gaps = self._build_gaps(opportunity, score, claims, run_id, now=now)
        self._set_stage(opportunity, "freezing", now=now)
        if full_q_coverage(self.config, opportunity):
            scoped_tasks = self.store.list_tasks(opportunity.opportunity_id, run_id)
            scoped_observations = self.store.list_observations(run_id, opportunity.opportunity_id)
            options = self._q_first_options(
                run, opportunity, entity, scoped_tasks, claims, scoped_observations,
            )
            reason = ("当前策略未开放公开检索。" if not self.config.policy.permitted("public_search")
                      else "本次登记来源均受限、不可用或已尝试切换，尚未发出首查请求。")
            blocked_first = {card_id: reason for card_id, sources in options.items() if not sources}
            if stop_reason == RC.S_NO_VIABLE_EVIDENCE_ROUTE and callable(
                getattr(self.registry, "_plan", None)
            ):
                viable = {task.card_id for task in self._q_first_probe_tasks(
                    run, opportunity, entity, scoped_tasks, options, now=now,
                )}
                # Keep cards pending if a hard limit blocked task creation.
                budget = self.enforcer.budget(run_id, opportunity.opportunity_id)
                registered = {task.card_id for task in scoped_tasks}
                budget_blocked = {task.card_id for task in scoped_tasks
                                  if task.stop_reason == RC.P_BUDGET_EXHAUSTED
                                  and "q_coverage_rank" in task.params}
                blocked_first.update({
                    card_id: reason for card_id in options.keys() - viable - budget_blocked
                    if budget.requests_remaining
                    and (card_id in registered or budget.cards_remaining)
                })
            sent_by_task, _ = self.store.external_request_activity(
                run_id, opportunity.opportunity_id,
            )
            receipt = coverage_receipt(self.config, opportunity, entity, tasks=scoped_tasks,
                observations=scoped_observations, claims=claims, stop_reason=stop_reason,
                unavailable_first_sources=blocked_first,
                sent_by_task=sent_by_task,
                fixture_by_task=self._fixture_request_counts(
                    run_id, opportunity.opportunity_id, scoped_observations,
                ))
            self.store.log_event(run_id, "freezing", EventType.Q_CARD_COVERAGE, receipt,
                                 opportunity_id=opportunity.opportunity_id, now=now)
        workflow = score.business_workflow
        workflow_finished = workflow is None or workflow.need.status == "passed"
        workflow_stopped = workflow is not None and workflow.stopped
        complete = (score.complete and workflow_finished) or lot_closed or workflow_stopped
        opportunity.research_status = (
            ResearchStatus.FROZEN if complete and stop_reason not in
            (RC.S_CANCELLED, RC.S_CUTOFF_REACHED)
            else ResearchStatus.PARTIAL
        )
        opportunity.updated_at = now
        self.store.update_opportunity(opportunity)
        accepted = sum(1 for c in claims if c.status is ClaimStatus.ACCEPTED)
        observations = self.store.count_observations(run_id, opportunity.opportunity_id)
        budget = self.enforcer.budget(run_id, opportunity.opportunity_id)
        self.store.log_event(run_id, "freezing", "score", {
            "s": score.s, "l": score.l, "u": score.u, "coverage": score.coverage,
            "tier": score.tier.value if score.tier else None,
            "complete": score.complete,
            "dimensions": {k: v.anchor for k, v in score.dimensions.items()},
            "evidence_digest": score.evidence_digest,
            "stop_reason": stop_reason,
            "rounds": rounds, "requests_used": budget.requests_used,
            "model_calls_used": budget.model_calls_used,
            **({f"{opportunity.track.value}_workflow": workflow.to_dict()} if workflow is not None else {}),
        }, opportunity_id=opportunity.opportunity_id, now=now)
        self.store.save_checkpoint(Checkpoint(
            checkpoint_id=util.make_id("CP", run_id, opportunity.opportunity_id, "final"),
            run_id=run_id, opportunity_id=opportunity.opportunity_id, stage="freezing",
            state={"stop_reason": stop_reason, "rounds": rounds,
                   "score_id": score.score_id,
                   "research_status": opportunity.research_status.value},
            created_at=now))
        return OpportunityRunResult(
            opportunity_id=opportunity.opportunity_id,
            research_status=opportunity.research_status.value,
            stop_reason=stop_reason, rounds=rounds, claims_accepted=accepted,
            observations=int(observations), score=score,
            gap_ids=tuple(g.gap_id for g in gaps), errors=tuple(errors))

    def _freeze_snapshot(self, run_id: str, *, now: str) -> Snapshot:
        run = self.store.get_run(run_id)
        evidence_digest = self.store.evidence_digest(run_id)
        scores = self.store.list_scores(run_id)
        by_tier: dict[str, dict[str, list[str]]] = {}
        for score in {row.opportunity_id: row for row in scores}.values():
            track = score.track.value
            tier = score.tier.value if score.tier else "unranked"
            by_tier.setdefault(track, {}).setdefault(tier, []).append(score.opportunity_id)
        snapshot = Snapshot(
            snapshot_id=util.make_id("SN", run_id, evidence_digest, run.config_digest),
            run_id=run_id, created_at=now, config_digest=run.config_digest,
            evidence_digest=evidence_digest,
            payload={
                "run": run.to_dict(),
                "receipt": self.store.get_receipt(run_id),
                "counts": self.store.counts(run_id),
                "tiers": by_tier,
                "scores": [s.to_dict() for s in scores],
                "config_digest": run.config_digest,
                "evidence_digest": evidence_digest,
                "device_table_version": run.device_table_version,
            })
        self.store.save_snapshot(snapshot)
        return snapshot
