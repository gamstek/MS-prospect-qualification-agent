"""Restore single-object evaluations from local research ledgers."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
from sys import maxsize
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

from mca_harness import util
from mca_harness.domain import Entity, Run, RunStatus
from mca_harness.store import Store

if TYPE_CHECKING:
    from mca_harness.chainlit_history_store import LocalHistoryDataLayer


REPORT_FILE_LIMIT = 20 * 1024 * 1024
REPORT_PREVIEW_LIMIT = 256 * 1024
REPORT_READER = "阅读详细报告正文"
RADAR_LABEL = "七维 Q 卡核验雷达图"
_RADAR_FILENAME = r"q-radar-[0-9a-f]{16}\.png"
_RADAR_MARKDOWN = re.compile(
    rf"^!\[{RADAR_LABEL}\]\((?:\./)?({_RADAR_FILENAME})\)[ \t]*(\r?\n|$)",
    re.MULTILINE,
)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SHANGHAI_TIME = timezone(timedelta(hours=8))
BROWSER_REPORT_LINKS = {
    "report.md": "详细版报告",
    "summary.md": "简洁版可在对话中查阅。",
    "analysis.json": "原文定位与评分记录可下载查阅。",
}
COMPLETED = {RunStatus.REPORTED, RunStatus.FROZEN}
ENDED = COMPLETED | {RunStatus.PARTIAL, RunStatus.STOPPED, RunStatus.FAILED}


@dataclass(frozen=True)
class _ArchivedRun:
    run: Run
    entity: Entity
    folder: Path
    created_at: datetime


def browser_report_markdown(
    markdown: str, *, brief: bool = False, radar_urls: Mapping[str, str] | None = None,
) -> str:
    """Prepare a report preview with its stored chart URLs and browser links."""
    if brief:
        markdown = markdown.removesuffix("\n\n## 详细报告\n\n[查看详细版](report.md)\n")

    def browser_radar(image: re.Match[str]) -> str:
        url = radar_urls.get(image[1]) if radar_urls else None
        return f"![{RADAR_LABEL}]({url}){image[2]}" if url else ""

    markdown = _RADAR_MARKDOWN.sub(browser_radar, markdown)
    return re.sub(
        r"\[[^\]\n]+\]\((?:\./)?(report\.md|summary\.md|analysis\.json)\)",
        lambda link: BROWSER_REPORT_LINKS[link[1]],
        markdown,
    )


def is_report_radar(name: str) -> bool:
    """Accept only the filenames reserved for generated report charts."""
    return re.fullmatch(_RADAR_FILENAME, name) is not None


def report_attachment_url(thread_id: str, element_id: str, *, inline: bool = False) -> str:
    """Build the URL of an attachment in the current conversation."""
    url = f"/mca-history/file/{quote(thread_id, safe='')}/{quote(element_id, safe='')}"
    return f"{url}?inline=true" if inline else url


def _candidate_ledgers(root: Path, limit: int) -> list[Path]:
    candidates: dict[Path, int] = {}
    for container in (root, root / "archive"):
        try:
            if container.resolve(strict=True) != container:
                continue
            for folder in container.iterdir():
                try:
                    ledger = folder / "ledger.sqlite"
                    if ledger.resolve(strict=True) == ledger and ledger.is_file():
                        candidates[ledger] = ledger.stat().st_mtime_ns
                except (OSError, RuntimeError):
                    continue
        except (OSError, RuntimeError):
            continue
    return sorted(candidates, key=lambda path: (candidates[path], path), reverse=True)[:limit]


def _snapshot(ledger: Path) -> tuple[int, int] | None:
    for suffix in ("-wal", "-journal"):
        try:
            if ledger.with_name(ledger.name + suffix).stat().st_size:
                return None
        except FileNotFoundError:
            pass
    stat = ledger.stat()
    return stat.st_mtime_ns, stat.st_size


def _report(folder: Path, name: str) -> Path | None:
    try:
        path = folder / "reports" / name
        if (path.resolve(strict=True) == path and path.is_file()
                and 0 < path.stat().st_size <= REPORT_FILE_LIMIT):
            return path
    except (OSError, RuntimeError):
        pass
    return None


def _read_archive(ledger: Path, known: Collection[str], *, wanted_run_ids: Collection[str] | None = None,
                  accept_scored_partial: bool = False,
                  read_committed: bool = False) -> _ArchivedRun | None:
    try:
        if read_committed:
            stat = ledger.stat()
            version = stat.st_mtime_ns, stat.st_size
        else:
            version = _snapshot(ledger)
        if version is None:
            return None
        with Store(ledger, frozen_read_only=not read_committed, read_only=read_committed) as store:
            if read_committed:
                store.conn.execute("BEGIN")
            runs = store.list_runs()
            if len(runs) != 1:
                return None
            run = runs[0]
            if wanted_run_ids is not None and run.run_id not in wanted_run_ids:
                return None
            if run.status not in ENDED or run.run_id in known:
                return None
            entities = store.list_entities(run.run_id)
            if len(entities) != 1 or not store.list_opportunities(run.run_id):
                return None
            if run.status not in COMPLETED:
                observed = store.conn.execute(
                    "SELECT 1 FROM observations WHERE run_id=? LIMIT 1", (run.run_id,)
                ).fetchone()
                scored_partial = (accept_scored_partial and run.status == RunStatus.PARTIAL and
                                  store.conn.execute("SELECT 1 FROM scores WHERE run_id=? LIMIT 1",
                                                     (run.run_id,)).fetchone())
                if not observed and not scored_partial and not any(_report(ledger.parent, name)
                                                                   for name in BROWSER_REPORT_LINKS):
                    return None
        if not read_committed and _snapshot(ledger) != version:
            return None
    except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError, KeyError):
        return None
    created = util.parse_datetime(run.created_at)
    if created is None:
        created = datetime.fromtimestamp(version[0] / 1_000_000_000, tz=timezone.utc)
    elif created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return _ArchivedRun(run, entities[0], ledger.parent, created)


def _report_contents(folder: Path, name: str) -> bytes | None:
    if (path := _report(folder, name)) is None:
        return None
    try:
        with path.open("rb") as report:
            raw = report.read(REPORT_FILE_LIMIT + 1)
        if 0 < len(raw) <= REPORT_FILE_LIMIT and _report(folder, name) == path:
            return raw
    except OSError:
        pass
    return None


def read_report_radars(folder: Path, markdown: str) -> dict[str, bytes]:
    """Read chart images named by this report from the batch's report directory."""
    names = dict.fromkeys(image[1] for image in _RADAR_MARKDOWN.finditer(markdown))
    images = {}
    for name in names:
        raw = _report_contents(folder, name)
        if raw and raw.startswith(_PNG_SIGNATURE):
            images[name] = raw
    return images


