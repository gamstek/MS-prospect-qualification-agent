"""Same-opportunity request outcomes used to route optional retrieval."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .. import util
from ..academic_papers import paper_task_priority
from ..config import Config
from ..domain import (
    AccessLevel,
    Claim,
    ClaimStatus,
    DocumentVersion,
    Entity,
    ObservationItem,
    ObsStatus,
    Opportunity,
    QueryTask,
    Run,
    Support,
    ToolObservation,
    Track,
)
from ..evidence.academic_originals import academic_profile_has_subject, university_original_matches
from ..tools.academic_identity import extract_bilingual_author_name
from ..tools.connectors.open_paper_methods import normal_doi, normal_pmcid
from .q_coverage import task_question_card
from .retrieval_relevance import assess_candidate

ALIAS_ROUTE = "official_byline_index"
OUTCOMES = "retrieval_route_outcomes"
LOW_RESULTS = frozenset({"empty", "limited", "unrelated", "weak_attribution"})
_ORIGINALS = frozenset({AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT})
_CURRENT_ROLE = re.compile(
    r"^\s*(?:现任|现为|目前任职于|\d{4}[^，。；]{0,12}至今|currently\b)",
    re.IGNORECASE,
)
_FACULTY_ROLE = re.compile(
    r"(?:教授|研究员|讲师|教师|professor|research fellow|lecturer)", re.IGNORECASE
)


def entry_query(task: QueryTask, observation: ToolObservation, source: str) -> str:
    """Use the connector's query when it reports a source-specific rewrite."""
    params = observation.actual_params
    routes = params.get("discovery_routes") or {}
    return str(
        (routes.get(source) or {}).get("query")
        or (params.get("source_queries") or {}).get(source)
        or params.get("query")
        or task.params.get("query")
        or ""
    )


def query_key(value: str) -> str:
    return util.norm_for_match(value).casefold()


def scoped_evidence(claims: Sequence[Claim], opportunity: Opportunity) -> list[Claim]:
    """Select accepted evidence for this opportunity, including scoped counterevidence."""
    return [
        claim
        for claim in claims
        if claim.run_id == opportunity.run_id
        and claim.opportunity_id == opportunity.opportunity_id
        and claim.entity_id == opportunity.entity_id
        and claim.status is ClaimStatus.ACCEPTED
        and claim.support is not Support.BACKGROUND
    ]


def route_outcomes(
    task: QueryTask,
    observation: ToolObservation,
    sources_sent: Mapping[str, int],
    documents: Sequence[DocumentVersion],
    accepted: Sequence[Claim],
    opportunity: Opportunity,
    entity: Entity,
    config: Config,
    cutoff: str,
) -> list[dict]:
    """Describe each source independently of request reservation and evidence admission."""
    if (
        task.run_id != observation.run_id
        or task.run_id != opportunity.run_id
        or task.opportunity_id != observation.opportunity_id
        or task.opportunity_id != opportunity.opportunity_id
        or task.task_id != observation.task_id
        or task.tool != observation.tool
    ):
        return []
    fixture = bool(observation.actual_params.get("fixture_requests"))
    scoped = scoped_evidence(accepted, opportunity)
    current = util.parse_date(cutoff)
    outcomes = []
    for source in dict.fromkeys((*task.sources, *observation.per_source, *sources_sent)):
        sent = sources_sent.get(source, 0)
        items = [item for item in observation.items if item.source_id == source]
        original_ids = [
            doc.document_id
            for doc in documents
            if doc.source_id == source
            and doc.run_id == task.run_id
            and doc.document_id in observation.document_ids
            and doc.access_level in _ORIGINALS
            and current
            and util.in_window(
                util.parse_date(doc.publish_date), current, config.thresholds.default_window_months
            )
        ]
        own_docs = {
            doc.document_id
            for doc in documents
            if doc.source_id == source
            and doc.run_id == task.run_id
            and doc.document_id in observation.document_ids
        }
        claim_ids = [claim.claim_id for claim in scoped if claim.document_id in own_docs]
        status = observation.per_source.get(source) or {}
        connector = config.sources[source].connector if source in config.sources else ""
        assessments = [
            assess_candidate(
                item, observation, task, opportunity, entity, config.policy, connector=connector
            )
            for item in items
        ]
        unrelated = sum(bool(result and result.verdict == "unrelated") for result in assessments)
        if fixture:
            state = "fixture"
        elif not sent:
            state = "not_sent" if observation.request_count == 0 or sources_sent else "unconfirmed"
        elif claim_ids:
            state = "new_evidence"
        elif original_ids:
            state = "valid_original"
        elif (
            status.get("limited")
            or status.get("status") in {"degraded", "blocked", "partial"}
            or observation.status in {ObsStatus.BLOCKED, ObsStatus.DEGRADED}
            or observation.status is ObsStatus.UNKNOWN_EMPTY
            and not items
        ):
            state = "limited"
        elif (items and unrelated == len(items)) or (
            not items
            and (
                "relevance_filtered=" in str(status.get("error") or "")
                or len(observation.per_source) == 1
                and observation.actual_params.get("relevance_filtered")
            )
        ):
            state = "unrelated"
        elif (
            items
            and not any(
                (result and result.verdict == "strong")
                or _matching_paper_reference(task, item, cutoff, config)
                or (
                    item.identifiers.get("author_affiliation_status") == "matched"
                    and item.raw.get("is_retracted") is not True
                    and current
                    and util.in_window(
                        util.parse_date(item.publish_date),
                        current,
                        config.thresholds.default_window_months,
                    )
                    and paper_task_priority(item) >= 2
                )
                for item, result in zip(items, assessments, strict=True)
            )
            and (any(assessments) or task.tool == "search_papers")
        ):
            state = "weak_attribution"
        elif items or observation.document_ids:
            state = "candidate"
        else:
            state = "empty"
        outcomes.append(
            {
                "source": source,
                "sent": sent,
                "state": state,
                "query_sha256": util.digest_obj(query_key(entry_query(task, observation, source))),
                "candidate_count": len(items),
                "unrelated_count": unrelated,
                "original_ids": original_ids,
                "new_claim_ids": claim_ids,
            }
        )
    return outcomes


