"""Typed, dependency-free event definitions and a small synchronous bus.

Why not Pydantic in the core?  The harness runtime is deliberately stdlib-only
so a frozen batch can be replayed on a bare Python install.  ``EventType`` is a
fixed string enum (the important part: stable event names for consumers) and
``Event`` is a frozen dataclass with the same validation guarantees we need at
this boundary.  A Pydantic model can be added later at an HTTP/SSE boundary
without dragging the dependency into the evidence ledger.

The bus is intentionally small:

* ``Store.log_event`` persists the audit row first, then publishes here;
* publishing never blocks the research loop on a slow consumer;
* ``StdoutPrinter`` subscribes with a background queue/worker thread;
* a failing subscriber can never break the runner.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping


class EventType(str, Enum):
    """Stable event names used across runner, CLI printer and future UIs."""

    # batch / run lifecycle
    RUN_CREATED = "run_created"
    BATCH_START = "batch_start"
    BATCH_END = "batch_end"
    OPPORTUNITY_START = "opportunity_start"
    OPPORTUNITY_ADMITTED = "opportunity_admitted"
    OPPORTUNITY_FINISHED = "opportunity_finished"
    OPPORTUNITY_ERROR = "opportunity_error"
    RUN_CANCELLED = "run_cancelled"
    RANKING_ERROR = "ranking_error"
    RESUME_RECOVERY = "resume_recovery"
    STAGE_TRANSITION = "stage_transition"

    # planning / model
    PLAN_PROPOSED = "plan_proposed"
    PLAN_REJECTED = "plan_rejected"
    PLAN_COVERAGE_MERGED = "plan_coverage_merged"
    Q_CARD_COVERAGE = "q_card_coverage"
    QUERY_SANITIZED = "query_sanitized"
    CARD_RETRY_PLANNED = "card_retry_planned"
    FOLLOWUP_QUERY_PLANNED = "followup_query_planned"
    RETRIEVAL_DEPTH_ROUTED = "retrieval_depth_routed"
    GAP_CONTINUATION = "gap_continuation"
    EVIDENCE_FOLLOWUP_RESULT = "evidence_followup_result"
    EVIDENCE_DECISION = "evidence_decision"
    EVIDENCE_DECISION_RESULT = "evidence_decision_result"
    PROCUREMENT_FOLLOWUP_PLANNED = "procurement_followup_planned"
    REVIEW_REQUESTED = "review_requested"
    LLM_FALLBACK = "llm_fallback"
    AGENT_FALLBACK = "agent_fallback"
    MODEL_CALL_STARTED = "model_call_started"
    MODEL_STREAM = "model_stream"
    MODEL_CALL_FINISHED = "model_call_finished"
    MODEL_CALL_CANCELLED = "model_call_cancelled"
    MODEL_BUDGET_EXCEEDED = "model_budget_exceeded"

    # tools / observations
    TOOL_CALL_STARTED = "tool_call_started"
    TOOL_DISPATCH_PAUSED = "tool_dispatch_paused"
    TOOL_RESULT_STAGED = "tool_result_staged"
    UPSTREAM_REQUEST_QUEUED = "upstream_request_queued"
    UPSTREAM_REQUEST_STARTED = "upstream_request_started"
    TOOL_REQUEST_RESERVED = "tool_request_reserved"
    TOOL_REQUEST_RELEASED = "tool_request_released"
    UPSTREAM_REQUEST_FINISHED = "upstream_request_finished"
    TOOL_HITS_RETURNED = "tool_hits_returned"
    TOOL_ERROR = "tool_error"
    OBSERVATION = "observation"
    OBSERVATION_RECOVERED = "observation_recovered"
    READ_PLANNED = "read_planned"
    PLANNED_READ_RESULT = "planned_read_result"
    ORIGINAL_ALREADY_READ = "original_already_read"
    SOURCE_CIRCUIT_SKIPPED = "source_circuit_skipped"

    # evidence / verification
    CLAIMS_VERIFIED = "claims_verified"
    SEMANTIC_REVIEW = "semantic_review"
    EVIDENCE_REVIEW = "evidence_review"
    CLAIM_SUBMIT_DENIED = "claim_submit_denied"
    CONFLICT = "conflict"
    CONFLICT_RESOLVED = "conflict_resolved"

    # window / lifecycle
    WINDOW_EVENT = "window_event"
    WINDOW_EVENT_UNMATCHED = "window_event_unmatched"
    WINDOW_AMBIGUOUS = "window_ambiguous"
    WINDOW_DEADLINE = "window_deadline"
    FOLLOWUP_OPPORTUNITY = "followup_opportunity"
    SITE_OPPORTUNITY = "site_opportunity"
    BUDGET_PROJECT_DISCOVERED = "budget_project_discovered"
    PROCUREMENT_LOT_DISCOVERED = "procurement_lot_discovered"

    # gap / score / report / governance
    GAPS = "gaps"
    GAP_ERROR = "gap_error"
    ROUND_PROGRESS = "round_progress"
    EVALUATE_ERROR = "evaluate_error"
    TIER_ERROR = "tier_error"
    SCORE = "score"
    REPORTS_RENDERED = "reports_rendered"
    REPORTS_FAILED = "reports_failed"
    REJECTED_CANDIDATES_FAILED = "rejected_candidates_failed"
    RETENTION_APPLIED = "retention_applied"

    @classmethod
    def coerce(cls, value: str | "EventType") -> "EventType":
        """Normalize a string/event into the fixed enum; raise for unknown names."""
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value))
        except ValueError as exc:
            raise ValueError(f"未知事件类型: {value!r}；请先在 EventType 登记") from exc


def _event_type_value(value: str | EventType) -> str:
    return EventType.coerce(value).value


@dataclass(frozen=True)
class Event:
    event_id: str
    run_id: str
    stage: str
    event_type: EventType
    payload: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = ""
    opportunity_id: str | None = None
    task_id: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Event":
        raw_payload = value.get("payload") or {}
        if not isinstance(raw_payload, Mapping):
            raw_payload = {"value": raw_payload}
        return cls(
            event_id=str(value.get("event_id") or ""),
            run_id=str(value.get("run_id") or ""),
            stage=str(value.get("stage") or ""),
            event_type=EventType.coerce(str(value.get("event_type") or "")),
            payload=dict(raw_payload),
            created_at=str(value.get("created_at") or ""),
            opportunity_id=(str(value["opportunity_id"])
                            if value.get("opportunity_id") else None),
            task_id=str(value["task_id"]) if value.get("task_id") else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "run_id": self.run_id,
            "stage": self.stage,
            "event_type": self.event_type.value,
            "payload": dict(self.payload),
            "created_at": self.created_at,
            "opportunity_id": self.opportunity_id,
            "task_id": self.task_id,
        }


Handler = Callable[[Event], None]


class EventBus:
    """Minimal thread-safe fan-out bus with failing-consumer isolation."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handlers: list[Handler] = []
        self._closed = False

    def subscribe(self, handler: Handler) -> Callable[[], None]:
        with self._lock:
            if self._closed:
                raise RuntimeError("EventBus 已关闭")
            self._handlers.append(handler)

        def _unsubscribe() -> None:
            with self._lock:
                if handler in self._handlers:
                    self._handlers.remove(handler)

        return _unsubscribe

    def publish(self, event: Event | Mapping[str, Any]) -> Event:
        normalized = event if isinstance(event, Event) else Event.from_mapping(event)
        with self._lock:
            handlers = tuple(self._handlers)
        for handler in handlers:
            try:
                handler(normalized)
            except Exception:
                # A bad observer must never abort the research loop.
                continue
        return normalized

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._handlers.clear()

    @property
    def handler_count(self) -> int:
        with self._lock:
            return len(self._handlers)


__all__ = ["Event", "EventBus", "EventType"]
