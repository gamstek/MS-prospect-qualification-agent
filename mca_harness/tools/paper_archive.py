"""Read checkpointed, same-subject paper originals from local batch archives."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from datetime import timezone
from pathlib import Path
from typing import Iterable

from .. import util
from ..academic_papers import paper_task_priority
from ..domain import AccessLevel, DocType, DocumentVersion, ObsStatus, RunStatus, Track
from ..errors import StoreError
from ..store import Store
from .academic_identity import author_name_keys, discovery_pinyin_name
from .base import ToolDocument
from .connectors.open_paper_methods import normal_doi


_PAPER_METADATA = frozenset({
    "doi", "pmcid", "arxiv_id", "arxiv_original", "publisher_original", "paper_authorships",
    "paper_sections", "methods_available", "pdf_page_ranges", "pdf_extraction", "html_body_scope",
    "registered_license", "public_render_backend",
})
_ARCHIVE_STATUS = {RunStatus.FROZEN, RunStatus.REPORTED}


@dataclass(frozen=True)
class HistoricalPaper:
    doi: str
    document: DocumentVersion
    text: str
    origin_item_id: str
    origin_run_id: str
    scope: dict
    priority: int

    def for_run(self, run_id: str) -> ToolDocument:
        """Copy source material into the new run's namespace, without old judgments."""
        identifiers = {key: value for key, value in self.document.identifiers.items() if key in _PAPER_METADATA}
        identifiers["historical_original"] = dict(self.scope)
        doc = replace(self.document, document_id=util.make_id("D", run_id, self.document.content_fingerprint),
                      run_id=run_id, identifiers=identifiers, snapshot_path="", parent_document_id=None,
                      related_document_ids=(), text_chars=len(self.text), raw={})
        return ToolDocument(doc, self.text)


def _unit_key(unit: str | None) -> str:
    return util.norm_for_match(unit or "").casefold()


def _batch_paths(roots: Iterable[Path]):
    seen = set()
    for path in roots:
        try:
            root = Path(path).resolve()
            if (root / "ledger.sqlite").is_file():
                paths = [root]
            elif root.is_dir():
                paths = sorted(root.iterdir())
                archive = root / "archive"
                if archive.is_dir() and archive.resolve().is_relative_to(root):
                    paths.extend(sorted(archive.iterdir()))
            else:
                continue
        except (OSError, RuntimeError):
            continue
        for path in paths:
            try:
                batch = path.resolve()
            except (OSError, RuntimeError):
                continue
            if batch in seen or not batch.is_relative_to(root):
                continue
            seen.add(batch)
            if ((batch / "config_snapshot" / "manifest.json").is_file()
                    and (batch / "ledger.sqlite").is_file()
                    and (batch / "ledger.sqlite").resolve().parent == batch
                    and (batch / "documents").resolve().parent == batch):
                yield batch


def _version(ledger: Path):
    files = (ledger, ledger.with_name(ledger.name + "-wal"), ledger.with_name(ledger.name + "-journal"))
    revision = []
    for path in files:
        try:
            info = path.stat()
        except FileNotFoundError:
            revision.append((0, 0))
        else:
            revision.append((info.st_size, info.st_mtime_ns))
    return tuple(revision)


def _timestamp(value):
    timestamp = util.parse_datetime(value)
    return timestamp.replace(tzinfo=timezone.utc) if timestamp is not None and timestamp.tzinfo is None else timestamp


def _latest_paper(candidate: HistoricalPaper):
    doc = candidate.document
    return (bool(doc.identifiers.get("methods_available")), doc.access_level == AccessLevel.FULL_TEXT,
            len(candidate.text), doc.fetched_at, candidate.origin_run_id, doc.document_id)


