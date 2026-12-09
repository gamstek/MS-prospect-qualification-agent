"""Resolve model read requests to originals owned by the current opportunity."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from .. import util
from ..domain import AccessLevel, DocumentVersion, ObservationItem, ToolObservation
from .reading_passages import Passage, document_passages, rank_passages


_LOCAL_LEVELS = {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}


def owned_documents(observations: Sequence[ToolObservation]) -> set[str]:
    return {document_id for observation in observations for document_id in observation.document_ids}


def unseen_passages(document: DocumentVersion, text: str, observations: Sequence[ToolObservation],
                    max_document_chars: int) -> list[Passage]:
    if document.access_level not in _LOCAL_LEVELS or not text:
        return []
    inspected = {value for observation in observations if document.document_id in observation.document_ids
                 for value in (observation.article_reading or {}).get("inspected_passages", ())
                 if isinstance(value, str)}
    return [part for part in document_passages(document.document_id, text, document.identifiers or {},
                                               max_document_chars) if part.passage_id not in inspected]


def select_retained_passages(params: Mapping, document: DocumentVersion, text: str,
                             observations: Sequence[ToolObservation], max_document_chars: int,
                             question: str) -> tuple[str, ...]:
    """Resolve known IDs or a legacy character range to at most two real passages."""
    available = unseen_passages(document, text, observations, max_document_chars)
    if "passage_ids" in params:
        refs = params.get("passage_ids")
        if not isinstance(refs, (list, tuple)) or not all(isinstance(ref, str) for ref in refs):
            return ()
        directory = {part.passage_id for part in available}
        return tuple(dict.fromkeys(ref for ref in refs if ref in directory))[:2]
    bounds = params.get("offset")
    if isinstance(bounds, Mapping):
        bounds = (bounds.get("start"), bounds.get("end"))
    if bounds is None and ("start" in params or "end" in params):
        bounds = (params.get("start"), params.get("end"))
    if bounds is not None:
        if (not isinstance(bounds, (list, tuple)) or len(bounds) != 2
                or any(type(value) is not int for value in bounds)
                or not 0 <= bounds[0] < bounds[1] <= len(text)):
            return ()
        available = [part for part in available if part.start < bounds[1] and bounds[0] < part.end]
    return tuple(part.passage_id for part in rank_passages(available, text, question)[:2])


def observed_candidate(params: Mapping, observations: Sequence[ToolObservation]) -> tuple[
    ToolObservation, ObservationItem,
] | None:
    """Resolve a saved search hit. Explicit IDs take precedence over a legacy URL."""
    observation_id = params.get("observation_id")
    item_id = params.get("item_id")
    supplied_url = params.get("url")
    if bool(observation_id) != bool(item_id):
        return None
    for observation in reversed(observations):
        if not observation.tool.startswith("search_") or not observation.status.usable:
            continue
        if observation_id and observation.observation_id != observation_id:
            continue
        for item in observation.items:
            if not item.url or (item_id and item.item_id != item_id):
                continue
            if supplied_url and util.url_key(item.url) != util.url_key(str(supplied_url)):
                continue
            if item_id or supplied_url:
                return observation, item
    return None
