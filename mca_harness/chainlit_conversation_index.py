"""Resolve a chat's evaluated subjects against their local, read-only ledgers."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import re
import sqlite3
import sys

from mca_harness import util
from mca_harness.chainlit_history_import import _candidate_ledgers, _report, _snapshot
from mca_harness.domain import RunStatus, Track
from mca_harness.errors import InputError
from mca_harness.store import Store


_COMPLETED = {RunStatus.FROZEN, RunStatus.REPORTED}
_REPORT_FILES = ("analysis.json", "summary.md", "report.md")
_CONTINUATION = re.compile(
    r"^那|^(?:继续|再问|再讲|再细|换个角度)|"
    r"刚才|前面|上[次轮]|提到的|(?:他|她|它)的|"
    r"(?:这|该|本)(?:位|家|笔|项|个|份|人|学者|团队|单位|项目|公司|企业|平台|地区)"
)
_GENERAL_QUESTION = re.compile(
    r"^(?:请(?:问|你)?\s*)?(?:什么是|何谓|如何理解|解释(?:一下)?|介绍(?:一下)?|"
    r"如何写|怎么写|帮我写|给出.*示例|一般|通常|从一般|你能|你可以|您好|你好|嗨|hello\b|hi\b|谢谢)|"
    r"(?:是什么|是什么意思|是谁|的定义|有什么区别|有什么不同)[。？?]*$", re.I,
)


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
class SavedFollowup:
    run_id: str | None
    question: str
    answer: str
    created_at: datetime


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

    def resolve_question(self, question: str, previous: SavedFollowup | None) -> ConversationRun | None:
        """Resolve a natural question without turning it into a new assessment."""
        normalized = _match_key(question)
        matches = []
        for run in self.runs:
            for label in (run.name, *run.aliases):
                references = (label, f"{label}（{run.unit}）") if run.unit else (label,)
                for reference in references:
                    key = _match_key(reference)
                    if len(key) < 2 and not util.has_cjk(key):
                        continue
                    pattern = re.escape(key)
                    if not util.has_cjk(key):
                        pattern = rf"(?<![a-z0-9]){pattern}(?![a-z0-9])"
                    matches.extend((hit.start(), hit.end(), run) for hit in re.finditer(pattern, normalized))
        named = {run.subject_key for start, end, run in matches if not any(
            other_start <= start and end <= other_end and (start, end) != (other_start, other_end)
            for other_start, other_end, _ in matches
        )}
        if len(named) == 1:
            return next(run for run in self.runs if run.subject_key in named)

        contextual = bool(_CONTINUATION.search(question))
        if not named and not contextual and _GENERAL_QUESTION.search(question):
            return None
        if not named and previous and not any(run.created_at > previous.created_at for run in self.runs):
            if previous.run_id is None and contextual:
                return None
            if recent := next((run for run in self.runs if run.run_id == previous.run_id), None):
                return next(run for run in self.runs if run.subject_key == recent.subject_key)
        if not named and len({run.subject_key for run in self.runs}) == 1:
            return self.runs[0]
        if not self.runs and not contextual:
            return None
        if not self.runs:
            raise InputError("请告诉我你问的是哪个对象。要结合评估原件，可以先在本会话评估该对象。")
        names = tuple(dict.fromkeys(run.display_name for run in self.runs if not named or run.subject_key in named))
        raise InputError(f"这条追问需要指定对象。可以写「追问 | 对象 | 问题」。本会话对象有{'、'.join(names[:8])}。"
                         "如果是通用问题，可以写「问答 | 问题」。")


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
