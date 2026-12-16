"""Admission and timing for evidence and model requests across active batches."""

from __future__ import annotations

import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from ..errors import ConfigError
from .async_runtime import CancellationToken

if TYPE_CHECKING:
    from ..store import Store


PROFILES = ("baseline", "rolling", "batch", "parallel-first")


@dataclass(frozen=True)
class Scheduling:
    rolling: bool = False
    active_opportunities: int = 1
    parallel_first_probes: bool = False
    external_in_flight: int = 2
    per_origin_in_flight: int = 1
    model_in_flight: int = 2

    @property
    def reserve_first_probes(self) -> bool:
        return self.parallel_first_probes or self.active_opportunities > 1

    def with_profile(self, profile: str) -> Scheduling:
        """Override only the scheduling policy, keeping equal resource capacities."""
        if profile not in PROFILES:
            raise ConfigError(f"编排模式须为 {', '.join(PROFILES)}")
        return replace(
            self,
            rolling=profile != "baseline",
            active_opportunities=2 if profile in ("batch", "parallel-first") else 1,
            parallel_first_probes=profile == "parallel-first",
        )

    @classmethod
    def load(cls, settings: Any) -> Scheduling | None:
        """Load optional settings. Old batch snapshots have no scheduling section."""
        if settings is None:
            return None
        if not isinstance(settings, Mapping):
            raise ConfigError("scheduling 须为配置对象")
        defaults = cls()
        values = {}
        for key in ("rolling", "parallel_first_probes"):
            value = settings.get(key, getattr(defaults, key))
            if type(value) is not bool:
                raise ConfigError(f"scheduling.{key} 须为布尔值")
            values[key] = value
        for key in (
            "active_opportunities",
            "external_in_flight",
            "per_origin_in_flight",
            "model_in_flight",
        ):
            value = settings.get(key, getattr(defaults, key))
            if type(value) is not int or value < 1:
                raise ConfigError(f"scheduling.{key} 须为正整数")
            values[key] = value
        if values["parallel_first_probes"] and not values["rolling"]:
            raise ConfigError("scheduling.parallel_first_probes 需要启用 scheduling.rolling")
        return cls(**values)


class DispatchDeadlineReached(Exception):
    """The batch deadline has elapsed while this request was waiting to start."""


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class RequestScope:
    store: Store
    run_id: str
    opportunity_id: str
    task_id: str | None
    limits: Scheduling
    cancellation: CancellationToken
    time_remaining: Callable[[], float | None]
    counts: Counter[str] = field(default_factory=Counter, compare=False, repr=False)

    def check(self) -> None:
        self.cancellation.check()
        remaining = self.time_remaining()
        if remaining is not None and remaining <= 0:
            raise DispatchDeadlineReached

    def log(self, event: str, payload: dict[str, Any]) -> None:
        self.store.log_event(
            self.run_id,
            "executing",
            event,
            payload,
            opportunity_id=self.opportunity_id,
            task_id=self.task_id,
            now=timestamp(),
            publish=False,
        )


request_scope: ContextVar[RequestScope | None] = ContextVar("mca_request_scope", default=None)
request_source: ContextVar[str] = ContextVar("mca_request_source", default="")
unsent_request: ContextVar[Callable[[], None] | None] = ContextVar(
    "mca_unsent_request",
    default=None,
)


@dataclass(frozen=True)
class RequestReservation:
    scope: RequestScope
    reservation_id: str
    refund: Callable[[], None]

    def __call__(self) -> None:
        self.release("not_sent")

    def release(self, reason: str) -> None:
        self.refund()
        self.scope.log("tool_request_released", {
            "reservation_id": self.reservation_id, "reason": reason,
            "source_id": request_source.get(),
        })


def reserve_external_request(scope: RequestScope, refund: Callable[[], None]) -> None:
    """Associate a budget debit with the next transport start on this task."""
    ticket = RequestReservation(scope, uuid4().hex, refund)
    unsent_request.set(ticket)
    scope.log("tool_request_reserved", {"reservation_id": ticket.reservation_id})


def release_unsent_request(reason: str) -> None:
    """Return a debit if the connector has not handed it to the transport gate."""
    refund = unsent_request.get()
    unsent_request.set(None)
    if isinstance(refund, RequestReservation):
        refund.release(reason)
    elif refund is not None:
        refund()


@dataclass(eq=False, frozen=True)
class _Waiter:
    origin: str
    total: int
    per_origin: int


