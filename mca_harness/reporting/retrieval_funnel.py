"""Aggregate audited retrieval costs and evidence without exporting ledger identifiers."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from ..config import Config
from ..domain import (
    RC,
    AccessLevel,
    Claim,
    ClaimStatus,
    DocumentVersion,
    Opportunity,
    OpportunityScore,
    QueryTask,
    Run,
    Support,
    ToolObservation,
)
from ..errors import StoreError
from ..runtime.q_coverage import card_lineage
from .card_activity import report_card_activity

_UNKNOWN = "unknown"
_READ = "read_document"
_BODY = (AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT)
_FIELDS = """
registered_cards attempted_cards fixture_cards search_requests read_requests unknown_requests
reservations releases unconfirmed_reservations fixture_requests reused_observations
duplicate_observations unknown_observations search_observations hit_observations hit_items
empty_searches failed_searches unknown_searches read_observations successful_reads empty_reads
failed_reads unknown_reads hit_cards read_cards body_cards abstract_cards model_read_cards
fact_cards cited_cards documents body_documents abstract_documents other_documents
unverified_documents model_read_documents model_unknown_documents traceable_facts
background_claims cited_facts unattributed_facts
search_request_cards read_request_cards search_tasks read_tasks
search_tasks_without_observation read_tasks_without_observation
external_documents reused_documents fixture_documents unknown_origin_documents
fact_documents cited_documents text_cards empty_only_searches inconclusive_searches
filtered_empty_searches empty_without_filter_record relevance_filtered_items
""".split()


@dataclass
class _Counts:
    """Deduplicate within one opportunity, including when combining several routes."""

    counts: Counter[str] = field(default_factory=Counter)
    ids: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def mark(self, name: str, key: str, card: str, stage: str = "") -> None:
        self.ids[name].add(key)
        if stage and card != _UNKNOWN:
            self.ids[f"{stage}_cards"].add(card)

    def merge(self, other: _Counts) -> None:
        self.counts.update(other.counts)
        for key, values in other.ids.items():
            self.ids[key].update(values)

    def summary(self, *, filtered: Mapping[str, int] | None = None) -> Counter[str]:
        result = self.counts.copy()
        result.update({key: len(values) for key, values in self.ids.items()})
        # Partition whole searches only after joining all of their source outcomes.
        searches = self.ids.get("search_observations", set())
        missed = searches - self.ids.get("hit_observations", set())
        uncertain = self.ids.get("failed_searches", set()) | self.ids.get("unknown_searches", set())
        empty = (missed & self.ids.get("empty_searches", set())) - uncertain
        result["empty_only_searches"] = len(empty)
        result["inconclusive_searches"] = len(missed - empty)
        if filtered is not None:
            # A multi-source receipt only carries the combined rejection count.
            result["filtered_empty_searches"] = len(empty.intersection(filtered))
            result["empty_without_filter_record"] = len(empty.difference(filtered))
            result["relevance_filtered_items"] = sum(filtered.values())
        result["text_cards"] = len(
            self.ids.get("body_cards", set()) | self.ids.get("abstract_cards", set())
        )
        usable = self.ids.get("body_documents", set()) | self.ids.get("abstract_documents", set())
        result["model_unknown_documents"] = len(
            usable - self.ids.get("model_read_documents", set())
        )
        return +result


def _code(value: str, prefix: str, allowed: Mapping[str, Any]) -> str:
    if isinstance(value, str) and re.fullmatch(prefix + r"[0-9]{2}", value) and value in allowed:
        return value
    return _UNKNOWN


def _single_source(task: QueryTask | None) -> str:
    return task.sources[0] if task and len(task.sources) == 1 else ""


def _model_passages(payload: Mapping[str, Any], observation: ToolObservation, doc_id: str) -> bool:
    """Require a completed non-fallback model read and a document-specific passage."""
    if (
        payload.get("planner") not in ("llm", "react")
        or payload.get("fallback") is not False
        or payload.get("error") != ""
        or payload.get("impact") in ("rules_reading", "kept_first_read")
        or type(payload.get("article_passages")) is not int
        or payload["article_passages"] <= 0
    ):
        return False
    passages = (observation.article_reading or {}).get("inspected_passages") or ()
    return any(isinstance(ref, str) and ref.startswith(doc_id + ":") for ref in passages)


def _cited(claim: Claim, score: OpportunityScore | None, opportunity: Opportunity) -> bool:
    """Count references in frozen scored dimensions, without re-evaluating the score."""
    if (
        not score
        or score.run_id != opportunity.run_id
        or score.opportunity_id != opportunity.opportunity_id
        or score.track != opportunity.track
    ):
        return False
    row = score.dimensions.get(claim.dimension.value)
    return bool(
        row
        and row.dimension == claim.dimension
        and type(row.anchor) is int
        and 0 <= row.anchor <= 5
        and claim.claim_id in row.claim_ids
    )


class _Funnel:
    """Collect route counts for a single opportunity. Raw join keys stay local."""

    def __init__(
        self,
        config: Config,
        cards: Mapping[str, Any],
        tasks: list[QueryTask],
        documents: Mapping[str, DocumentVersion],
        verified: Callable[[str], bool],
    ) -> None:
        self.config = config
        self.cards = cards
        self.tasks = {task.task_id: task for task in tasks}
        self.lineage = card_lineage(tasks)
        self.documents = documents
        self.verified = verified
        self.rows: dict[tuple[str, str], _Counts] = defaultdict(_Counts)
        self.started: dict[str, set[str]] = defaultdict(set)
        self.observed: set[str] = set()
        self.readings: dict[tuple[str, str], Mapping[str, Any]] = {}
        self.document_cards: dict[str, set[str]] = defaultdict(set)
        self.filtered: dict[str, int] = {}

    def row(self, card: str, source: str) -> _Counts:
        return self.rows[card, _code(source, "S", self.config.sources)]

    def card(self, task_id: str) -> str:
        return _code(self.lineage.get(task_id, ""), "Q", self.cards)

    def audit(self, events: list[Mapping[str, Any]]) -> None:
        """Only an external transport start spends a request. Never count queue entries."""
        seen = set()
        reserved, released, sent = set(), set(), set()
        for event in events:
            payload = event.get("payload")
            if not isinstance(payload, Mapping):
                continue
            kind = event.get("event_type")
            tid = event.get("task_id")
            rid = payload.get("reservation_id")
            if isinstance(rid, str) and rid.strip():
                if kind == "tool_request_reserved":
                    reserved.add((tid, rid))
                elif kind == "tool_request_released":
                    released.add((tid, rid))
            if (
                kind == "model_call_finished"
                and payload.get("kind") == "reading"
                and isinstance(payload.get("observation_id"), str)
            ):
                self.readings[tid, payload.get("observation_id")] = payload
            if kind != "upstream_request_started" or payload.get("resource") != "external":
                continue
            request = payload.get("request_id")
            if not isinstance(request, str) or not request.strip() or request in seen:
                continue
            seen.add(request)
            if isinstance(rid, str) and rid.strip():
                sent.add((tid, rid))
            task = self.tasks.get(tid)
            source = payload.get("source_id") or _single_source(task)
            if not isinstance(source, str):
                source = ""
            self.started[tid].add(source)
            action = "unknown" if not task else "read" if task.tool == _READ else "search"
            card = self.card(tid)
            row = self.row(card, source)
            row.counts[f"{action}_requests"] += 1
            if task:
                row.mark(f"{action}_tasks", tid, card, f"{action}_request")
        for name, keys in (
            ("reservations", reserved),
            ("releases", released),
            ("unconfirmed_reservations", reserved - released - sent),
        ):
            for tid, _ in keys:
                source = _single_source(self.tasks.get(tid))
                self.row(self.card(tid), source).counts[name] += 1

    def observe(self, obs: ToolObservation) -> None:
        """Keep online outcomes separate from simulated, reused and uncertain observations."""
        task = self.tasks.get(obs.task_id)
        card = self.card(obs.task_id)
        sources = self.started.get(obs.task_id, set())
        source = next(iter(sources)) if len(sources) == 1 else _single_source(task)
        params = obs.actual_params
        fixture = params.get("fixture_requests")
        key = obs.observation_id
        local = self.row(card, source)
        if type(fixture) is int and fixture > 0:
            origin = "fixture"
            local.counts["fixture_requests"] += fixture
        elif obs.stop_reason == RC.P_DUPLICATE_TASK:
            local.mark("duplicate_observations", key, card)
            return
        elif not obs.request_count and (
            params.get("retained_passages") or params.get("historical_original")
        ):
            origin = "reused"
            local.mark("reused_observations", key, card)
        elif task and task.tool == obs.tool and sources and obs.request_count > 0:
            origin = "external"
            self.observed.add(obs.task_id)
            if obs.tool != _READ:
                count = params.get("relevance_filtered")
                if type(count) is int and count > 0:
                    self.filtered[key] = count
                elif params.get("relevance_rejected"):
                    # Legacy detail samples show filtering but cannot recover its total.
                    self.filtered.setdefault(key, 0)
            for sid in sources:
                self._external(obs, card, sid, len(sources) == 1)
        else:
            origin = "unknown_origin"
            local.mark("unknown_observations", key, card)

        if not obs.status.usable:
            return
        reading = self.readings.get((obs.task_id, key), {})
        for doc_id in set(obs.document_ids):
            doc = self.documents.get(doc_id)
            if not doc:
                local.mark("unverified_documents", doc_id, card)
                continue
            row = self.row(card, doc.source_id)
            self.document_cards[doc_id].add(card)
            row.mark("documents", doc_id, card)
            row.mark(f"{origin}_documents", doc_id, card)
            if doc.access_level not in (*_BODY, AccessLevel.ABSTRACT):
                row.mark("other_documents", doc_id, card)
            elif not self.verified(doc_id):
                row.mark("unverified_documents", doc_id, card)
            else:
                stage = "body" if doc.access_level in _BODY else "abstract"
                row.mark(f"{stage}_documents", doc_id, card, stage)
                if _model_passages(reading, obs, doc_id):
                    row.mark("model_read_documents", doc_id, card, "model_read")

    def _external(self, obs: ToolObservation, card: str, source: str, single: bool) -> None:
        row = self.row(card, source)
        key = obs.observation_id
        read = obs.tool == _READ
        row.mark("read_observations" if read else "search_observations", key, card)
        detail = obs.per_source.get(source)
        status = detail.get("status") if isinstance(detail, Mapping) else None
        if not status and single:
            status = obs.status.value
        usable = obs.status.usable and status in ("ok", "partial")
        if read:
            success = usable and any(
                (doc := self.documents.get(doc_id)) and (single or doc.source_id == source)
                for doc_id in obs.document_ids
            )
            if success:
                row.mark("successful_reads", key, card, "read")
                return
        elif usable:
            hits = sum(
                1
                for item in obs.items
                if (item.source_id == source or (single and not item.source_id))
                and (item.url.strip() or item.title.strip() or item.identifiers)
            )
            if hits:
                row.counts["hit_items"] += hits
                row.mark("hit_observations", key, card, "hit")
                return
        outcome = "unknown"
        if status == "empty":
            outcome = "empty"
        elif status in ("degraded", "blocked"):
            outcome = "failed"
        row.mark(f"{outcome}_{'reads' if read else 'searches'}", key, card)

    def fact(self, claim: Claim, score: OpportunityScore | None, opportunity: Opportunity) -> None:
        """Prefer explicit review lineage. Ambiguous same-key searches receive no credit."""
        doc = self.documents.get(claim.document_id)
        if not doc:
            return
        linked = self.document_cards.get(claim.document_id, set())
        candidates = {claim.review_card_id} if claim.review_card_id and linked else linked
        matches = [
            card
            for card in candidates
            if card in self.cards and claim.judgment_key in self.config.cards[card].judgment_keys
        ]
        card = matches[0] if len(matches) == 1 else _UNKNOWN
        row = self.row(card, doc.source_id)
        if claim.support == Support.BACKGROUND:
            row.mark("background_claims", claim.claim_id, card)
            return
        row.mark("traceable_facts", claim.claim_id, card, "fact")
        row.mark("fact_documents", claim.document_id, card)
        if card == _UNKNOWN:
            row.mark("unattributed_facts", claim.claim_id, card)
        if _cited(claim, score, opportunity):
            row.mark("cited_facts", claim.claim_id, card, "cited")
            row.mark("cited_documents", claim.document_id, card)

    def summarize(self) -> tuple[Counter[str], dict[str, Any], list[dict[str, Any]]]:
        """Merge distinct observations, documents and cards before taking cardinalities."""
        total = _Counts()
        sources: dict[str, _Counts] = defaultdict(_Counts)
        routes = []
        for (card, source), row in sorted(self.rows.items()):
            for action in ("search", "read"):
                tasks = row.ids.get(f"{action}_tasks", set())
                if missing := tasks - self.observed:
                    row.ids[f"{action}_tasks_without_observation"] = missing
            if not (counts := row.summary()):
                continue
            total.merge(row)
            sources[source].merge(row)
            routes.append({"card": card, "source": source, **counts})
        return (
            total.summary(filtered=self.filtered),
            {sid: row.summary() for sid, row in sources.items()},
            routes,
        )


def build_retrieval_funnel(
    run: Run,
    config: Config,
    views: Mapping[str, Any],
    *,
    traceable: Set[str] | None = None,
    read_text: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Build a count-only report from frozen publication inputs.

    Args:
        run: Published batch.
        config: Frozen playbooks and allowed source codes.
        views: Ledger rows supplied to the report.
        traceable: Accepted claim IDs rechecked against archived quotations.
        read_text: Fingerprint-checking local archive reader. Missing text stays unknown.

    Returns:
        Per-opportunity rows in input order and sums over all or parentless opportunities.
        Sparse routes omit zeros. Counts are unique within each opportunity and stage.
        Online outcomes count observations, not requests. One multi-source observation
        can have different outcomes. Documents include local and fixture originals.
        Request sources come from transport, original and fact sources from the document.
    """
    opportunities = {
        opp.opportunity_id: opp
        for opp in views.get("opportunities", ())
        if opp.run_id == run.run_id
    }
    entities = {e.entity_id: e for e in views.get("entities", ()) if e.run_id == run.run_id}
    documents = {
        key: doc
        for key, doc in views.get("documents", {}).items()
        if doc.run_id == run.run_id and key == doc.document_id
    }

    @lru_cache(maxsize=None)
    def verified(doc_id: str) -> bool:
        try:
            return bool(read_text and read_text(doc_id).strip())
        except (StoreError, OSError, KeyError, UnicodeError):
            return False

    grouped: dict[str, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
    for name in ("tasks", "observations", "claims"):
        for value in views.get(name, ()):
            if value.run_id == run.run_id:
                grouped[value.opportunity_id][name].append(value)
    for event in views.get("events", ()):
        if event.get("run_id") == run.run_id:
            grouped[event.get("opportunity_id")]["events"].append(event)
    activity = report_card_activity(
        run,
        config,
        {"claims": (), "observations": (), **views},
        opportunities,
        entities,
        traceable,
        {},
    )
    totals = {scope: Counter(dict.fromkeys(_FIELDS, 0)) for scope in ("all", "primary")}
    by_source = {scope: defaultdict(Counter) for scope in totals}
    details = []
    for index, (key, opp) in enumerate(opportunities.items(), 1):
        rows = grouped[key]
        audit = activity.get(key)
        receipt = audit.receipt if audit else {}
        cards = {
            row["card_id"]: row["first_probe_status"]
            for row in receipt.get("cards", ())
            if re.fullmatch(r"Q[0-9]{2}", row["card_id"])
        }
        funnel = _Funnel(config, cards, rows["tasks"], documents, verified)
        funnel.audit(rows["events"])
        for obs in rows["observations"]:
            funnel.observe(obs)
        for claim in rows["claims"]:
            if (
                claim.entity_id == opp.entity_id
                and claim.status == ClaimStatus.ACCEPTED
                and traceable is not None
                and claim.claim_id in traceable
            ):
                funnel.fact(claim, views.get("scores", {}).get(key), opp)
        counts, sources, routes = funnel.summarize()
        counts.update(
            registered_cards=receipt.get("total", 0),
            attempted_cards=receipt.get("attempted", 0),
            fixture_cards=receipt.get("fixture_attempted", 0),
        )
        primary = not opp.parent_opportunity_id
        details.append(
            {
                "index": index,
                "primary": primary,
                "auditable": bool(audit and audit.auditable),
                "first_probe": cards,
                "totals": {**dict.fromkeys(_FIELDS, 0), **counts},
                "by_card_source": routes,
            }
        )
        for scope in ("all", "primary") if primary else ("all",):
            totals[scope].update(counts)
            for source, values in sources.items():
                by_source[scope][source].update(values)
    return {
        "version": 1,
        **{
            scope: {"totals": dict(counts), "by_source": dict(by_source[scope])}
            for scope, counts in totals.items()
        },
        "opportunities": details,
    }