class HistoricalPaperArchive:
    """Lookup by a DOI re-confirmed for the current author and host institution."""

    def __init__(self, roots: Iterable[Path]):
        self.roots = tuple(Path(root) for root in roots)

    def find(self, opportunity, entity, observations, *, config, cutoff, doi: str = "") -> tuple[HistoricalPaper, ...]:
        cutoff_day = util.parse_date(cutoff)
        if (opportunity.track != Track.ACADEMIC or opportunity.opportunity_type != "research_task"
                or entity.track != Track.ACADEMIC or entity.entity_id != opportunity.entity_id
                or cutoff_day is None or not _unit_key(entity.primary_unit)
                or not _unit_key(opportunity.execution_unit) or "S39" not in config.sources):
            return ()
        months = config.thresholds.default_window_months
        names = set().union(*(author_name_keys(name) for name in (
            entity.canonical_name, *entity.aliases, discovery_pinyin_name(entity.canonical_name) or "")))
        units = {_unit_key(unit) for unit in (entity.primary_unit, opportunity.execution_unit, *opportunity.unit_aliases)}
        units.discard("")
        requested = normal_doi(doi)
        if doi and not requested:
            return ()
        leads = {}
        for obs in observations:
            if (obs.run_id != opportunity.run_id or obs.opportunity_id != opportunity.opportunity_id
                    or obs.tool not in {"search_papers", "search_records"} or not obs.status.usable):
                continue
            filters = (obs.actual_params or {}).get("filters") or {}
            for item in obs.items:
                ids = item.identifiers or {}
                identifier = normal_doi(ids.get("doi"))
                if (not identifier or (requested and requested != identifier) or item.doc_type != DocType.PAPER
                        or ids.get("author_affiliation_status") != "matched"
                        or item.source_id not in {"S03", "S04", "S31", "S32"}
                        or item.source_id not in config.sources
                        or not util.in_window(util.parse_date(item.publish_date), cutoff_day, months)):
                    continue
                author = ids.get("matched_author_name") or filters.get("author_name") or ""
                unit = ids.get("matched_institution") or filters.get("institution") or ""
                if not (author_name_keys(author) & names) or _unit_key(unit) not in units:
                    continue
                rank = (paper_task_priority(item), -(item.rank or 999))
                if identifier not in leads or rank > leads[identifier][2]:
                    leads[identifier] = (item.item_id, obs.observation_id, rank)
        if not leads:
            return ()

        originals = {}
        for batch in _batch_paths(self.roots):
            try:
                for candidate in self._read_batch(batch, opportunity, entity, leads, config, cutoff_day, months):
                    saved = originals.get(candidate.doi)
                    if saved is None or _latest_paper(candidate) > _latest_paper(saved):
                        originals[candidate.doi] = candidate
            except (OSError, UnicodeError, ValueError, sqlite3.Error, StoreError):
                # One missing, inconsistent or still-active archive cannot hide other originals.
                continue
        return tuple(sorted(originals.values(), key=lambda paper: (-paper.priority, paper.doi)))

    def _read_batch(self, batch, opportunity, entity, leads, config, cutoff, months):
        ledger = batch / "ledger.sqlite"
        revision = _version(ledger)
        if not revision[0][0] or any(size for size, _ in revision[1:]):
            return ()
        originals = []
        began = _timestamp(opportunity.created_at)
        with Store(ledger, frozen_read_only=True) as archive:
            for run in archive.list_runs():
                if (run.run_id == opportunity.run_id or run.status not in _ARCHIVE_STATUS
                        or (run.tool_capability_snapshot.get("runtime") or {}).get("offline_only")):
                    continue
                old_ids = {old.entity_id for old in archive.list_entities(run.run_id, track=Track.ACADEMIC.value)
                           if _unit_key(old.canonical_name) == _unit_key(entity.canonical_name)
                           and _unit_key(old.primary_unit) == _unit_key(entity.primary_unit)}
                prior = [old for old in archive.list_opportunities(run.run_id, track=Track.ACADEMIC.value)
                         if old.entity_id in old_ids and old.opportunity_type == "research_task"
                         and _unit_key(old.execution_unit) == _unit_key(opportunity.execution_unit)]
                seen = {doc_id: obs for old in prior
                        for obs in archive.list_observations(run.run_id, old.opportunity_id)
                        if obs.tool == "read_document" and obs.status is ObsStatus.OK for doc_id in obs.document_ids}
                if not seen:
                    continue
                for document_id, acquisition in seen.items():
                    doc = archive.find_document(document_id)
                    if (doc is None or doc.run_id != run.run_id or doc.source_id != "S39"
                            or doc.doc_type != DocType.PAPER or not doc.content_fingerprint
                            or doc.identifiers.get("historical_original")
                            or doc.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
                            or not config.policy.domain_allowed(doc.url)
                            or not util.in_window(util.parse_date(doc.publish_date), cutoff, months)):
                        continue
                    observed = _timestamp(acquisition.created_at or doc.fetched_at)
                    if began and (not observed or observed >= began):
                        continue
                    doi = normal_doi(doc.identifiers.get("doi"))
                    if doi not in leads:
                        continue
                    try:
                        text = archive.get_verified_document_text(doc.document_id)
                    except StoreError:
                        continue
                    if not text.strip():
                        continue
                    item, observation, rank = leads[doi]
                    scope = {"run_id": run.run_id, "document_id": doc.document_id,
                             "acquisition_observation_id": acquisition.observation_id, "matched_observation_id": observation,
                             "matched_item_id": item, "doi": doi, "text_sha256": util.sha256_text(text)}
                    originals.append(HistoricalPaper(doi, doc, text, item, run.run_id, scope, rank[0]))
        return originals if _version(ledger) == revision else ()