def _preview(raw: bytes) -> str:
    if len(raw) > REPORT_PREVIEW_LIMIT:
        return ""
    try:
        return raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeError:
        return ""


def _inline_text(value: str) -> str:
    safe = util.public_event_text(value)
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", safe)


def _archive_subject_name(entity: Entity) -> str:
    name = util.public_event_text(entity.canonical_name, limit=100) or "历史评估"
    unit = util.public_event_text(entity.primary_unit or entity.group_name, limit=100)
    if unit and util.norm_text(unit).casefold() != util.norm_text(name).casefold():
        return util.public_event_text(f"{name}（{unit}）", limit=100)
    return name


def legacy_archive_title(entity: Entity, created_at: datetime) -> str:
    return f"{created_at.astimezone(SHANGHAI_TIME):%m-%d %H:%M} · {_archive_subject_name(entity)}"


def research_subject(entity: Entity) -> ResearchSubject | None:
    try:
        return ResearchSubject(entity.canonical_name, entity.track.value, entity.primary_unit or entity.group_name or "")
    except ValueError:
        return None


def _conversation(record: _ArchivedRun, user_id: str) -> tuple[str, str, list[dict], list[dict]]:
    run, entity = record.run, record.entity
    namespace = uuid5(NAMESPACE_URL, f"mca-research:{user_id}:{run.run_id}")
    thread_id = str(namespace)
    name = _archive_subject_name(entity)
    local_time = record.created_at.astimezone(SHANGHAI_TIME)
    title = legacy_archive_title(entity, record.created_at)
    created_at = record.created_at.isoformat()
    steps, elements = [], []

    def write(key: str, output: str) -> str:
        step_id = str(uuid5(namespace, key))
        steps.append({
            "id": step_id,
            "threadId": thread_id,
            "type": "assistant_message",
            "name": "Agent",
            "output": output,
            "createdAt": created_at,
            "start": created_at,
            "end": created_at,
        })
        return step_id

    def attach(key: str, for_id: str, name: str, asset_type: str, display: str,
               mime: str, content: str | bytes) -> str:
        element_id = str(uuid5(namespace, key))
        elements.append({
            "id": element_id,
            "threadId": thread_id,
            "forId": for_id,
            "name": name,
            "type": asset_type,
            "display": display,
            "mime": mime,
            "content": content,
        })
        return element_id

    def preview_for_step(raw: bytes, key: str, *, brief: bool = False) -> str:
        markdown = _preview(raw)
        step_id = str(uuid5(namespace, key))
        urls = {}
        for filename, image in read_report_radars(record.folder, markdown).items():
            element_id = attach(
                f"{key}-{filename}", step_id, filename, "file", "inline", "image/png", image,
            )
            urls[filename] = report_attachment_url(thread_id, element_id, inline=True)
        return browser_report_markdown(markdown, brief=brief, radar_urls=urls)

    summary, detail, analysis = (
        _report_contents(record.folder, name) for name in ("summary.md", "report.md", "analysis.json")
    )
    context = [
        "**历史评估**",
        f"研究对象为 {_inline_text(name)}（{entity.track.value_cn}轨迹）。",
        f"任务记录时间为 {local_time:%Y-%m-%d %H:%M:%S}（北京时间）。",
        f"任务状态为 {run.status.value_cn}。",
    ]
    if cutoff := util.iso_date(run.cutoff_date):
        context.append(f"资料截止日为 {cutoff}。")
    context.append("本条历史会话由本地任务账本恢复。原始提问未保存在账本中。")
    if not (summary or detail or analysis):
        context.append("该任务暂无可恢复的报告文件。")
    intro = write("archive-note", "\n\n".join(context))

    if summary is not None:
        preview = preview_for_step(summary, "summary", brief=True)
        sid = write("summary", preview or "**简洁版报告**")
        attach("summary-file", sid, "简洁版评估.md", "file", "inline", "text/markdown", summary)
    if detail is not None:
        preview = preview_for_step(detail, "detail")
        sid = write("detail", f"**详细版报告**\n\n{REPORT_READER}" if preview else "**详细版报告**")
        if preview:
            attach("detail-reader", sid, REPORT_READER, "text", "page", "text/markdown", preview)
        attach("detail-file", sid, "详细评估.md", "file", "inline", "text/markdown", detail)
    if analysis is not None:
        attach("analysis-file", intro, "评分与证据记录.json", "file", "inline",
               "application/json", analysis)
    return thread_id, title, steps, elements


