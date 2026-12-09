"""Recover sidebar subjects for chat sessions linked to older research runs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from sys import maxsize
from typing import TYPE_CHECKING

from mca_harness.chainlit_history_import import (
    _candidate_ledgers,
    _read_archive,
    legacy_archive_title,
    research_subject,
)

if TYPE_CHECKING:
    from mca_harness.chainlit_history_store import LocalHistoryDataLayer
    from mca_harness.chainlit_history_titles import ResearchSubject


def read_research_subject(run_dir: Path, run_id: str) -> ResearchSubject | None:
    """Read the canonical subject of a finished or scored partial run."""
    try:
        ledger = Path(run_dir).resolve(strict=True) / "ledger.sqlite"
        if ledger.resolve(strict=True) != ledger or not ledger.is_file():
            return None
    except (OSError, RuntimeError):
        return None
    record = _read_archive(ledger, set(), wanted_run_ids={run_id}, accept_scored_partial=True,
                           read_committed=ledger.parent.parent.name != "archive")
    if record is None:
        return None
    return research_subject(record.entity)


def _find_subjects(
    runs_root: Path, pending_ids: set[str], limit: int,
) -> dict[str, tuple[ResearchSubject, str]]:
    subjects = {}
    for ledger in _candidate_ledgers(runs_root, maxsize):
        record = _read_archive(ledger, set(), wanted_run_ids=pending_ids, accept_scored_partial=True,
                               read_committed=ledger.parent.parent == runs_root)
        if record is None or (subject := research_subject(record.entity)) is None:
            continue
        subjects[record.run.run_id] = (
            subject,
            legacy_archive_title(record.entity, record.created_at),
        )
        pending_ids.remove(record.run.run_id)
        if len(subjects) == limit or not pending_ids:
            break
    return subjects


async def backfill_research_subjects(
    layer: LocalHistoryDataLayer, runs_root: Path, user_id: str, *, limit: int = 200,
) -> int:
    """Index available legacy links in a bounded batch without writing to their ledgers."""
    if limit <= 0:
        return 0
    pending = await layer.list_unlabeled_research_runs(user_id)
    if not pending:
        return 0
    subjects = await asyncio.to_thread(
        _find_subjects, Path(runs_root).resolve(), {run_id for _, run_id in pending}, limit,
    )
    updated = 0
    for thread_id, run_id in pending:
        if run_id in subjects:
            subject, legacy_title = subjects[run_id]
            updated += await layer.record_research_subject(
                thread_id, user_id, run_id, subject, legacy_title=legacy_title,
            )
    return updated
