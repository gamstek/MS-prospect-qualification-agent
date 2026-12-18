"""Read-only Q-card evidence shared by report text and radar images."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

from ..config import Config
from ..domain import ClaimStatus, Entity, Opportunity, Run, Support
from ..events import EventType
from ..runtime.q_coverage import CoverageReceipt, coverage_receipt


@dataclass(frozen=True)
class CardActivity:
    """Reconstructed receipt, independent rebuttals and availability of probe records."""

    receipt: CoverageReceipt
    rebuttals: frozenset[str]
    auditable: bool


def report_card_activity(
    run: Run,
    config: Config,
    views: Mapping[str, Any],
    opportunities: Mapping[str, Opportunity],
    entities: Mapping[str, Entity],
    traceable: AbstractSet[str] | None,
    recorded: Mapping[str, Mapping[str, Any]],
) -> dict[str, CardActivity]:
    """Reconstruct first probes for each opportunity, without changing the ledger.

    Args:
        run: Batch whose external requests are being counted.
        config: Frozen playbooks and card rules.
        views: Tasks, observations, claims and audit records from publication.
        opportunities: Opportunities visible in this report.
        entities: Entity registry for checking ownership and prerequisites.
        traceable: Claim IDs verified against archived originals.
        recorded: Latest legacy receipts, used only to preserve source limitations.

    Returns:
        Per-opportunity receipts. A probe requires a direct Q task and a matching
        external transport start. A read can provide evidence but cannot prove a probe.
    """
    if not getattr(config, "cards", None):
        return {}
    tasks, observations = defaultdict(list), defaultdict(list)
    probes, audited = defaultdict(set), set()
    starts, fixtures = defaultdict(lambda: defaultdict(set)), defaultdict(dict)
    supports, rebuttals = defaultdict(list), defaultdict(list)
    for task in views.get("tasks", ()):
        key = task.opportunity_id
        if task.run_id != run.run_id or key not in opportunities:
            continue
        tasks[key].append(task)
        if task.tool != "read_document" and task.card_id in config.cards:
            probes[key].add(task.task_id)
    for event in views.get("events", ()):
        key, task_id = event.get("opportunity_id"), event.get("task_id")
        if event.get("run_id") != run.run_id or key not in opportunities:
            continue
        kind, payload = event.get("event_type"), event.get("payload")
        if kind in (EventType.TOOL_REQUEST_RESERVED.value, EventType.TOOL_REQUEST_RELEASED.value):
            audited.add(key)
        if not isinstance(payload, Mapping) or payload.get("resource") != "external":
            continue
        if kind != EventType.UPSTREAM_REQUEST_STARTED.value:
            continue
        audited.add(key)
        request_id = payload.get("request_id")
        if task_id in probes[key] and isinstance(request_id, str) and request_id.strip():
            starts[key][task_id].add(request_id)
    for obs in views["observations"]:
        key = obs.opportunity_id
        if obs.run_id != run.run_id or key not in opportunities:
            continue
        observations[key].append(obs)
        count = obs.actual_params.get("fixture_requests")
        if obs.task_id in probes[key] and type(count) is int and count > 0:
            fixtures[key][obs.task_id] = count
    for claim in views["claims"]:
        key = claim.opportunity_id
        if (
            key not in opportunities
            or claim.run_id != run.run_id
            or claim.entity_id != opportunities[key].entity_id
            or claim.status is not ClaimStatus.ACCEPTED
            or traceable is None
            or claim.claim_id not in traceable
        ):
            continue
        if claim.support is Support.SUPPORT:
            supports[key].append(claim)
        elif claim.support is Support.REBUTTAL and claim.validated_anchor == 0:
            rebuttals[key].append(claim)

    activity = {}
    for key, opportunity in opportunities.items():
        entity = entities.get(opportunity.entity_id)
        if (
            entity is None
            or entity.run_id != run.run_id
            or opportunity.run_id != run.run_id
            or entity.track != opportunity.track
        ):
            continue
        old_rows = recorded.get(key, {}).get("cards") or ()
        unavailable = (
            {
                row["card_id"]: row["first_probe_reason"]
                for row in old_rows
                if isinstance(row, Mapping)
                and isinstance(row.get("card_id"), str)
                and row.get("first_probe_status") == "no_source"
                and isinstance(row.get("first_probe_reason"), str)
            }
            if isinstance(old_rows, (list, tuple))
            else {}
        )
        receipt = coverage_receipt(
            config,
            opportunity,
            entity,
            tasks=tasks[key],
            observations=observations[key],
            claims=supports[key],
            unavailable_first_sources=unavailable,
            sent_by_task={task: len(ids) for task, ids in starts[key].items()},
            fixture_by_task=fixtures[key],
        )
        for row in receipt["cards"]:
            if row["first_probe_status"] == "sent":
                row["first_probe_reason"] = "已核到本卡的外部传输启动回执。"
            elif row["first_probe_status"] == "pending":
                row["first_probe_reason"] = "未核到本卡首查的传输启动回执，预扣和回读均不计入。"
        # The runtime's "verified" includes both polarities. Isolate rebuttals
        # through the same document/card lineage instead of inferring them from scores.
        against = frozenset()
        if rebuttals[key]:
            negative = coverage_receipt(
                config,
                opportunity,
                entity,
                tasks=tasks[key],
                observations=observations[key],
                claims=rebuttals[key],
            )
            against = frozenset(
                row["card_id"] for row in negative["cards"] if row["supporting_claims"]
            )
        activity[key] = CardActivity(
            receipt,
            against,
            bool(tasks[key] and (key in audited or fixtures[key])),
        )
    return activity