async def import_run_history(layer: LocalHistoryDataLayer, runs_root: Path, user_id: str,
                             *, limit: int = 200) -> int:
    """Import bounded recent archives without reopening or rerunning a research task."""
    if limit <= 0:
        return 0
    known = await layer.known_research_run_ids(user_id)
    root = Path(runs_root).resolve()
    candidates = await asyncio.to_thread(_candidate_ledgers, root, max(100, limit * 5))
    imported = 0
    for ledger in candidates:
        record = await asyncio.to_thread(_read_archive, ledger, known)
        if record is None:
            continue
        thread_id, title, steps, elements = await asyncio.to_thread(_conversation, record, user_id)
        did_import = await layer.import_research_thread(
            user_id=user_id,
            thread_id=thread_id,
            run_id=record.run.run_id,
            title=title,
            created_at=record.created_at.isoformat(),
            steps=steps,
            elements=elements,
            metadata={"archivedResearchRun": True},
            subject=research_subject(record.entity),
        )
        known.add(record.run.run_id)
        imported += int(did_import)
        if imported == limit:
            break
    return imported


# --------------------------------------------------------------------------- #
# subject titles (merged from chainlit_history_titles.py)
# --------------------------------------------------------------------------- #
def _clean_subject_text(value: str) -> str:
    cleaned = util.public_event_text(value)
    pairs = {('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")}
    if len(cleaned) >= 2 and (cleaned[0], cleaned[-1]) in pairs:
        return cleaned[1:-1].strip()
    return cleaned


@dataclass(frozen=True)
class ResearchSubject:
    """Normalized subject identity used in local conversation titles."""

    name: str
    track: str
    unit: str = ""

    def __post_init__(self) -> None:
        name = _clean_subject_text(self.name)
        if not name or self.track not in {"academic", "industry"}:
            raise ValueError("A title subject requires a name and research track")
        unit = _clean_subject_text(self.unit) if self.track == "academic" else ""
        if util.norm_text(unit).casefold() == util.norm_text(name).casefold():
            unit = ""
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "unit", unit)

    @property
    def identity(self) -> tuple[str, str, str]:
        return (
            self.track,
            util.norm_text(self.name).casefold(),
            util.norm_text(self.unit).casefold(),
        )


def subject_title(subjects: Sequence[ResearchSubject]) -> str:
    """Format one or more research subjects into a compact sidebar title."""
    first = subjects[0]
    if len(subjects) == 1:
        return f"{first.name} · {first.unit}" if first.unit else first.name
    return f"{first.name}、{subjects[1].name}（{len(subjects)} 个对象）"


# --------------------------------------------------------------------------- #
# legacy title backfill (merged from chainlit_history_title_backfill.py)
# --------------------------------------------------------------------------- #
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
        record = _read_archive(ledger, set(), wanted_run_ids=pending_ids,
                               accept_scored_partial=True,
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
