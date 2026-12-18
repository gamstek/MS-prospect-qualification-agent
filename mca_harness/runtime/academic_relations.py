"""Opportunity-scoped paper discovery from attributable bibliographic relationships."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from .. import util
from ..academic_papers import paper_recovery_priority
from ..config import Config
from ..domain import (
    DocType,
    Entity,
    ObservationItem,
    Opportunity,
    QueryTask,
    Run,
    ToolObservation,
    Track,
)
from ..tools.academic_identity import author_name_keys, discovery_pinyin_name
from ..tools.academic_institution import indexed_paper_author_matches
from ..tools.connectors.open_paper_methods import normal_doi, scholarly_title_key

RELATION_CANDIDATES = "relationship_candidates"
RELATION_ATTEMPTS = 1
_MAX_CANDIDATES = 4
_INDEXES = {"S03": "openalex", "S04": "crossref", "S31": "paper_mcp", "S32": "paper_mcp"}
RelationshipState = Literal["matched", "unverified", "collaboration_lead", "conflict"]


def _keys(*names: str) -> set[str]:
    return {key for name in names for key in author_name_keys(name)}


def _row_names(row: Mapping) -> set[str]:
    return _keys(str(row.get("name") or ""))


def _units(labels: Sequence[str]) -> set[str]:
    return {
        util.norm_for_match(part).casefold()
        for label in labels
        if isinstance(label, str)
        for part in re.split(r"[,，;；\n]", label)
        if part.strip()
    }


def _author_ids(row: Mapping) -> dict[str, str]:
    identifiers = {}
    for field, prefix, pattern in (
        ("orcid", "https://orcid.org/", r"\d{4}-\d{4}-\d{4}-\d{3}[0-9X]"),
        ("openalex_author_id", "https://openalex.org/", r"A\d+"),
    ):
        value = str(row.get(field) or "").strip()
        value = value.removeprefix(prefix).upper()
        if re.fullmatch(pattern, value, re.ASCII):
            identifiers[field] = value
    return identifiers


def _rows(item: ObservationItem) -> tuple[Mapping, ...]:
    return tuple(
        row for row in ((item.raw or {}).get("authorships") or ())[:50] if isinstance(row, Mapping)
    )


def retain_relationship_candidate(
    route: dict,
    item: ObservationItem,
    author: str,
) -> None:
    """Save a bounded navigation record in source audit instead of the normal hit list."""
    rows = _rows(item)
    names = _keys(author, discovery_pinyin_name(author) or "")
    if (
        item.doc_type != DocType.PAPER
        or item.raw.get("is_retracted") is True
        or not normal_doi(item.identifiers.get("doi"))
        or not any(_row_names(row) & names for row in rows)
        or not paper_recovery_priority(item)
    ):
        return
    candidates = route.setdefault(RELATION_CANDIDATES, [])
    if len(candidates) >= _MAX_CANDIDATES:
        return
    candidates.append(
        ObservationItem(
            item_id=item.item_id,
            title=util.public_event_text(item.title, 241),
            source_id=item.source_id,
            publish_date=item.publish_date,
            doc_type=DocType.PAPER,
            snippet=util.public_event_text(item.snippet, 320),
            rank=item.rank,
            identifiers={
                "doi": normal_doi(item.identifiers.get("doi")),
                "type": util.public_event_text(item.identifiers.get("type"), 40),
                "author_affiliation_status": "unverified",
            },
            raw={"authorships": [dict(row) for row in rows]},
        ).to_dict()
    )


@dataclass(frozen=True)
class _Hit:
    observation: ToolObservation
    item: ObservationItem

    @property
    def doi(self) -> str:
        return normal_doi(self.item.identifiers.get("doi"))


@dataclass(frozen=True)
class _Anchor:
    hit: _Hit
    byline: Mapping


@dataclass(frozen=True)
class AcademicRelationship:
    """Identity disposition for a paper, with optional provenance for discovery."""

    state: RelationshipState
    basis: str = ""
    anchor_doi: str = ""
    anchor_item_id: str = ""
    anchor_observation_id: str = ""
    shared_ids: tuple[str, ...] = ()
    target_byline_position: int | None = None
    anchor_byline_position: int | None = None


@dataclass(frozen=True)
class AcademicRelationRoute:
    """A bounded DOI/title handoff carrying enough provenance for original verification."""

    item: ObservationItem
    observation_id: str
    task_id: str
    relationship: AcademicRelationship


def _candidate_rows(item: ObservationItem, names: set[str]) -> tuple[Mapping, ...]:
    return tuple(row for row in _rows(item) if _row_names(row) & names)


def _byline_units(row: Mapping) -> set[str]:
    return _units((*(row.get("institutions") or ()), *(row.get("affiliations") or ())))


def _institution_names(item: ObservationItem, entity: Entity) -> set[str]:
    primary = entity.primary_unit or ""
    matched = str(item.identifiers.get("matched_institution") or "")
    if util.norm_for_match(matched).casefold() != util.norm_for_match(primary).casefold():
        return _units((primary,))
    return _units((primary, *item.identifiers.get("matched_institution_names", ())))


def _coauthor_ids(item: ObservationItem, byline: Mapping, names: set[str]) -> set[str]:
    target_ids = _author_ids(byline)
    return {
        f"{kind}:{value}"
        for row in _rows(item)
        if row is not byline and not (_row_names(row) & names)
        for kind, value in _author_ids(row).items()
        if value != target_ids.get(kind)
    }


def _relationship(
    hit: _Hit,
    names: set[str],
    units: set[str],
    anchors: Sequence[_Anchor],
) -> AcademicRelationship:
    rows = _candidate_rows(hit.item, names)
    if len(rows) != 1:
        return AcademicRelationship("conflict", "ambiguous_byline" if rows else "different_author")
    row = rows[0]
    ids = _author_ids(row)
    prior_ids = {
        kind: {value for anchor in anchors if (value := _author_ids(anchor.byline).get(kind))}
        for kind in ids
    }
    if any(values and values != {ids[kind]} for kind, values in prior_ids.items()):
        return AcademicRelationship("conflict", "conflicting_author_ids")
    if (
        _byline_units(row) & units
        and hit.item.identifiers.get("author_affiliation_status") == "matched"
    ):
        return AcademicRelationship("matched", "same_byline_and_institution")
    affiliations = _byline_units(row)
    if not affiliations or affiliations & units:
        return AcademicRelationship("unverified", "affiliation_unresolved")
    for anchor in anchors:
        if anchor.hit.doi == hit.doi:
            continue
        shared = {
            f"{kind}:{value}"
            for kind, value in _author_ids(anchor.byline).items()
            if ids.get(kind) == value
        }
        basis = "persistent_author_id"
        if not shared and _row_names(row) & _row_names(anchor.byline):
            shared = _coauthor_ids(hit.item, row, names) & _coauthor_ids(
                anchor.hit.item, anchor.byline, names
            )
            basis = "repeated_coauthor_id"
        if shared:
            return AcademicRelationship(
                "collaboration_lead",
                basis,
                anchor.hit.doi,
                anchor.hit.item.item_id,
                anchor.hit.observation.observation_id,
                tuple(sorted(shared)),
                row.get("byline_position"),
                anchor.byline.get("byline_position"),
            )
    return AcademicRelationship("unverified", "same_name_without_relationship")


def _index_hits(
    run: Run,
    opportunity: Opportunity,
    entity: Entity,
    config: Config,
    tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation],
) -> tuple[_Hit, ...]:
    card = config.cards.get("Q02")
    cutoff = util.parse_date(run.cutoff_date)
    if (
        not cutoff
        or not card
        or not entity.primary_unit
        or opportunity.track is not Track.ACADEMIC
        or entity.track is not Track.ACADEMIC
        or opportunity.opportunity_type != "research_task"
        or opportunity.parent_opportunity_id
        or opportunity.project_ref
        or opportunity.lot_ref
        or opportunity.entity_id != entity.entity_id
        or opportunity.run_id != run.run_id
        or entity.run_id != run.run_id
        or not config.policy.permitted("public_search")
        or "search_papers" not in config.policy.tool_allowlist
        or util.norm_for_match(opportunity.execution_unit).casefold()
        != util.norm_for_match(entity.primary_unit).casefold()
    ):
        return ()
    owned = {
        task.task_id: task
        for task in tasks
        if task.run_id == run.run_id
        and task.opportunity_id == opportunity.opportunity_id
        and task.card_id == "Q02"
        and task.tool == "search_papers"
    }
    names = _keys(
        entity.canonical_name, *entity.aliases, discovery_pinyin_name(entity.canonical_name) or ""
    )
    hits = []
    for obs in observations:
        task = owned.get(obs.task_id)
        params = obs.actual_params
        filters = params.get("filters") or {}
        if (
            not task
            or obs.run_id != run.run_id
            or obs.opportunity_id != opportunity.opportunity_id
            or obs.tool != task.tool
            or obs.status.value not in {"ok", "partial", "empty"}
            or obs.request_count <= 0
            or params.get("fixture_requests")
            or not (_keys(str(filters.get("author_name") or "")) & names)
            or _units((str(filters.get("institution") or ""),)) != _units((entity.primary_unit,))
        ):
            continue
        for source_id in task.sources:
            source = config.sources.get(source_id)
            status = obs.per_source.get(source_id, {})
            if (
                not source
                or source_id not in _INDEXES
                or source_id not in card.source_ids
                or source.connector != _INDEXES[source_id]
                or not config.policy.domain_allowed(source.url)
                or status.get("limited")
                or status.get("status") not in {"ok", "empty"}
            ):
                continue
            route = (params.get("discovery_routes") or {}).get(source_id) or {}
            candidates = [
                ObservationItem.from_dict(row)
                for row in route.get(RELATION_CANDIDATES, ())[:_MAX_CANDIDATES]
                if isinstance(row, Mapping) and row.get("item_id") and row.get("title")
            ]
            hits.extend(
                _Hit(obs, item)
                for item in (*obs.items, *candidates)
                if item.source_id == source_id
                and item.doc_type == DocType.PAPER
                and item.item_id
                and normal_doi(item.identifiers.get("doi"))
                and item.raw.get("is_retracted") is not True
                and util.in_window(
                    util.parse_date(item.publish_date),
                    cutoff,
                    config.thresholds.default_window_months,
                )
            )
    return tuple(hits)


def academic_relation_routes(
    run: Run,
    opportunity: Opportunity,
    entity: Entity,
    config: Config,
    tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation],
    *,
    excluded_dois: frozenset[str] = frozenset(),
    excluded_titles: frozenset[str] = frozenset(),
    limit: int = RELATION_ATTEMPTS,
) -> tuple[AcademicRelationRoute, ...]:
    """Return at most one cross-institution DOI lead from this opportunity's Q02 receipts.

    The route carries the candidate and its anchor. Callers authorize and budget
    any request through their existing entry point. A route supplies no attribution
    or evidence of experimental work.
    """
    if limit <= 0:
        return ()
    hits = _index_hits(run, opportunity, entity, config, tasks, observations)
    names = _keys(
        entity.canonical_name, *entity.aliases, discovery_pinyin_name(entity.canonical_name) or ""
    )
    anchors = []
    units = _units((entity.primary_unit or "",))
    matched_dois = set()
    for hit in hits:
        if not indexed_paper_author_matches(hit.item, entity):
            continue
        matched_dois.add(hit.doi)
        if paper_recovery_priority(hit.item) >= 2:
            return ()
        rows = _candidate_rows(hit.item, names)
        aliases = _institution_names(hit.item, entity)
        if len(rows) == 1 and _byline_units(rows[0]) & aliases:
            anchors.append(_Anchor(hit, rows[0]))
            units.update(aliases)
    if not anchors:
        return ()
    anchor_ids = [_author_ids(anchor.byline) for anchor in anchors]
    if any(
        len({identifiers[kind] for identifiers in anchor_ids if kind in identifiers}) > 1
        for kind in {"orcid", "openalex_author_id"}
    ):
        return ()
    ranked = sorted(hits, key=lambda hit: -paper_recovery_priority(hit.item))
    qualified = []
    conflicts = set()
    for hit in ranked:
        if hit.doi in excluded_dois or hit.doi in matched_dois:
            continue
        relationship = _relationship(hit, names, units, anchors)
        if relationship.state == "conflict":
            conflicts.add(hit.doi)
        title = util.norm_text(hit.item.title)
        title_key = scholarly_title_key(title)
        if (
            relationship.state == "collaboration_lead"
            and paper_recovery_priority(hit.item)
            and 24 <= len(title) <= 240
            and '"' not in title
            and title_key
            and title_key not in excluded_titles
        ):
            qualified.append(
                AcademicRelationRoute(
                    hit.item,
                    hit.observation.observation_id,
                    hit.observation.task_id,
                    relationship,
                )
            )
    return tuple(
        route
        for route in qualified
        if normal_doi(route.item.identifiers.get("doi")) not in conflicts
    )[: min(limit, RELATION_ATTEMPTS)]
