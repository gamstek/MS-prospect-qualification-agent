"""Recover missing Q02 methods from a separately indexed open article."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from .. import util
from ..academic_papers import paper_recovery_priority, paper_task_priority
from ..config import Config
from ..domain import (
    RC,
    AccessLevel,
    DocType,
    DocumentVersion,
    Entity,
    ObservationItem,
    ObsStatus,
    Opportunity,
    QueryTask,
    Run,
    ToolObservation,
    Track,
)
from ..tools.academic_institution import crossref_byline_lead, indexed_paper_author_matches
from ..tools.connectors.open_paper_methods import (
    BASE_URL,
    normal_doi,
    normal_pmcid,
    scholarly_title_key,
)
from ..tools.connectors.publisher_papers import publisher_route
from .academic_relations import academic_relation_routes

ARCHIVE_KIND = "paper_archive_title"


def archive_followups(
    run: Run,
    opportunity: Opportunity,
    entity: Entity,
    config: Config,
    tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation],
    documents: Mapping[str, DocumentVersion],
) -> Iterator[tuple[str, str, str, str, dict[str, Any], dict[str, Any]]]:
    """Offer a single exact-title archive lookup per unresolved DOI.

    Args:
        run: Batch with the frozen publication cutoff.
        opportunity: Academic opportunity owning both index and publisher observations.
        entity: Scholar whose name and unit must agree with the index.
        config: Registered cards, sources, policy and publication window.
        tasks: Opportunity tasks including pending reads and prior searches.
        observations: Opportunity observations in ledger order.
        documents: Batch documents, considered only through owned observations.

    Yields:
        Existing Q02 search specifications. Passing a DOI as a search filter would
        route back to the publisher, so retain it as a mandatory read constraint.
    """
    card = config.cards.get("Q02")
    cutoff = util.parse_date(run.cutoff_date)
    if (
        opportunity.track is not Track.ACADEMIC
        or opportunity.opportunity_type != "research_task"
        or opportunity.project_ref
        or opportunity.lot_ref
        or opportunity.entity_id != entity.entity_id
        or opportunity.run_id != run.run_id
        or entity.run_id != run.run_id
        or not entity.primary_unit
        or not cutoff
        or not card
        or "S39" not in card.source_ids
        or "S39" not in config.sources
        or not config.policy.permitted("public_search")
        or config.sources["S39"].connector != "open_paper_methods"
        or not {"search_papers", "read_document"}.issubset(config.policy.tool_allowlist)
        or not config.policy.domain_allowed(BASE_URL)
    ):
        return
    owned = {
        task.task_id: task
        for task in tasks
        if task.run_id == run.run_id and task.opportunity_id == opportunity.opportunity_id
    }
    publishers = {
        task.task_id: task
        for task in owned.values()
        if task.tool == "read_document"
        and task.sources == ("S39",)
        and (proof := task.params.get("evidence_followup") or {}).get("kind") == "paper_methods"
        and proof.get("matched_paper_index")
        and proof.get("card_id") == "Q02"
    }
    history = [
        obs
        for obs in observations
        if obs.task_id in owned
        and obs.run_id == run.run_id
        and obs.opportunity_id == opportunity.opportunity_id
    ]
    resolved = {
        normal_doi((doc.identifiers or {}).get("doi") or doc.url)
        for obs in observations
        if obs.run_id == run.run_id and obs.opportunity_id == opportunity.opportunity_id
        for ref in obs.document_ids
        if (doc := documents.get(ref))
        and doc.doc_type == DocType.PAPER
        and doc.access_level
        in {
            AccessLevel.ARTICLE_TEXT,
            AccessLevel.FULL_TEXT,
            AccessLevel.MANUAL_TRANSCRIPTION,
        }
    }
    attempted_titles = {
        scholarly_title_key((task.params.get("filters") or {}).get("paper_title", ""))
        for task in owned.values()
        if "S39" in task.sources
    }
    hits = [
        (obs, item)
        for obs in history
        if obs.tool == "search_papers"
        and obs.status.usable
        and obs.request_count > 0
        and not obs.actual_params.get("fixture_requests")
        and (search := owned[obs.task_id]).card_id == "Q02"
        and search.tool == obs.tool
        for item in obs.items
        if item.source_id in {"S03", "S04", "S31", "S32"}
        and item.source_id in search.sources
        and item.source_id in card.source_ids
        and item.source_id in config.sources
        and item.doc_type == DocType.PAPER
        and item.item_id
    ]
    indexed = {
        item.item_id: item for _, item in hits if indexed_paper_author_matches(item, entity)
    }
    ordinary_archive_offered = False
    for obs in reversed(history):
        task = publishers.get(obs.task_id)
        if (
            not task
            or obs.tool != task.tool
            or obs.request_count <= 0
            or obs.actual_params.get("fixture_requests")
            or obs.per_source.get("S39", {}).get("limited")
            or obs.per_source.get("S39", {}).get("status") != obs.status.value
        ):
            continue
        proof = task.params["evidence_followup"]
        item = indexed.get(proof.get("origin_document_id"))
        doi = normal_doi(task.params.get("document_ref"))
        url = publisher_route(doi)
        if (
            not item
            or not url
            or doi in resolved
            or doi != normal_doi(proof.get("identifier"))
            or doi != normal_doi(item.identifiers.get("doi"))
            or doi != normal_doi(obs.actual_params.get("document_ref"))
            or task.params.get("url") != url
            or obs.actual_params.get("url") != url
            or not util.in_window(
                util.parse_date(item.publish_date), cutoff, config.thresholds.default_window_months
            )
            or not paper_recovery_priority(item)
        ):
            continue
        title = util.norm_text(item.title)
        key = scholarly_title_key(title)
        if not 24 <= len(title) <= 240 or not key or key in attempted_titles or '"' in title:
            continue
        origin = item.item_id
        if obs.status is ObsStatus.OK and len(obs.document_ids) == 1:
            doc = documents.get(obs.document_ids[0])
            if (
                not doc
                or doc.run_id != run.run_id
                or doc.source_id != "S39"
                or doc.doc_type != DocType.PAPER
                or doc.access_level is not AccessLevel.ABSTRACT
                or normal_doi(doc.identifiers.get("doi")) != doi
                or scholarly_title_key(doc.title) != key
                or (
                    doc.publish_date
                    and (
                        doc.publish_date > run.cutoff_date
                        or doc.publish_date[:4] != item.publish_date[:4]
                    )
                )
            ):
                continue
            origin = doc.document_id
        elif not (
            obs.status is ObsStatus.UNKNOWN_EMPTY
            and not obs.document_ids
            and obs.stop_reason == "PUBLISHER_PAPER_UNAVAILABLE"
        ):
            continue
        if any(
            "S39" in other.sources
            and other.task_id != task.task_id
            and not other.params.get("historical_paper")
            and doi
            in {
                normal_doi(other.params.get("document_ref")),
                normal_doi((other.params.get("filters") or {}).get("doi")),
                normal_doi((other.params.get("evidence_followup") or {}).get("identifier")),
            }
            for other in owned.values()
        ):
            continue
        resolved.add(doi)
        attempted_titles.add(key)
        ordinary_archive_offered = True
        provenance = {
            "kind": ARCHIVE_KIND,
            "origin_document_id": origin,
            "identifier": doi,
            "alternate_of": task.task_id,
            "origin_item_id": item.item_id,
            "year": item.publish_date[:4],
            "target_dimensions": ("direction", "integration"),
        }
        yield (
            "Q02",
            "S39",
            "按原题名查开放档案，核对同 DOI 的实验方法",
            title,
            provenance,
            {
                "filters": {"paper_title": title},
            },
        )

    # The publisher stage only sees matched records with a registered DOI route.
    # A translated Crossref byline can justify inspecting the original, never a
    # change to identity status. Do not use this path after any S39 attempt.
    attempted = {
        doi
        for task in owned.values()
        if "S39" in task.sources
        for value in (
            task.params.get("document_ref"),
            (task.params.get("filters") or {}).get("doi"),
            (task.params.get("filters") or {}).get("alternative_doi"),
            (task.params.get("evidence_followup") or {}).get("identifier"),
        )
        if (doi := normal_doi(value))
    }
    matched_dois = {normal_doi(item.identifiers.get("doi")) for item in indexed.values()}
    ranked = [(paper_recovery_priority(item), obs, item) for obs, item in hits]
    for priority, obs, item in sorted(ranked, key=lambda hit: -hit[0]):
        doi = normal_doi(item.identifiers.get("doi"))
        title = util.norm_text(item.title)
        key = scholarly_title_key(title)
        if (
            not doi
            or doi in resolved
            or doi in attempted
            or not 24 <= len(title) <= 240
            or not key
            or key in attempted_titles
            or '"' in title
            or not util.in_window(
                util.parse_date(item.publish_date), cutoff, config.thresholds.default_window_months
            )
            or not priority
            or obs.per_source.get(item.source_id, {}).get("limited")
            or obs.per_source.get(item.source_id, {}).get("status") != ObsStatus.OK.value
        ):
            continue
        if (
            item.source_id == "S04"
            and item.identifiers.get("author_affiliation_status") == "unverified"
        ):
            if (
                doi in matched_dois
                or "S03" not in owned[obs.task_id].sources
                or "S03" not in card.source_ids
                or "S03" not in config.sources
                or config.sources["S03"].connector != "openalex"
                or config.sources["S04"].connector != "crossref"
                or obs.per_source.get("S03", {}).get("limited")
                or obs.per_source.get("S03", {}).get("status") not in {"ok", "empty"}
                or not crossref_byline_lead(item, obs, entity)
            ):
                continue
            basis = "translated_affiliation"
        elif (
            item.source_id in {"S03", "S04"}
            and not publisher_route(doi)
            and not paper_task_priority(item)
            and not normal_pmcid(item.identifiers.get("pmcid"))
            and (item.raw or {}).get("authorships")
            and indexed_paper_author_matches(item, entity)
        ):
            basis = "indexed_affiliation"
        else:
            continue
        yield (
            "Q02",
            "S39",
            "按题名和 DOI 核对同篇原文的署名单位、作者分工与实验执行方",
            title,
            {
                "kind": ARCHIVE_KIND,
                "origin_document_id": item.item_id,
                "origin_item_id": item.item_id,
                "origin_task_id": obs.task_id,
                "identifier": doi,
                "byline_basis": basis,
                "year": item.publish_date[:4],
                "target_dimensions": ("direction", "integration"),
            },
            {"filters": {"paper_title": title}},
        )
        return

    if ordinary_archive_offered or any(
        (task.params.get("evidence_followup") or {}).get("byline_basis") == "collaboration_lead"
        for task in owned.values() if task.tool == "search_papers" and task.sources == ("S39",)
    ):
        return
    for route in academic_relation_routes(
        run, opportunity, entity, config, tasks, observations,
        excluded_dois=frozenset(resolved | attempted | matched_dois),
        excluded_titles=frozenset(attempted_titles),
    ):
        item = route.item
        relation = route.relationship
        title = util.norm_text(item.title)
        yield (
            "Q02",
            "S39",
            "沿合作论文线索回查同 DOI 的原文，核对署名、单位和实验执行方",
            title,
            {
                "kind": ARCHIVE_KIND,
                "origin_document_id": item.item_id,
                "origin_item_id": item.item_id,
                "origin_task_id": route.task_id,
                "origin_observation_id": route.observation_id,
                "identifier": normal_doi(item.identifiers.get("doi")),
                "byline_basis": relation.state,
                "relationship_basis": relation.basis,
                "relationship_anchor_doi": relation.anchor_doi,
                "relationship_anchor_item_id": relation.anchor_item_id,
                "relationship_anchor_observation_id": relation.anchor_observation_id,
                "relationship_shared_ids": relation.shared_ids,
                "target_byline_position": relation.target_byline_position,
                "anchor_byline_position": relation.anchor_byline_position,
                "year": item.publish_date[:4],
                "target_dimensions": ("direction", "integration"),
            },
            {"filters": {"paper_title": title}},
        )


def archive_read_rejection(
    item: ObservationItem,
    observation: ToolObservation,
    tasks: Sequence[QueryTask],
    cutoff: str,
) -> str:
    """Check automatic and planner reads against the same archived search provenance."""
    search = next((task for task in tasks if task.task_id == observation.task_id), None)
    if not search or (search.params.get("evidence_followup") or {}).get("kind") != ARCHIVE_KIND:
        return ""
    proof = search.params["evidence_followup"]
    title = (search.params.get("filters") or {}).get("paper_title", "")
    pmcid = normal_pmcid(item.identifiers.get("pmcid"))
    doi = normal_doi(item.identifiers.get("doi"))
    if not (
        observation.status.usable
        and len(observation.items) == 1
        and item == observation.items[0]
        and search.card_id == "Q02"
        and search.sources == ("S39",)
        and item.source_id == "S39"
        and item.doc_type == DocType.PAPER
        and pmcid
        and item.url == f"{BASE_URL}/{pmcid}/fullTextXML"
        and doi
        and doi == proof.get("identifier")
        and scholarly_title_key(item.title) == scholarly_title_key(title)
        and util.parse_date(item.publish_date)
        and item.publish_date <= cutoff
        and item.publish_date[:4] == proof.get("year")
    ):
        return RC.P_DEPENDENCY_UNMET
    if any(task.tool == "read_document" and task.params.get("url") == item.url for task in tasks):
        return RC.P_DUPLICATE_TASK
    return ""
