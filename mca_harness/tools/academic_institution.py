"""Institution lookup clues anchored to originals read for the active opportunity."""

from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING, Mapping, Sequence
from urllib.parse import urlsplit

from .. import util
from ..domain import AccessLevel, DocType, Entity, ObservationItem, QueryTask, ToolObservation
from .academic_identity import author_name_keys, discovery_pinyin_name, indexed_author_rows
from .connectors.academic_portal import campus_root, publisher_matches

if TYPE_CHECKING:
    from ..config import Policy
    from ..store import Store


def recorded_institution_campus(
    observations: Sequence[ToolObservation], institution: str, policy: Policy,
) -> str:
    """Recover a lookup domain from an exact institution resolution in this scope."""
    unit = util.norm_for_match(institution).casefold()
    roots = set()
    for observation in observations:
        params = observation.actual_params
        if observation.tool != "search_papers" or not isinstance(params, Mapping):
            continue
        filters = params.get("filters")
        if (not isinstance(filters, Mapping)
                or util.norm_for_match(filters.get("institution")).casefold() != unit):
            continue
        route = (params.get("discovery_routes") or {}).get("S03") or {}
        resolution = route.get("institution_resolution") or {}
        host = str(resolution.get("proof_domain") or resolution.get("homepage_host") or "")
        if resolution.get("state") == "resolved" and host:
            if root := campus_root(f"https://{host}/", policy):
                roots.add(root)
    return next(iter(roots)) if len(roots) == 1 else ""


def campus_team_basis(
    tasks: Sequence[QueryTask], observations: Sequence[ToolObservation], unit: str, policy: Policy,
) -> tuple[str, str] | None:
    """Bind a new official-site search to the same opportunity's name lookup."""
    if not unit or not (root := recorded_institution_campus(observations, unit, policy)):
        return None
    attempts = {task.task_id for task in tasks if task.card_id == "Q01"
                and task.tool == "search_records"
                and (task.params.get("academic_discovery") or {}).get("kind") != "team_campus"}
    for observation in reversed(observations):
        if observation.task_id in attempts and observation.request_count:
            return root, observation.task_id
    return None


def indexed_team_affiliations(
    observations: Sequence[ToolObservation], entity: Entity,
) -> tuple[str, ...]:
    """Get navigation terms from the target author's own institutional byline."""
    affiliations = []
    for observation in observations:
        for item in observation.items:
            for row in _team_byline(item, entity):
                affiliations.extend(value for value in row.get("affiliations", ())
                                    if isinstance(value, str) and value.strip())
    return tuple(dict.fromkeys(affiliations))[:4]


def indexed_paper_author_matches(item: ObservationItem, entity: Entity) -> bool:
    """Avoid a positive match flag that conflicts with retained byline data."""
    if (item.identifiers or {}).get("author_affiliation_status") != "matched":
        return False
    # Some older providers saved the route but omitted byline rows. The match
    # remains a candidate for original verification on those historic runs.
    return not (item.raw or {}).get("authorships") or len(_team_byline(item, entity)) == 1


def _author_keys(entity: Entity) -> set[str]:
    return {
        key for name in (
            entity.canonical_name,
            *entity.aliases,
            discovery_pinyin_name(entity.canonical_name) or "",
        )
        for key in author_name_keys(name)
    }


def _crossref_rows(
    item: ObservationItem, names: set[str], units: set[str],
) -> tuple[dict, ...]:
    rows = [
        row for row in item.raw.get("authorships") or ()
        if isinstance(row, dict) and author_name_keys(str(row.get("name") or "")) & names
    ]
    if len(rows) != 1 or not any(
        util.norm_for_match(part).casefold() in units
        for line in rows[0].get("institutions") or () if isinstance(line, str)
        for part in re.split(r"[,，;；\n]", line)
    ):
        return ()
    return tuple(rows)