def _matching_paper_reference(
    task: QueryTask,
    item: ObservationItem,
    cutoff: str,
    config: Config,
) -> bool:
    """Recognize an in-window exact paper lead while preserving the original's gates."""
    current = util.parse_date(cutoff)
    if (
        item.source_id != "S39"
        or not current
        or not util.in_window(
            util.parse_date(item.publish_date), current, config.thresholds.default_window_months
        )
    ):
        return False
    filters = task.params.get("filters") or {}
    proof = task.params.get("evidence_followup") or {}
    doi = normal_doi(filters.get("doi") or proof.get("identifier"))
    pmcid = normal_pmcid(filters.get("pmcid"))
    return bool(
        (doi and doi == normal_doi(item.identifiers.get("doi")))
        or (pmcid and pmcid == normal_pmcid(item.identifiers.get("pmcid")))
    )


class RouteHistory:
    """Reconstruct consecutive outcomes from persisted observations after a restart."""

    def __init__(
        self,
        opportunity: Opportunity,
        tasks: Sequence[QueryTask],
        observations: Sequence[ToolObservation],
    ) -> None:
        owned = {
            task.task_id: task
            for task in tasks
            if task.run_id == opportunity.run_id
            and task.opportunity_id == opportunity.opportunity_id
        }
        self.rows: dict[tuple[str, str, str], list[tuple[QueryTask, dict]]] = defaultdict(list)
        seen: set[tuple[str, str]] = set()
        for observation in reversed(observations):
            task = owned.get(observation.task_id)
            if (
                task is None
                or task.run_id != observation.run_id
                or task.opportunity_id != observation.opportunity_id
                or task.tool != observation.tool
                or not observation.read_at
            ):
                continue
            parent = owned.get(
                task.params.get("evidence_followup_search_task_id")
                or task.params.get("search_task_id")
                or task.params.get("article_search_task_id")
            )
            card = task_question_card(parent or task) or task.params.get("parent_card_id", "")
            for row in observation.actual_params.get(OUTCOMES, ()):
                source = row["source"]
                pair = task.task_id, source
                if row["sent"] and row["state"] not in {"fixture", "not_sent"} and pair not in seen:
                    self.rows[card, task.tool, source].append((task, row))
                    seen.add(pair)

    def low_counts(self, card: str, tool: str) -> Counter[str]:
        counts: Counter[str] = Counter()
        for (lane_card, lane_tool, source), rows in self.rows.items():
            if (lane_card, lane_tool) != (card, tool):
                continue
            for _, row in rows:
                if row["state"] not in LOW_RESULTS:
                    break
                counts[source] += 1
        return counts

    def suppress_repeat(self, card: str, tool: str, sources: Sequence[str], query: str) -> bool:
        """Suppress repeats only when every proposed lane has a low-yield streak."""
        counts = self.low_counts(card, tool)
        digest = util.digest_obj(query_key(query))
        return bool(
            sources
            and all(
                counts[source] >= 2
                and any(
                    digest
                    in {
                        row["query_sha256"],
                        util.digest_obj(query_key(task.params.get("query") or "")),
                    }
                    for task, row in self.rows[card, tool, source][: counts[source]]
                )
                for source in sources
            )
        )

    def index_miss(self) -> bool:
        """A useful current index candidate takes precedence over changing the byline."""
        counts = self.low_counts("Q02", "search_papers")
        indexes = {"S03", "S04", "S31", "S32"}
        return sum(counts[source] for source in indexes) >= 2 and not any(
            rows[0][1]["state"] in {"candidate", "valid_original", "new_evidence"}
            for (card, tool, source), rows in self.rows.items()
            if card == "Q02" and tool == "search_papers" and source in indexes
        )


