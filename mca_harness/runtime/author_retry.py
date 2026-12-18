"""Choose one different Q02 author query when discovery has no useful result."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Mapping, Sequence

from .. import util
from ..academic_papers import paper_abstract, paper_task_priority
from ..domain import DocType, Entity, ObservationItem, ObsStatus, QueryTask, ToolObservation, Track
from ..tools.academic_identity import (
    author_name_keys,
    discovery_pinyin_name,
    discovery_pinyin_variants,
)
from .academic_seeds import academic_material_topics


@dataclass(frozen=True)
class AuthorRetry:
    author_name: str
    origin_document_id: str
    method: str
    retry_of: str


def _usable_paper(item: ObservationItem, topics: set[str]) -> bool:
    """Recognize a useful discovery result without assigning authorship or evidence."""
    if item.doc_type != DocType.PAPER:
        return False
    identifiers = item.identifiers or {}
    if identifiers.get("author_affiliation_status") == "matched":
        return True
    if not (item.url or identifiers.get("doi")):
        return False
    if not topics:
        return paper_task_priority(item) >= 2 and bool(paper_abstract(item))
    text = f"{item.title}\n{paper_abstract(item)}"
    visible_topics = set(academic_material_topics(text))
    normalized = util.norm_for_match(text).casefold()
    return bool(topics & visible_topics) or any(
        util.norm_for_match(topic).casefold() in normalized for topic in topics
    )


def _query_author(
    task: QueryTask, observation: ToolObservation, original_name: str,
) -> str:
    author = ((observation.actual_params.get("filters") or {}).get("author_name")
              or (task.params.get("filters") or {}).get("author_name"))
    if author:
        return str(author).strip()
    query = str(observation.actual_params.get("query") or task.params.get("query") or "")
    return original_name if util.norm_for_match(original_name) in util.norm_for_match(query) else ""


def _institution_resolution(observation: ToolObservation) -> Mapping:
    route = ((observation.actual_params.get("discovery_routes") or {}).get("S03") or {})
    return route.get("institution_resolution") or {}


def _institution_unresolved(observation: ToolObservation) -> bool:
    if _institution_resolution(observation).get("state") == "unresolved":
        return True
    status = observation.per_source.get("S03") or {}
    return observation.stop_reason == "OPENALEX_INSTITUTION_UNRESOLVED" or (
        isinstance(status, Mapping) and "未能唯一解析机构名" in str(status.get("error") or ""))


def choose_institution_retry(
    entity: Entity,
    tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation],
    domain_proofs: Mapping[str, str],
) -> AuthorRetry | None:
    """Restart the author card once when an official same-unit domain becomes available."""
    name = entity.canonical_name
    if not name or entity.track is not Track.ACADEMIC or not entity.primary_unit or not domain_proofs:
        return None
    searches = {task.task_id: task for task in tasks if task.run_id == entity.run_id
                and task.card_id == "Q02" and task.tool == "search_papers"
                and not task.params.get("academic_discovery")}
    if any(task.params.get("author_retry") == "verified_institution" for task in searches.values()):
        return None
    results = [obs for obs in observations
               if obs.run_id == entity.run_id and obs.task_id in searches]
    if not results or {obs.task_id for obs in results} != set(searches):
        return None
    if any(_institution_resolution(obs).get("state") == "resolved" for obs in results):
        return None
    if any((item.identifiers or {}).get("author_affiliation_status") == "matched"
           for obs in results for item in obs.items):
        return None
    failed = [obs for obs in results if _institution_unresolved(obs)]
    if not failed:
        return None
    attempted = {domain for obs in results for domain in
                 (_institution_resolution(obs).get("attempted_domains") or ())}
    if not (new_proofs := sorted(set(domain_proofs) - attempted)):
        return None
    # Preserve an already tried romanized author if institutions failed first. An older
    # run may have spent its second Q02 attempt on the Chinese spelling with the same failure.
    origin = failed[-1]
    author_name = ""
    for obs in reversed(failed):
        tried = _query_author(searches[obs.task_id], obs, name)
        if tried and not util.has_cjk(tried):
            author_name = tried
            origin = obs
            break
    author_name = author_name or discovery_pinyin_name(name) or name
    return AuthorRetry(
        author_name, domain_proofs[new_proofs[0]], "verified_institution", origin.task_id,
    )


def choose_author_retry(
    entity: Entity,
    tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation],
    confirmed_aliases: Iterable[tuple[str, str]] = (),
    *,
    attempts_max: int = 2,
) -> AuthorRetry | None:
    """Select one untried author spelling while retaining the input institution.

    Args:
        entity: Academic target and the institution supplied for its research.
        tasks: Tasks in this opportunity, including pending author searches.
        observations: Responses for the supplied tasks.
        confirmed_aliases: Literal spellings with document IDs from the same institution.
        attempts_max: Existing per-card limit, including the initial search.

    Returns:
        A discovery-only retry, or None when evidence, scope, or budget rules preclude one.
    """
    name = entity.canonical_name
    if entity.track is not Track.ACADEMIC or not entity.primary_unit or not util.has_cjk(name):
        return None
    searches = [task for task in tasks if task.run_id == entity.run_id
                and task.card_id == "Q02" and task.tool == "search_papers"
                and not task.params.get("academic_discovery")]
    if (not searches or len(searches) >= attempts_max
            or any(task.params.get("author_retry") for task in searches)):
        return None

    by_task = {task.task_id: task for task in searches}
    results = [obs for obs in observations
               if obs.run_id == entity.run_id and obs.task_id in by_task]
    if {obs.task_id for obs in results} != set(by_task):
        return None
    last = results[-1]
    if last.request_count <= 0 or _institution_unresolved(last):
        return None
    if last.items:
        if not last.status.usable:
            return None
    elif last.status not in (ObsStatus.EMPTY, ObsStatus.UNKNOWN_EMPTY):
        return None
    topics = set(academic_material_topics(entity.material_direction or ""))
    if any(obs.document_ids or any(_usable_paper(item, topics) for item in obs.items)
           for obs in results):
        return None

    queried_authors = [_query_author(by_task[obs.task_id], obs, name) for obs in results]
    author = queried_authors[-1]
    if not author:
        return None

    aliases = [(alias.strip(), doc_id) for alias, doc_id in confirmed_aliases
               if doc_id and re.fullmatch(r"[A-Za-z][A-Za-z .’'\-]* [A-Za-z][A-Za-z.’'\-]*",
                                          alias.strip())]
    if aliases:
        alias_keys = author_name_keys(aliases[0][0])
        if all(alias_keys & author_name_keys(other) for other, _ in aliases[1:]):
            tried_spellings = {key for queried in queried_authors
                               for key in author_name_keys(queried, fold_hyphens=False)}
            for alias, document_id in aliases:
                literal_keys = author_name_keys(alias, fold_hyphens=False)
                if literal_keys.isdisjoint(tried_spellings):
                    return AuthorRetry(alias, document_id, "official_alias", last.task_id)
            return None

    variants = discovery_pinyin_variants(name)
    if not variants:
        return None
    romanized = variants[0]
    tried_literal = {
        key for queried in queried_authors
        for key in author_name_keys(queried, fold_hyphens=False)
    }
    tried = {key for queried in queried_authors for key in author_name_keys(queried)}
    if author_name_keys(author) & author_name_keys(name):
        if author_name_keys(romanized).isdisjoint(tried):
            return AuthorRetry(romanized, "", "pinyin_hint", last.task_id)
    elif author_name_keys(author) & author_name_keys(romanized):
        if author_name_keys(name).isdisjoint(tried):
            return AuthorRetry(name, "", "input_name", last.task_id)
    for variant in variants[1:]:
        if author_name_keys(variant, fold_hyphens=False).isdisjoint(tried_literal):
            return AuthorRetry(variant, "", "pinyin_variant_hint", last.task_id)
    return None
