"""Source independence for evidence confidence.

Two claims may quote different URLs and still rest on the same original event:
the same announcement mirrored by another outlet, a preprint + journal version +
index record of one paper, or a group-level disclosure repeated in several
filings.  ``thresholds.confidence`` only allows "high" when at least two
*source-formation-independent* public sources cross-support the same business
judgement, so every confidence computation goes through this module.

Deliberately conservative: whenever two documents look like the same original
event (same source family / content fingerprint / version chain / title +
publisher, or two index-like records of one title), they count as **one**
source.  Under-counting independence can lower a confidence but can never
manufacture a "high" confidence from a single original event.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..domain import AccessLevel, DocumentVersion

#: access levels that only reproduce another source's metadata/abstract
_INDEX_LIKE = frozenset({AccessLevel.INDEX.value, AccessLevel.METADATA.value, AccessLevel.ABSTRACT.value})
_MANUAL = AccessLevel.MANUAL_TRANSCRIPTION.value
_MIN_TITLE_CHARS = 8


# --------------------------------------------------------------------------- #
# small helpers (claims/documents may be dataclasses or plain mappings)
# --------------------------------------------------------------------------- #
def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    try:
        return list(value)
    except TypeError:
        return [value]


def _norm(value: Any) -> str:
    return util.norm_for_match(str(value or "")).lower()


def _title(doc: DocumentVersion) -> str:
    # whitespace/punctuation-insensitive so line-wrapped mirrors still match
    return util.norm_for_match(str(_attr(doc, "title", "") or "")).lower()


def _publisher(doc: DocumentVersion) -> str:
    return util.norm_text(str(_attr(doc, "publisher", "") or "")).lower()


def _access(doc: DocumentVersion) -> str:
    return str(_value(_attr(doc, "access_level", "")) or "")


def _document_id(doc: DocumentVersion) -> str:
    return str(_attr(doc, "document_id", "") or "")


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def source_family_key(doc: DocumentVersion) -> str:
    """Stable key for the original disclosure family of a document.

    ``source_family`` is authored by the connector when known (e.g.
    ``btbu:facility-center:xrd``); otherwise the key is derived from the
    publishing source + host so that mirrors on the same host still collapse.
    """
    if doc is None:
        return ""
    family = _norm(_attr(doc, "source_family", ""))
    if family:
        return f"family:{family}"
    source_id = str(_attr(doc, "source_id", "") or "")
    host = util.domain_of(str(_attr(doc, "url", "") or ""))
    if source_id or host:
        return f"source:{source_id}:{host}"
    doc_id = _document_id(doc)
    return f"doc:{doc_id}" if doc_id else ""


def _version_linked(a: DocumentVersion, b: DocumentVersion) -> bool:
    """One document is a version/derivative of the other (preprint/index chain)."""
    aid, bid = _document_id(a), _document_id(b)
    if not aid or not bid:
        return False
    for left, right in ((a, b), (b, a)):
        related = {str(x) for x in _as_list(_attr(left, "related_document_ids", ()))}
        if _document_id(right) in related:
            return True
        parent = str(_attr(left, "parent_document_id", "") or "")
        if parent and parent == _document_id(right):
            return True
    return False


def same_event(a: DocumentVersion, b: DocumentVersion) -> bool:
    """True when two document versions carry the same original event.

    Rules (conservative): same document id, same non-empty content fingerprint,
    same normalised source family, same normalised URL, version/derivative link,
    or a same title whose publisher matches (mirror/reprint) -- or two
    index-like records of one title (preprint + index + abstract of one work).
    """
    if a is None or b is None:
        return False
    if _document_id(a) and _document_id(a) == _document_id(b):
        return True
    fp_a = str(_attr(a, "content_fingerprint", "") or "")
    fp_b = str(_attr(b, "content_fingerprint", "") or "")
    if fp_a and fp_a == fp_b:
        return True
    if _version_linked(a, b):
        return True
    url_a = str(_attr(a, "url", "") or "")
    url_b = str(_attr(b, "url", "") or "")
    if url_a and url_b and util.url_key(url_a) == util.url_key(url_b):
        return True
    fam_a, fam_b = _norm(_attr(a, "source_family", "")), _norm(_attr(b, "source_family", ""))
    if fam_a and fam_a == fam_b:
        return True
    title_a, title_b = _title(a), _title(b)
    if title_a and title_a == title_b and len(title_a) >= _MIN_TITLE_CHARS:
        if _publisher(a) and _publisher(a) == _publisher(b):
            return True
        if _access(a) in _INDEX_LIKE or _access(b) in _INDEX_LIKE:
            # same title carried by an index/metadata/abstract record: one work
            return True
    return False


def _cluster_documents(documents: Sequence[DocumentVersion]) -> list[list[DocumentVersion]]:
    """Union-find clustering over "same original event"."""
    nodes = [doc for doc in documents if doc is not None]
    parent = list(range(len(nodes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    for i in range(len(nodes)):
        for j in range(i + 1, len(nodes)):
            if same_event(nodes[i], nodes[j]):
                union(i, j)
    groups: dict[int, list[DocumentVersion]] = {}
    for i, doc in enumerate(nodes):
        groups.setdefault(find(i), []).append(doc)
    return [groups[k] for k in sorted(groups, key=lambda k: min(_document_id(d) for d in groups[k]))]


def _accepted(claim: Any) -> bool:
    status = _value(_attr(claim, "status", "accepted"))
    return status in (None, "", "accepted")


def _claim_documents(claims: Iterable[Any], documents: Mapping[str, DocumentVersion]) -> list[DocumentVersion]:
    docs: list[DocumentVersion] = []
    seen: set[str] = set()
    documents = documents or {}
    for claim in claims or ():
        if not _accepted(claim):
            continue
        doc_id = str(_attr(claim, "document_id", "") or "")
        if not doc_id or doc_id in seen:
            continue
        seen.add(doc_id)
        doc = documents.get(doc_id) if isinstance(documents, Mapping) else None
        if doc is not None:
            docs.append(doc)
    return docs


def independent_source_count(claims: Iterable[Any], documents: Mapping[str, DocumentVersion]) -> int:
    """Number of independent original events behind ``claims``.

    ``manual_transcription`` documents never count towards the two independent
    sources required by "high" confidence (they may still be the one reliable
    source used by "medium").
    """
    docs = _claim_documents(claims, documents)
    if not docs:
        return 0
    count = 0
    for cluster in _cluster_documents(docs):
        if any(_access(doc) != _MANUAL for doc in cluster):
            count += 1
    return count


def distinct_source_families(claims: Iterable[Any], documents: Mapping[str, DocumentVersion]) -> int:
    """Number of distinct source families behind the accepted claims."""
    keys: set[str] = set()
    documents = documents or {}
    for claim in claims or ():
        if not _accepted(claim):
            continue
        doc_id = str(_attr(claim, "document_id", "") or "")
        doc = documents.get(doc_id) if isinstance(documents, Mapping) else None
        key = source_family_key(doc) if doc is not None else ""
        if not key:
            key = str(_attr(claim, "evidence_independence_key", "") or "")
        if key:
            keys.add(key)
    return len(keys)


def manual_transcription_only(claims: Iterable[Any], documents: Mapping[str, DocumentVersion]) -> bool:
    """True when every accepted claim rests on manual transcription only."""
    docs = _claim_documents(claims, documents)
    return bool(docs) and all(_access(doc) == _MANUAL for doc in docs)


def share_same_source(claims: Iterable[Any], documents: Mapping[str, DocumentVersion]) -> bool:
    """True when at least two claims fall back to the same original event."""
    docs = _claim_documents(claims, documents)
    if len(docs) < 2:
        return False
    clusters = _cluster_documents(docs)
    return any(len(cluster) > 1 for cluster in clusters)


__all__ = [
    "distinct_source_families",
    "independent_source_count",
    "manual_transcription_only",
    "same_event",
    "share_same_source",
    "source_family_key",
]