class _RequestGate:
    """Admit the earliest eligible waiter without a cooled origin blocking other origins."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._waiting: list[_Waiter] = []
        self._active: set[_Waiter] = set()
        self._cooldown: dict[str, float] = {}

    def cool(self, origin: str, seconds: float) -> None:
        with self._condition:
            until = time.monotonic() + seconds
            self._cooldown[origin] = max(until, self._cooldown.get(origin, 0))
            self._condition.notify_all()

    def _next(self, now: float) -> _Waiter | None:
        if not self._waiting:
            return None
        participants = [*self._active, *self._waiting]
        if len(self._active) >= min(item.total for item in participants):
            return None
        counts = Counter(item.origin for item in self._active)
        by_origin: dict[str, int] = {}
        for item in participants:
            by_origin[item.origin] = min(
                item.per_origin, by_origin.get(item.origin, item.per_origin)
            )
        return next(
            (
                item
                for item in self._waiting
                if counts[item.origin] < by_origin[item.origin]
                and self._cooldown.get(item.origin, 0) <= now
            ),
            None,
        )

    @contextmanager
    def slot(self, waiter: _Waiter, scope: RequestScope) -> Iterator[None]:
        with self._condition:
            self._waiting.append(waiter)
            try:
                while True:
                    scope.check()
                    now = time.monotonic()
                    self._cooldown = {
                        key: until for key, until in self._cooldown.items() if until > now
                    }
                    if self._next(now) is waiter:
                        self._active.add(waiter)
                        break
                    self._condition.wait(0.1)
            finally:
                self._waiting.remove(waiter)
                self._condition.notify_all()
        try:
            yield
        finally:
            with self._condition:
                self._active.remove(waiter)
                self._condition.notify_all()


_EXTERNAL = _RequestGate()
_MODEL = _RequestGate()
_T = TypeVar("_T")


def _retry_after(headers: Mapping[str, Any]) -> float:
    value = next(
        (str(value) for key, value in headers.items() if str(key).casefold() == "retry-after"), ""
    )
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 1.0
    return max(seconds, 0.0) if math.isfinite(seconds) else 1.0


def dispatch_request(
    scope: RequestScope | None,
    origin: str,
    send: Callable[[float | None], _T],
    *,
    resource: str,
    before_send: Callable[[], None] | None = None,
    on_unsent: Callable[[], None] | None = None,
    search_provider: str = "",
    reservation_id: str = "",
) -> _T:
    """Wait for capacity, charge and send, then release immediately on return or failure.

    The callback receives remaining batch seconds for a bounded transport timeout. Request
    events contain only correlation IDs, the upstream hostname, outcome and timing.
    """
    if scope is None:
        if before_send is not None:
            before_send()
        return send(None)
    limits = scope.limits
    gate = _MODEL if resource == "model" else _EXTERNAL
    total = limits.model_in_flight if resource == "model" else limits.external_in_flight
    per_origin = total if resource == "model" else limits.per_origin_in_flight
    fields = {"request_id": uuid4().hex, "resource": resource, "origin": origin}
    if resource == "external":
        fields.update(source_id=request_source.get(), search_provider=search_provider,
                      reservation_id=reservation_id)
    queued = time.perf_counter()
    scope.log("upstream_request_queued", fields)
    started = None
    status = None
    responded = False
    error = ""
    try:
        with gate.slot(_Waiter(origin, total, per_origin), scope):
            scope.check()
            if before_send is not None:
                before_send()
            scope.log("upstream_request_started", fields)
            started = time.perf_counter()
            if resource == "external":
                scope.counts["external_sends"] += 1
            try:
                response = send(scope.time_remaining())
            except Exception as exc:
                status = getattr(exc, "status", None)
                if status == 429:
                    gate.cool(origin, _retry_after(getattr(exc, "headers", {}) or {}))
                raise
            status = getattr(response, "status", None)
            responded = status is not None
            if status == 429:
                gate.cool(origin, _retry_after(getattr(response, "headers", {}) or {}))
            return response
    except Exception as exc:
        error = type(exc).__name__
        raise
    finally:
        finished = time.perf_counter()
        if started is None and on_unsent is not None:
            on_unsent()
        scope.log(
            "upstream_request_finished",
            {
                **fields,
                "sent": started is not None,
                "status": status,
                "responded": responded,
                "error_type": error,
                "queue_ms": round(((started or finished) - queued) * 1000),
                "duration_ms": round((finished - started) * 1000) if started is not None else 0,
            },
        )


def dispatch_external(
    origin: str, send: Callable[[float | None], _T], *, search_provider: str = "",
) -> _T:
    """Link the latest connector charge to its transport admission, when available."""
    refund = unsent_request.get()
    unsent_request.set(None)
    return dispatch_request(
        request_scope.get(),
        origin,
        send,
        resource="external",
        on_unsent=refund,
        search_provider=search_provider,
        reservation_id=refund.reservation_id if isinstance(refund, RequestReservation) else "",
    )
