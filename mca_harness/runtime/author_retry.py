"""Choose one different Q02 author query after an empty discovery result."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Sequence

from .. import util
from ..domain import Entity, ObsStatus, QueryTask, ToolObservation, Track
from ..tools.academic_identity import author_name_keys, discovery_pinyin_name


@dataclass(frozen=True)
class AuthorRetry:
    author_name: str
    origin_document_id: str
    method: str
    retry_of: str


def choose_author_retry(entity: Entity, tasks: Sequence[QueryTask], observations: Sequence[ToolObservation],
                        confirmed_aliases: Iterable[tuple[str, str]] = (), *,
                        attempts_max: int = 2) -> AuthorRetry | None:
    """Prefer a literal institutional spelling. A derived spelling only changes discovery."""
    if entity.track is not Track.ACADEMIC or not entity.primary_unit or not util.has_cjk(entity.canonical_name):
        return None
    searches = [task for task in tasks if task.run_id == entity.run_id
                and task.card_id == "Q02" and task.tool == "search_papers"
                and not task.params.get("academic_discovery")]
    if not searches or len(searches) >= attempts_max or any(task.params.get("author_retry") for task in searches):
        return None

    by_task = {task.task_id: task for task in searches}
    results = [obs for obs in observations if obs.run_id == entity.run_id and obs.task_id in by_task]
    if ({obs.task_id for obs in results} != set(by_task)
            or any(obs.items or obs.document_ids for obs in results)):
        return None
    last = results[-1]
    if last.status not in (ObsStatus.EMPTY, ObsStatus.UNKNOWN_EMPTY) or last.request_count <= 0:
        return None
    task = by_task[last.task_id]
    author = ((last.actual_params.get("filters") or {}).get("author_name")
              or (task.params.get("filters") or {}).get("author_name"))
    query = str(last.actual_params.get("query") or task.params.get("query") or "")
    if author:
        if util.norm_for_match(str(author)) != util.norm_for_match(entity.canonical_name):
            return None
    elif util.norm_for_match(entity.canonical_name) not in util.norm_for_match(query):
        return None

    aliases = [(name.strip(), doc_id) for name, doc_id in confirmed_aliases
               if doc_id and re.fullmatch(r"[A-Za-z][A-Za-z .’'\-]* [A-Za-z][A-Za-z.’'\-]*", name.strip())]
    if aliases:
        name, document_id = aliases[0]
        if all(author_name_keys(name) & author_name_keys(other) for other, _ in aliases[1:]):
            return AuthorRetry(name, document_id, "official_alias", task.task_id)
    if name := discovery_pinyin_name(entity.canonical_name):
        return AuthorRetry(name, "", "pinyin_hint", task.task_id)
    return None