@dataclass(frozen=True)
class BylineRoute:
    author: str
    document_id: str
    source: str


def official_byline_route(
    run: Run,
    opportunity: Opportunity,
    entity: Entity,
    config: Config,
    tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation],
    documents: Mapping[str, DocumentVersion],
    get_text: Callable[[str], str],
) -> BylineRoute | None:
    """Build one fresh Crossref author query from an owned current official profile."""
    unit = entity.primary_unit or ""
    cutoff = util.parse_date(run.cutoff_date)
    card = config.cards.get("Q02")
    if (
        opportunity.track is not Track.ACADEMIC
        or entity.track is not Track.ACADEMIC
        or opportunity.opportunity_type != "research_task"
        or opportunity.parent_opportunity_id
        or opportunity.project_ref
        or opportunity.lot_ref
        or not unit
        or not cutoff
        or query_key(unit) != query_key(opportunity.execution_unit)
        or run.run_id != opportunity.run_id
        or run.run_id != entity.run_id
        or entity.entity_id != opportunity.entity_id
        or not card
        or "S04" not in card.source_ids
        or not config.policy.permitted("public_search")
    ):
        return None
    searches = [
        task
        for task in tasks
        if task.tool == "search_papers"
        and task.card_id == "Q02"
        and task.run_id == run.run_id
        and task.opportunity_id == opportunity.opportunity_id
    ]
    if any(
        (task.params.get("evidence_followup") or {}).get("kind") == ALIAS_ROUTE for task in searches
    ):
        return None
    if not RouteHistory(opportunity, searches, observations).index_miss():
        return None
    owned_reads = {
        task.task_id
        for task in tasks
        if task.tool == "read_document"
        and task.run_id == run.run_id
        and task.opportunity_id == opportunity.opportunity_id
    }
    read_ids = {
        doc_id
        for obs in observations
        if obs.tool == "read_document"
        and obs.status.usable
        and obs.run_id == run.run_id
        and obs.opportunity_id == opportunity.opportunity_id
        and obs.task_id in owned_reads
        and obs.read_at
        for doc_id in obs.document_ids
    }
    authors: dict[str, BylineRoute] = {}
    for doc_id in sorted(read_ids):
        doc = documents.get(doc_id)
        if (
            not doc
            or doc.run_id != run.run_id
            or doc.access_level not in _ORIGINALS
            or util.official_cn_domain_rank(doc.url) >= 3
            or not config.policy.domain_allowed(doc.url)
            or not util.in_window(
                util.parse_date(doc.publish_date), cutoff, config.thresholds.default_window_months
            )
        ):
            continue
        text = get_text(doc_id)
        if (
            academic_profile_has_subject(doc, text, entity)
            and university_original_matches(doc, text, entity, config)
            and any(
                (role := _CURRENT_ROLE.match(line))
                and query_key(line[role.end() :]).startswith(query_key(unit))
                and _FACULTY_ROLE.search(line[role.end() :])
                for line in text.splitlines()[:90]
            )
            and (author := extract_bilingual_author_name(text, entity.canonical_name, (unit,)))
        ):
            authors.setdefault(query_key(author), BylineRoute(author, doc_id, "S04"))
    if len(authors) != 1:
        return None
    key, route = next(iter(authors.items()))
    attempts = [
        task.params.get("filters", {}).get("author_name") or task.params.get("query") or ""
        for task in searches
        if route.source in task.sources
    ]
    return route if key not in {query_key(attempt) for attempt in attempts} else None
