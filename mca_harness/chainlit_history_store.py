"""SQLite persistence for Chainlit conversations and their local attachments."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, TypeVar
from urllib.parse import quote, urlsplit
from uuid import uuid4

from chainlit.context import ChainlitContextException, get_context
from chainlit.data.base import BaseDataLayer
from chainlit.element import Element, ElementDict
from chainlit.step import StepDict
from chainlit.types import (
    Feedback, PageInfo, PaginatedResponse, Pagination, ThreadDict, ThreadFilter,
)
from chainlit.user import PersistedUser, User

from .chainlit_conversation_index import SavedFollowup
from .chainlit_conversation_input import ResearchInput
from .chainlit_progress import SEARCH_STAGE_TITLE, clean_saved_analysis_markdown

from mca_harness.chainlit_history_titles import ResearchSubject, subject_title


_Result = TypeVar("_Result")
_ATTACHMENT_LIMIT = 20 * 1024 * 1024
_BEIJING_TIME = timezone(timedelta(hours=8))
_PRIVATE_METADATA = {"env", "user_env", "token", "authorization", "is_shared", "shared_at"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS history_users (
    id TEXT PRIMARY KEY, identifier TEXT NOT NULL UNIQUE, display_name TEXT,
    created_at TEXT NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history_threads (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES history_users(id),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, name TEXT,
    metadata TEXT NOT NULL DEFAULT '{}', tags TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS history_threads_owner ON history_threads(user_id, updated_at, id);
CREATE TABLE IF NOT EXISTS history_steps (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES history_threads(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL, output TEXT, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS history_steps_thread ON history_steps(thread_id, created_at);
CREATE TABLE IF NOT EXISTS history_elements (
    id TEXT NOT NULL, thread_id TEXT NOT NULL REFERENCES history_threads(id) ON DELETE CASCADE,
    step_id TEXT, payload TEXT NOT NULL, content BLOB, PRIMARY KEY (thread_id, id)
);
CREATE TABLE IF NOT EXISTS history_feedback (
    id TEXT PRIMARY KEY, step_id TEXT NOT NULL UNIQUE REFERENCES history_steps(id) ON DELETE CASCADE,
    value INTEGER NOT NULL CHECK (value IN (0, 1)), comment TEXT
);
CREATE TABLE IF NOT EXISTS history_deleted_threads (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES history_users(id)
);
CREATE TABLE IF NOT EXISTS history_research_runs (
    user_id TEXT NOT NULL REFERENCES history_users(id), run_id TEXT NOT NULL,
    thread_id TEXT NOT NULL, PRIMARY KEY (user_id, run_id)
);
CREATE INDEX IF NOT EXISTS history_research_runs_thread ON history_research_runs(user_id, thread_id);
CREATE TABLE IF NOT EXISTS history_research_jobs (
    thread_id TEXT NOT NULL REFERENCES history_threads(id) ON DELETE CASCADE,
    message_id TEXT NOT NULL, ordinal INTEGER NOT NULL, run_id TEXT NOT NULL UNIQUE,
    run_name TEXT NOT NULL, name TEXT NOT NULL, track TEXT NOT NULL, input_text TEXT NOT NULL,
    cutoff_date TEXT NOT NULL, offline INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'done', 'cancelled')),
    PRIMARY KEY (thread_id, message_id, ordinal)
);
CREATE TABLE IF NOT EXISTS history_research_subjects (
    user_id TEXT NOT NULL, run_id TEXT NOT NULL,
    thread_id TEXT NOT NULL REFERENCES history_threads(id) ON DELETE CASCADE,
    name TEXT NOT NULL, track TEXT NOT NULL CHECK (track IN ('academic', 'industry')), unit TEXT NOT NULL,
    PRIMARY KEY (user_id, run_id),
    FOREIGN KEY (user_id, run_id) REFERENCES history_research_runs(user_id, run_id)
);
CREATE INDEX IF NOT EXISTS history_research_subjects_thread ON history_research_subjects(thread_id);
CREATE TABLE IF NOT EXISTS history_thread_titles (
    thread_id TEXT PRIMARY KEY REFERENCES history_threads(id) ON DELETE CASCADE,
    manual INTEGER NOT NULL CHECK (manual IN (0, 1)),
    academic_count INTEGER NOT NULL DEFAULT 0, industry_count INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True)
class ResearchJob:
    request: ResearchInput
    run_id: str
    run_name: str
    cutoff_date: str
    offline: bool


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _metadata(value: dict | None) -> dict:
    return {key: item for key, item in (value or {}).items() if key not in _PRIVATE_METADATA}


def _utc(value: str | None = None) -> str:
    if not value:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _title(name: str | None) -> str | None:
    if not name:
        return None
    return " ".join(name.split())[:120] or None


def _title_is_manual(db: sqlite3.Connection, thread: sqlite3.Row, legacy_title: str | None) -> bool:
    if thread["manual"] is not None:
        return bool(thread["manual"])
    if not thread["name"]:
        return False
    if not thread["archived"]:
        # Existing web sessions used the first saved prompt as their title.
        prompt = db.execute(
            """SELECT output FROM history_steps WHERE thread_id = ?
            AND json_extract(payload, '$.type') = 'user_message' ORDER BY created_at, rowid LIMIT 1""",
            (thread["id"],),
        ).fetchone()
        if prompt:
            legacy_title = prompt["output"] or "新聊天"
    return legacy_title is None or _title(legacy_title) != thread["name"]


def _thread_session(thread_id: str):
    try:
        session = get_context().session
    except ChainlitContextException:
        return None
    if session.thread_id == thread_id and isinstance(session.user, PersistedUser):
        return session
    return None


class LocalHistoryDataLayer(BaseDataLayer):
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = asyncio.Lock()
        with self._connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db

    async def _read(self, operation: Callable[[sqlite3.Connection], _Result]) -> _Result:
        def run() -> _Result:
            with self._connection() as db:
                db.execute("BEGIN")
                return operation(db)

        return await asyncio.to_thread(run)

    async def _write(self, operation: Callable[[sqlite3.Connection], _Result]) -> _Result:
        def run() -> _Result:
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                return operation(db)

        async with self._write_lock:
            return await asyncio.to_thread(run)

    @staticmethod
    def _user(db: sqlite3.Connection, identifier: str) -> PersistedUser | None:
        row = db.execute("SELECT * FROM history_users WHERE identifier = ?", (identifier,)).fetchone()
        if row is None:
            return None
        return PersistedUser(
            id=row["id"], identifier=row["identifier"], display_name=row["display_name"],
            metadata=json.loads(row["metadata"]), createdAt=row["created_at"],
        )

    async def get_user(self, identifier: str) -> PersistedUser | None:
        return await self._read(lambda db: self._user(db, identifier))

    async def create_user(self, user: User) -> PersistedUser | None:
        def save(db: sqlite3.Connection) -> PersistedUser | None:
            db.execute(
                """INSERT INTO history_users (id, identifier, display_name, created_at, metadata)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(identifier) DO UPDATE SET
                display_name = excluded.display_name, metadata = excluded.metadata""",
                (str(uuid4()), user.identifier, user.display_name, _utc(), _json(_metadata(user.metadata))),
            )
            return self._user(db, user.identifier)

        return await self._write(save)

    @staticmethod
    def _ensure_thread(
        db: sqlite3.Connection, thread_id: str, user_id: str | None,
        created_at: str, name: str | None = None, *, create: bool = True,
    ) -> bool:
        row = db.execute("SELECT user_id FROM history_threads WHERE id = ?", (thread_id,)).fetchone()
        if row:
            return user_id is None or row["user_id"] == user_id
        if user_id is None or not create:
            return False
        inserted = db.execute(
            """INSERT INTO history_threads (id, user_id, created_at, updated_at, name)
            SELECT ?, id, ?, ?, ? FROM history_users WHERE id = ?
            AND NOT EXISTS (SELECT 1 FROM history_deleted_threads WHERE id = ?)""",
            (thread_id, created_at, created_at, name, user_id, thread_id),
        )
        return inserted.rowcount == 1

    async def update_thread(
        self, thread_id: str, name: str | None = None, user_id: str | None = None,
        metadata: dict | None = None, tags: list[str] | None = None,
    ) -> None:
        session = _thread_session(thread_id)
        owner_id = user_id or (session.user.id if session is not None else None)

        def save(db: sqlite3.Connection) -> None:
            if user_id and not self._ensure_thread(db, thread_id, user_id, _utc(), _title(name)):
                return
            row = db.execute("SELECT user_id, name, metadata FROM history_threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None or (owner_id and row["user_id"] != owner_id):
                return
            title = _title(name)
            # The rename endpoint has already checked ownership and passes only the new name.
            if title and user_id is None:
                db.execute(
                    """INSERT INTO history_thread_titles (thread_id, manual) VALUES (?, 1)
                    ON CONFLICT(thread_id) DO UPDATE SET manual = 1""", (thread_id,),
                )
            elif row["name"]:
                # A late first-interaction event cannot replace an established title.
                title = None
            stored_metadata = json.loads(row["metadata"])
            stored_metadata.update(_metadata(metadata))
            db.execute(
                """UPDATE history_threads SET name = COALESCE(?, name), metadata = ?,
                tags = COALESCE(?, tags) WHERE id = ?""",
                (title, _json(stored_metadata), _json(tags) if tags is not None else None, thread_id),
            )

        await self._write(save)

    async def get_thread_author(self, thread_id: str) -> str:
        def load(db: sqlite3.Connection) -> str:
            row = db.execute(
                """SELECT u.identifier FROM history_threads t JOIN history_users u ON u.id = t.user_id
                WHERE t.id = ?""", (thread_id,),
            ).fetchone()
            return row["identifier"] if row else ""

        return await self._read(load)

    async def delete_thread(self, thread_id: str) -> None:
        def delete(db: sqlite3.Connection) -> None:
            db.execute(
                """INSERT OR IGNORE INTO history_deleted_threads (id, user_id)
                SELECT id, user_id FROM history_threads WHERE id = ?""", (thread_id,),
            )
            db.execute("DELETE FROM history_threads WHERE id = ?", (thread_id,))

        await self._write(delete)

    @staticmethod
    def _thread_summary(row: sqlite3.Row, *, use_activity_time: bool = False) -> ThreadDict:
        return ThreadDict(
            id=row["id"], createdAt=row["updated_at" if use_activity_time else "created_at"],
            name=row["name"], userId=row["user_id"], userIdentifier=row["identifier"],
            tags=json.loads(row["tags"]), metadata=json.loads(row["metadata"]), steps=[], elements=[],
        )

    async def list_threads(self, pagination: Pagination, filters: ThreadFilter) -> PaginatedResponse[ThreadDict]:
        page_size = min(100, max(1, pagination.first))

        def load(db: sqlite3.Connection) -> PaginatedResponse[ThreadDict]:
            rows: list[sqlite3.Row] = []
            if filters.userId:
                clauses = ["t.user_id = ?", "t.name IS NOT NULL"]
                params: list[Any] = [filters.userId]
                if filters.search:
                    clauses.append(
                        """(instr(lower(t.name), lower(?)) > 0 OR EXISTS (
                        SELECT 1 FROM history_steps s WHERE s.thread_id = t.id
                        AND instr(lower(s.output), lower(?)) > 0) OR EXISTS (
                        SELECT 1 FROM history_research_subjects s WHERE s.thread_id = t.id
                        AND (instr(lower(s.name), lower(?)) > 0 OR instr(lower(s.unit), lower(?)) > 0))
                        OR (json_extract(t.metadata, '$.archivedResearchRun') = 1
                        AND instr(strftime('%m-%d %H:%M', t.created_at, '+8 hours'), ?) > 0))"""
                    )
                    params.extend((filters.search,) * 5)
                if filters.feedback is not None:
                    clauses.append(
                        """EXISTS (SELECT 1 FROM history_steps s JOIN history_feedback f ON f.step_id = s.id
                        WHERE s.thread_id = t.id AND f.value = ?)"""
                    )
                    params.append(filters.feedback)
                if pagination.cursor:
                    cursor = db.execute(
                        "SELECT updated_at FROM history_threads WHERE id = ? AND user_id = ?",
                        (pagination.cursor, filters.userId),
                    ).fetchone()
                    if cursor is None:
                        return PaginatedResponse(pageInfo=PageInfo(False, None, None), data=[])
                    clauses.append("(t.updated_at, t.id) < (?, ?)")
                    params.extend((cursor["updated_at"], pagination.cursor))
                where = " AND ".join(clauses)
                rows = db.execute(
                    f"""SELECT t.*, u.identifier FROM history_threads t JOIN history_users u ON u.id = t.user_id
                    WHERE {where} ORDER BY t.updated_at DESC, t.id DESC LIMIT ?""",
                    (*params, page_size + 1),
                ).fetchall()
            data = [self._thread_summary(row, use_activity_time=True) for row in rows[:page_size]]
            return PaginatedResponse(
                pageInfo=PageInfo(len(rows) > page_size, data[0]["id"] if data else None, data[-1]["id"] if data else None),
                data=data,
            )

        return await self._read(load)

    async def get_thread(self, thread_id: str) -> ThreadDict | None:
        def load(db: sqlite3.Connection) -> ThreadDict | None:
            row = db.execute(
                """SELECT t.*, u.identifier FROM history_threads t JOIN history_users u ON u.id = t.user_id
                WHERE t.id = ?""", (thread_id,),
            ).fetchone()
            if row is None:
                return None
            thread = self._thread_summary(row)
            step_rows = db.execute(
                """SELECT s.payload, f.id AS feedback_id, f.value, f.comment
                FROM history_steps s LEFT JOIN history_feedback f ON f.step_id = s.id
                WHERE s.thread_id = ? ORDER BY s.created_at, s.rowid""", (thread_id,),
            )
            for step_row in step_rows:
                step = json.loads(step_row["payload"])
                if step_row["feedback_id"]:
                    step["feedback"] = {
                        "id": step_row["feedback_id"], "forId": step["id"],
                        "value": step_row["value"], "comment": step_row["comment"],
                    }
                thread["steps"].append(step)
            run_steps = {step["id"] for step in thread["steps"] if step.get("type") == "tool"
                         and step.get("name", "").startswith("运行过程 · ")}
            for step in thread["steps"]:
                if step.get("type") != "tool" or step.get("parentId") not in run_steps:
                    continue
                if step.get("name") == "检索公开资料":
                    step["name"] = SEARCH_STAGE_TITLE
                elif (step.get("name") in {"模型分析", "模型分析中", "研究分析"}
                      and isinstance(step.get("output"), str)):
                    step["output"] = clean_saved_analysis_markdown(step["output"])
            thread["elements"] = [
                json.loads(element["payload"]) for element in db.execute(
                    "SELECT payload FROM history_elements WHERE thread_id = ? ORDER BY rowid", (thread_id,),
                )
            ]
            return thread

        return await self._read(load)

    @staticmethod
    def _save_step(db: sqlite3.Connection, thread_id: str, step: StepDict, *, update: bool) -> None:
        created_at = _utc(step.get("createdAt"))
        step = {**step, "threadId": thread_id, "createdAt": created_at}
        conflict = (
            "DO UPDATE SET output = excluded.output, payload = excluded.payload "
            "WHERE history_steps.thread_id = excluded.thread_id" if update else "DO NOTHING"
        )
        saved = db.execute(
            f"""INSERT INTO history_steps (id, thread_id, created_at, output, payload)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) {conflict}""",
            (step["id"], thread_id, created_at, step.get("output"), _json(step)),
        )
        if saved.rowcount and step.get("type") == "user_message":
            db.execute(
                """UPDATE history_threads SET name = COALESCE(name, ?, '新聊天'), updated_at = max(updated_at, ?)
                WHERE id = ?""", (_title(step.get("output")), created_at, thread_id),
            )

    async def _persist_step(self, step: StepDict, *, update: bool) -> None:
        thread_id = step.get("threadId")
        if not thread_id:
            return
        session = _thread_session(thread_id)
        owner_id = session.user.id if session is not None else None
        user_message = step.get("type") == "user_message"
        may_create = user_message or getattr(session, "has_first_interaction", False)
        profile = getattr(session, "chat_profile", None)

        def save(db: sqlite3.Connection) -> None:
            if self._ensure_thread(db, thread_id, owner_id, _utc(step.get("createdAt")), create=may_create):
                self._save_step(db, thread_id, step, update=update)
                if user_message and profile:
                    db.execute(
                        """UPDATE history_threads SET metadata = json_set(metadata, '$.chat_profile', ?)
                        WHERE id = ?""", (profile, thread_id),
                    )

        await self._write(save)

    async def create_step(self, step_dict: StepDict) -> None:
        await self._persist_step(step_dict, update=False)

    async def update_step(self, step_dict: StepDict) -> None:
        await self._persist_step(step_dict, update=True)

    async def delete_step(self, step_id: str) -> None:
        def delete(db: sqlite3.Connection) -> None:
            db.execute(
                """DELETE FROM history_elements WHERE step_id = ?
                AND thread_id = (SELECT thread_id FROM history_steps WHERE id = ?)""", (step_id, step_id),
            )
            db.execute("DELETE FROM history_steps WHERE id = ?", (step_id,))

        await self._write(delete)

    @staticmethod
    def _prepare_element(thread_id: str, element: dict) -> tuple[dict, bytes | None]:
        data = dict(element)
        path = data.pop("path", None)
        content = data.pop("content", None)
        data["threadId"] = thread_id
        data["chainlitKey"] = None
        data["mime"] = data.get("mime") or (
            "text/plain" if data.get("type") == "text" else "application/octet-stream"
        )
        if isinstance(content, str):
            content = content.encode("utf-8")
        if content is None and path:
            try:
                with Path(path).open("rb") as source:
                    content = source.read(_ATTACHMENT_LIMIT + 1)
            except OSError:
                pass
        if isinstance(content, bytes) and len(content) <= _ATTACHMENT_LIMIT:
            data["url"] = f"/mca-history/file/{quote(thread_id, safe='')}/{quote(data['id'], safe='')}"
            return data, content
        if urlsplit(data.get("url") or "").scheme not in {"https", "http"}:
            data["url"] = None
        return data, None

    @staticmethod
    def _save_element(
        db: sqlite3.Connection, thread_id: str, element: dict, content: bytes | None,
    ) -> None:
        if content is not None or element.get("url"):
            db.execute(
                """INSERT INTO history_elements (id, thread_id, step_id, payload, content)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(thread_id, id) DO UPDATE
                SET step_id = excluded.step_id, payload = excluded.payload, content = excluded.content""",
                (element["id"], thread_id, element.get("forId"), _json(element), content),
            )

    async def create_element(self, element: Element) -> None:
        thread_id = element.thread_id
        if not thread_id:
            return
        session = _thread_session(thread_id)
        owner_id = session.user.id if session is not None else None
        may_create = getattr(session, "has_first_interaction", False)
        payload = {**element.to_dict(), "path": element.path, "content": element.content}
        data, content = await asyncio.to_thread(self._prepare_element, thread_id, payload)

        def save(db: sqlite3.Connection) -> None:
            if self._ensure_thread(db, thread_id, owner_id, _utc(), create=may_create):
                self._save_element(db, thread_id, data, content)

        await self._write(save)

    async def get_element(self, thread_id: str, element_id: str) -> ElementDict | None:
        def load(db: sqlite3.Connection) -> ElementDict | None:
            row = db.execute(
                "SELECT payload FROM history_elements WHERE thread_id = ? AND id = ?", (thread_id, element_id),
            ).fetchone()
            return json.loads(row["payload"]) if row else None

        return await self._read(load)

    async def get_attachment(self, thread_id: str, element_id: str) -> tuple[bytes, str, str] | None:
        def load(db: sqlite3.Connection) -> tuple[bytes, str, str] | None:
            row = db.execute(
                "SELECT payload, content FROM history_elements WHERE thread_id = ? AND id = ?", (thread_id, element_id),
            ).fetchone()
            if row is None or row["content"] is None:
                return None
            data = json.loads(row["payload"])
            return row["content"], data["mime"], data["name"]

        return await self._read(load)

    async def delete_element(self, element_id: str, thread_id: str | None = None) -> None:
        def delete(db: sqlite3.Connection) -> None:
            if thread_id:
                db.execute("DELETE FROM history_elements WHERE id = ? AND thread_id = ?", (element_id, thread_id))
            else:
                db.execute("DELETE FROM history_elements WHERE id = ?", (element_id,))

        await self._write(delete)

    async def upsert_feedback(self, feedback: Feedback) -> str:
        def save(db: sqlite3.Connection) -> str:
            row = db.execute("SELECT thread_id FROM history_steps WHERE id = ?", (feedback.forId,)).fetchone()
            if row is None or (feedback.threadId and feedback.threadId != row["thread_id"]):
                raise ValueError("Feedback step does not belong to the conversation")
            result = db.execute(
                """INSERT INTO history_feedback (id, step_id, value, comment) VALUES (?, ?, ?, ?)
                ON CONFLICT(step_id) DO UPDATE SET value = excluded.value, comment = excluded.comment RETURNING id""",
                (feedback.id or str(uuid4()), feedback.forId, feedback.value, feedback.comment),
            ).fetchone()
            return result["id"]

        return await self._write(save)

    async def delete_feedback(self, feedback_id: str) -> bool:
        return await self._write(
            lambda db: db.execute("DELETE FROM history_feedback WHERE id = ?", (feedback_id,)).rowcount > 0,
        )

    async def get_favorite_steps(self, user_id: str) -> list[StepDict]:
        def load(db: sqlite3.Connection) -> list[StepDict]:
            return [
                json.loads(row["payload"]) for row in db.execute(
                    """SELECT s.payload FROM history_steps s JOIN history_threads t ON t.id = s.thread_id
                    WHERE t.user_id = ? AND json_extract(s.payload, '$.metadata.favorite') = 1
                    ORDER BY s.created_at DESC""", (user_id,),
                )
            ]

        return await self._read(load)

    async def build_debug_url(self) -> str:
        return ""

    async def close(self) -> None:
        pass

    async def known_research_run_ids(self, user_id: str) -> set[str]:
        return await self._read(lambda db: {
            row["run_id"] for row in db.execute("SELECT run_id FROM history_research_runs WHERE user_id = ?", (user_id,))
        })

    async def list_thread_research_run_ids(self, thread_id: str, owner_id: str) -> list[str]:
        return await self._read(lambda db: [
            row["run_id"] for row in db.execute(
                """SELECT r.run_id FROM history_research_runs r
                JOIN history_threads t ON t.id = r.thread_id AND t.user_id = r.user_id
                WHERE r.thread_id = ? AND r.user_id = ? ORDER BY r.rowid""",
                (thread_id, owner_id),
            )
        ])

    async def list_thread_followups(self, thread_id: str, owner_id: str) -> list[SavedFollowup]:
        def load(db: sqlite3.Connection) -> list[SavedFollowup]:
            rows = db.execute(
                """SELECT s.created_at, s.output,
                json_extract(s.payload, '$.metadata.mca_followup.question') AS question,
                json_extract(s.payload, '$.metadata.mca_followup.run_id') AS run_id
                FROM history_steps s JOIN history_threads t ON t.id = s.thread_id
                WHERE t.id = ? AND t.user_id = ?
                AND json_extract(s.payload, '$.type') = 'assistant_message'
                AND json_type(s.payload, '$.metadata.mca_followup.question') = 'text'
                AND (json_extract(s.payload, '$.metadata.mca_followup.run_id') IS NULL OR EXISTS (
                    SELECT 1 FROM history_research_runs r
                    WHERE r.run_id = json_extract(s.payload, '$.metadata.mca_followup.run_id')
                    AND r.thread_id = t.id AND r.user_id = t.user_id
                ))
                ORDER BY s.created_at DESC, s.rowid DESC LIMIT 12""",
                (thread_id, owner_id),
            )
            return [SavedFollowup(row["run_id"], row["question"], row["output"] or "",
                                  datetime.fromisoformat(row["created_at"])) for row in rows]

        return await self._read(load)

    async def link_research_run(self, thread_id: str, owner_id: str, run_id: str) -> None:
        def link(db: sqlite3.Connection) -> None:
            exists = self._ensure_thread(db, thread_id, owner_id, _utc())
            deleted = db.execute(
                "SELECT id FROM history_deleted_threads WHERE id = ? AND user_id = ?", (thread_id, owner_id),
            ).fetchone()
            if exists or deleted:
                db.execute(
                    "INSERT OR IGNORE INTO history_research_runs (user_id, run_id, thread_id) VALUES (?, ?, ?)",
                    (owner_id, run_id, thread_id),
                )

        await self._write(link)

    async def enqueue_research_jobs(
        self, thread_id: str, owner_id: str, message_id: str,
        targets: Sequence[ResearchInput], *, offline: bool,
    ) -> None:
        """Save all targets and their run IDs before starting the first assessment."""
        now = datetime.now(_BEIJING_TIME)
        stamp = now.strftime("%Y%m%d-%H%M%S")

        def save(db: sqlite3.Connection) -> None:
            if not self._ensure_thread(db, thread_id, owner_id, _utc()):
                return
            for ordinal, target in enumerate(targets):
                suffix = uuid4().hex[:8]
                label = re.sub(r"[^\w ·-]", "_", target.name[:48]).strip(" _-") or "评估"
                db.execute(
                    """INSERT INTO history_research_jobs
                    (thread_id, message_id, ordinal, run_id, run_name, name, track, input_text,
                     cutoff_date, offline) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (thread_id, message_id, ordinal) DO NOTHING""",
                    (thread_id, message_id, ordinal, f"R-WEB-{stamp}-{suffix}",
                     f"{label}-{stamp}-{suffix}", target.name, target.track, target.text,
                     now.date().isoformat(), int(offline)),
                )

        await self._write(save)

    async def pending_research_jobs(
        self, thread_id: str, owner_id: str, *, message_id: str | None = None,
    ) -> list[ResearchJob]:
        """Return unfinished targets in queue order, scoped to the chat owner."""
        return await self._read(lambda db: [
            ResearchJob(ResearchInput(row["name"], row["track"], row["input_text"]),
                        row["run_id"], row["run_name"], row["cutoff_date"], bool(row["offline"]))
            for row in db.execute(
                """SELECT j.* FROM history_research_jobs j
                JOIN history_threads t ON t.id = j.thread_id
                WHERE t.id = ? AND t.user_id = ? AND j.state = 'pending'
                AND (? IS NULL OR j.message_id = ?) ORDER BY j.rowid""",
                (thread_id, owner_id, message_id, message_id),
            )
        ])

    async def finish_research_jobs(
        self, thread_id: str, owner_id: str, *, run_id: str | None = None,
        message_id: str | None = None,
    ) -> None:
        """Finish one target or cancel the queue after an explicit stop."""
        await self._write(lambda db: db.execute(
            """UPDATE history_research_jobs SET state = ?
            WHERE state = 'pending' AND thread_id IN
            (SELECT id FROM history_threads WHERE id = ? AND user_id = ?)
            AND (? IS NULL OR run_id = ?) AND (? IS NULL OR message_id = ?)""",
            ("cancelled" if run_id is None else "done", thread_id, owner_id, run_id, run_id,
             message_id, message_id),
        ))

    async def list_unlabeled_research_runs(self, owner_id: str) -> list[tuple[str, str]]:
        return await self._read(lambda db: [
            (row["thread_id"], row["run_id"]) for row in db.execute(
                """SELECT r.thread_id, r.run_id FROM history_research_runs r
                JOIN history_threads t ON t.id = r.thread_id AND t.user_id = r.user_id
                LEFT JOIN history_research_subjects s ON s.user_id = r.user_id AND s.run_id = r.run_id
                WHERE r.user_id = ? AND s.run_id IS NULL ORDER BY r.rowid""", (owner_id,),
            )
        ])

    async def get_thread_labels(self, owner_id: str, thread_ids: Sequence[str]) -> dict[str, dict[str, str]]:
        ids = tuple(dict.fromkeys(thread_ids))
        if not ids:
            return {}

        def load(db: sqlite3.Connection) -> dict[str, dict[str, str]]:
            placeholders = ", ".join("?" for _ in ids)
            rows = db.execute(
                f"""SELECT t.id, t.name, t.created_at,
                json_extract(t.metadata, '$.archivedResearchRun') AS archived,
                COALESCE(c.academic_count, 0) AS academic, COALESCE(c.industry_count, 0) AS industry
                FROM history_threads t LEFT JOIN history_thread_titles c ON c.thread_id = t.id
                WHERE t.user_id = ? AND t.id IN ({placeholders}) AND t.name IS NOT NULL""", (owner_id, *ids),
            )
            labels = {}
            for row in rows:
                total = row["academic"] + row["industry"]
                subtitle = ""
                if total > 1:
                    subtitle = f"学术 {row['academic']} · 产业 {row['industry']}"
                elif total == 1 and row["archived"]:
                    timestamp = datetime.fromisoformat(row["created_at"]).astimezone(_BEIJING_TIME)
                    subtitle = timestamp.strftime("%m-%d %H:%M")
                labels[row["id"]] = {"title": row["name"], "subtitle": subtitle}
            return labels

        return await self._read(load)

    @staticmethod
    def _record_research_subject(
        db: sqlite3.Connection, thread_id: str, owner_id: str, run_id: str, subject: ResearchSubject,
        legacy_title: str | None,
    ) -> bool:
        thread = db.execute(
            """SELECT t.id, t.name, c.manual,
            json_extract(t.metadata, '$.archivedResearchRun') AS archived FROM history_threads t
            JOIN history_research_runs r ON r.thread_id = t.id AND r.user_id = t.user_id
            LEFT JOIN history_thread_titles c ON c.thread_id = t.id
            WHERE t.id = ? AND t.user_id = ? AND r.run_id = ?""", (thread_id, owner_id, run_id),
        ).fetchone()
        if thread is None:
            return False
        added = db.execute(
            """INSERT INTO history_research_subjects (user_id, run_id, thread_id, name, track, unit)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, run_id) DO NOTHING""",
            (owner_id, run_id, thread_id, subject.name, subject.track, subject.unit),
        )
        if not added.rowcount:
            return False

        subjects = {}
        for row in db.execute(
            """SELECT s.name, s.track, s.unit FROM history_research_runs r
            JOIN history_research_subjects s ON s.run_id = r.run_id AND s.user_id = r.user_id
            WHERE r.thread_id = ? AND r.user_id = ? ORDER BY r.rowid""", (thread_id, owner_id),
        ):
            saved = ResearchSubject(row["name"], row["track"], row["unit"])
            subjects.setdefault(saved.identity, saved)

        manual = _title_is_manual(db, thread, legacy_title)
        academic = sum(item.track == "academic" for item in subjects.values())
        db.execute(
            """INSERT INTO history_thread_titles (thread_id, manual, academic_count, industry_count)
            VALUES (?, ?, ?, ?) ON CONFLICT(thread_id) DO UPDATE SET
            academic_count = excluded.academic_count, industry_count = excluded.industry_count""",
            (thread_id, int(manual), academic, len(subjects) - academic),
        )
        if not manual:
            db.execute(
                "UPDATE history_threads SET name = ? WHERE id = ?",
                (subject_title(tuple(subjects.values())), thread_id),
            )
        return True

    async def record_research_subject(
        self, thread_id: str, owner_id: str, run_id: str, subject: ResearchSubject, *,
        legacy_title: str | None = None,
    ) -> bool:
        return await self._write(lambda db: self._record_research_subject(
            db, thread_id, owner_id, run_id, subject, legacy_title,
        ))

    async def import_research_thread(
        self, user_id: str, thread_id: str, run_id: str, title: str, created_at: str,
        steps: list[StepDict], elements: list[dict], metadata: dict, *, subject: ResearchSubject | None = None,
    ) -> bool:
        created_at = _utc(created_at)

        def save(db: sqlite3.Connection) -> bool:
            if db.execute("SELECT 1 FROM history_threads WHERE id = ?", (thread_id,)).fetchone():
                return False
            if db.execute(
                "SELECT 1 FROM history_research_runs WHERE user_id = ? AND run_id = ?", (user_id, run_id),
            ).fetchone():
                return False
            if not self._ensure_thread(db, thread_id, user_id, created_at, _title(title)):
                return False
            db.execute("UPDATE history_threads SET metadata = ? WHERE id = ?", (_json(_metadata(metadata)), thread_id))
            for step in steps:
                self._save_step(db, thread_id, step, update=False)
            for element in elements:
                data, content = self._prepare_element(thread_id, element)
                self._save_element(db, thread_id, data, content)
            db.execute(
                "INSERT INTO history_research_runs (user_id, run_id, thread_id) VALUES (?, ?, ?)",
                (user_id, run_id, thread_id),
            )
            if subject is not None:
                self._record_research_subject(db, thread_id, user_id, run_id, subject, title)
            return True

        return await self._write(save)
