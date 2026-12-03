"""Resolve a chat's evaluated subjects against their local, read-only ledgers."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import sqlite3
import sys

from mca_harness import util
from mca_harness.chainlit_history_import import _candidate_ledgers, _report, _snapshot
from mca_harness.domain import RunStatus, Track
from mca_harness.errors import InputError
from mca_harness.store import Store


_COMPLETED = {RunStatus.FROZEN, RunStatus.REPORTED}
_REPORT_FILES = ("analysis.json", "summary.md", "report.md")


def _unquoted(text: str) -> str:
    normalized = util.norm_text(text)
    if len(normalized) >= 2 and normalized[0] in {'"', "'"} and normalized[0] == normalized[-1]:
        return normalized[1:-1].strip()
    return normalized


def _match_key(text: str) -> str:
    return _unquoted(text).casefold()


@dataclass(frozen=True)
class ConversationRun:
    run_dir: Path
    run_id: str
    entity_id: str
    name: str
    track: Track
    unit: str
    aliases: tuple[str, ...]
    created_at: datetime
    cutoff_date: str
    status: RunStatus
    has_saved_scores: bool

    @property
    def display_name(self) -> str:
        return f"{self.name}（{self.unit}）" if self.unit else self.name

    @property
    def subject_key(self) -> tuple[Track, str, str]:
        return self.track, _match_key(self.name), _match_key(self.unit)

    def matches(self, target: str) -> bool:
        for name in (self.name, *self.aliases):
            if _match_key(name) == target:
                return True
            if self.unit and _match_key(f"{name}（{self.unit}）") == target:
                return True
        return False


@dataclass(frozen=True)
class ConversationIndex:
    runs: tuple[ConversationRun, ...]

    @property
    def available_targets(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(run.display_name for run in self.runs))

    def resolve(self, selector: str) -> ConversationRun:
        target = _match_key(selector)
        matched_subjects = {run.subject_key for run in self.runs if run.matches(target)}
        if not matched_subjects:
            available = self.available_targets
            if not available:
                raise InputError("这个会话暂无可用于追问或对比的评估。请先在本会话完成评估。")
            names = "、".join(available[:10])
            if len(available) > 10:
                names += "等"
            raise InputError(f"在本会话没有找到这个对象。可用对象有 {names}。")
        if len(matched_subjects) != 1:
            names = "、".join(dict.fromkeys(run.display_name for run in self.runs
                                          if run.subject_key in matched_subjects))
            raise InputError(f"这个名称对应多个对象。请指定其中一个完整名称 {names}。")
        subject, = matched_subjects
        # The alias can come from an earlier run. Read the latest available assessment of that subject.
        return next(run for run in self.runs if run.subject_key == subject)


@lru_cache(maxsize=512)
def _read_run(ledger: Path, version: tuple[int, int]) -> ConversationRun | None:
    with Store(ledger, frozen_read_only=True) as store:
        runs = store.list_runs()
        if len(runs) != 1:
            return None
        run, = runs
        if run.status not in _COMPLETED and run.status != RunStatus.PARTIAL:
            return None
        entities = store.list_entities(run.run_id)
        if len(entities) != 1 or not store.list_opportunities(run.run_id):
            return None
        entity, = entities
        score = store.conn.execute("SELECT 1 FROM scores WHERE run_id = ? LIMIT 1", (run.run_id,)).fetchone()

    created = util.parse_datetime(run.created_at)
    if created is None:
        created = datetime.fromtimestamp(version[0] / 1_000_000_000, tz=timezone.utc)
    elif created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    name = _unquoted(entity.canonical_name)
    if not name:
        return None
    unit = util.norm_text(entity.primary_unit or entity.group_name or "")
    if _match_key(unit) == _match_key(name):
        unit = ""
    return ConversationRun(
        run_dir=ledger.parent, run_id=run.run_id, entity_id=entity.entity_id,
        name=name, track=entity.track, unit=unit, aliases=entity.aliases,
        created_at=created, cutoff_date=run.cutoff_date, status=run.status, has_saved_scores=score is not None,
    )


def load_conversation_index(runs_root: Path, run_ids: Collection[str]) -> ConversationIndex:
    """Find owned session runs even after their directories were moved to the archive."""
    pending = set(run_ids)
    if not pending:
        return ConversationIndex(())
    runs = []
    for ledger in _candidate_ledgers(Path(runs_root).resolve(), sys.maxsize):
        try:
            version = _snapshot(ledger)
            if version is None:
                continue
            run = _read_run(ledger, version)
            if run is None or run.run_id not in pending or _snapshot(ledger) != version:
                continue
            if not run.has_saved_scores and not any(_report(run.run_dir, name) for name in _REPORT_FILES):
                continue
        except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError, KeyError):
            continue
        runs.append(run)
        pending.remove(run.run_id)
        if not pending:
            break
    runs.sort(key=lambda run: (run.status in _COMPLETED, run.created_at, run.run_id), reverse=True)
    return ConversationIndex(tuple(runs))