def crossref_byline_lead(
    item: ObservationItem, observation: ToolObservation, entity: Entity,
) -> bool:
    """Use a same-search institutional translation for navigation only.

    Require one full-name author and an entire affiliation component on that
    row. A coauthor's address or a substring of another campus cannot qualify.
    This leaves the Crossref record and its unverified status unchanged.
    """
    params = observation.actual_params
    filters = params.get("filters") or {}
    route = (params.get("discovery_routes") or {}).get("S03") or {}
    resolution = route.get("institution_resolution") or {}
    author = author_name_keys(str(filters.get("author_name") or ""))
    if (
        item.source_id != "S04"
        or item.identifiers.get("author_affiliation_status") != "unverified"
        or filters.get("institution") != entity.primary_unit
        or not author.intersection(_author_keys(entity))
        or resolution.get("state") != "resolved"
        or not re.fullmatch(r"I\d+", str(resolution.get("openalex_id") or ""))
    ):
        return False
    aliases = {
        util.norm_for_match(value).casefold()
        for value in resolution.get("institution_names") or ()
        if isinstance(value, str) and len(value.strip()) >= 6
    }
    return bool(_crossref_rows(item, author, aliases))


def _team_byline(item: ObservationItem, entity: Entity) -> tuple[dict, ...]:
    info = item.identifiers or {}
    primary = util.norm_for_match(entity.primary_unit or "").casefold()
    if (not primary or item.doc_type != DocType.PAPER
            or info.get("author_affiliation_status") != "matched"):
        return ()
    names = _author_keys(entity)
    if item.source_id == "S04" and not info.get("matched_institution"):
        return _crossref_rows(item, names, {primary})
    if util.norm_for_match(info.get("matched_institution")).casefold() != primary:
        return ()
    if (author := info.get("matched_author_name")) and not author_name_keys(author) & names:
        return ()
    units = {util.norm_for_match(unit).casefold()
             for unit in info.get("matched_institution_names", ()) if isinstance(unit, str)}
    return indexed_author_rows(item, names, units | {primary})


def verified_institution_domains(
    store: Store | None,
    run_id: str,
    opportunity_id: str,
    institution: str | None,
    policy: Policy | None,
    *,
    cutoff: str | date | None = None,
) -> dict[str, str]:
    """Find exact official publisher labels with a domain and retained document ID.

    A legacy HTTP original can corroborate the *lookup domain*. This does not
    substitute for collecting the original over HTTPS before scoring the page.
    """
    if not store or not run_id or not opportunity_id or not institution or policy is None:
        return {}
    last_day = util.parse_date(cutoff)
    matches: dict[str, str] = {}
    observations = store.list_observations(run_id, opportunity_id)
    documents = dict.fromkeys(doc_id for obs in observations if obs.tool == "read_document"
                              for doc_id in obs.document_ids)
    for doc_id in documents:
        doc = store.find_document(doc_id)
        if (doc is None or doc.run_id != run_id or doc.source_id not in {"S29", "S33"}
                or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
                or doc.doc_type not in {DocType.NEWS, DocType.OTHER, DocType.PROJECT_RECORD}
                or (doc.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"):
            continue
        published = util.parse_date(doc.publish_date)
        if published and last_day and published > last_day:
            continue
        try:
            parts = urlsplit(doc.url)
            if (parts.scheme not in {"http", "https"} or not parts.hostname
                    or parts.port not in (None, 80 if parts.scheme == "http" else 443)
                    or parts.username or parts.password or not policy.domain_allowed(doc.url)):
                continue
        except ValueError:
            continue
        host = parts.hostname.removeprefix("www.")
        https = parts._replace(scheme="https", netloc=parts.hostname).geturl()
        if (host not in matches and campus_root(https, policy)
                and (original := store.get_document_text(doc.document_id))
                and publisher_matches(institution, doc.title, original, doc.publisher)):
            matches[host] = doc.document_id
    return matches
