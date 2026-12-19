"""SQLite evidence ledger.

One batch = one database file (``runs/<run_id>/ledger.sqlite``) plus a
controlled directory of document texts.  The ledger is the only source of truth
for scoring and reporting: the decision engine reads frozen rows, the report
renderer never touches the network.

Guarantees implemented here:

* observation + its document versions + the opportunity checkpoint are written
  in one transaction (technical design §7.2);
* task idempotency keys are unique per run, so a re-delivered task cannot
  double-count evidence;
* document versions are content-addressed (fingerprint), mirrors share one
  version but keep per-source provenance rows;
* accepted claims are unique per (opportunity, judgment key, document version,
  quote) so retries do not inflate evidence;
* sequences are allocated inside ``BEGIN IMMEDIATE`` so ids are stable and
  gap-free per (run, kind, scope).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections import Counter, deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import util

_logger = logging.getLogger(__name__)
from .domain import (
    Claim, Conflict, DocumentVersion, Entity, Gap, ObservationItem, ObsStatus, Opportunity,
    OpportunityScore, QueryTask, RC, Run, Snapshot, TaskStatus, ToolObservation, WindowStatus,
)
from .errors import StoreError

_DOCUMENT_TEXT_LOCK = threading.Lock()

# Historical ledgers keep these rows for snapshot verification.
_CURRENT_GAP_FILTER = "COALESCE(json_extract(payload, '$.reason_code'), '') != 'G_LOW_CONFIDENCE'"

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  cutoff_date TEXT NOT NULL,
  created_at TEXT,
  payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
  run_id TEXT PRIMARY KEY,
  payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entities (
  run_id TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  track TEXT NOT NULL,
  canonical_name TEXT NOT NULL,
  primary_unit TEXT,
  identity_status TEXT,
  raw_row_no INTEGER,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, entity_id)
);
CREATE TABLE IF NOT EXISTS opportunities (
  run_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  track TEXT NOT NULL,
  execution_unit TEXT NOT NULL,
  research_status TEXT NOT NULL,
  window_status TEXT NOT NULL,
  window_deadline TEXT,
  parent_opportunity_id TEXT,
  updated_at TEXT,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, opportunity_id)
);
CREATE TABLE IF NOT EXISTS query_tasks (
  run_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  status TEXT NOT NULL,
  tool TEXT NOT NULL,
  card_id TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  depends_on TEXT NOT NULL DEFAULT '[]',
  created_at TEXT,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, task_id),
  UNIQUE (run_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS observations (
  run_id TEXT NOT NULL,
  observation_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, observation_id)
);
CREATE TABLE IF NOT EXISTS tool_work (
  run_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0,
  pending_result TEXT,
  PRIMARY KEY (run_id, task_id)
);
CREATE TABLE IF NOT EXISTS first_request_reservations (
  run_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  card_id TEXT NOT NULL,
  PRIMARY KEY (run_id, opportunity_id, card_id)
);
CREATE TABLE IF NOT EXISTS documents (
  document_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  source_id TEXT,
  url TEXT,
  url_key TEXT,
  publisher TEXT,
  source_family TEXT,
  publish_date TEXT,
  access_level TEXT,
  doc_type TEXT,
  content_fingerprint TEXT,
  payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_url ON documents (run_id, url_key);
CREATE INDEX IF NOT EXISTS idx_documents_family ON documents (run_id, source_family);
CREATE TABLE IF NOT EXISTS document_origins (
  document_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  url TEXT NOT NULL,
  publisher TEXT,
  fetched_at TEXT,
  PRIMARY KEY (document_id, source_id, url)
);
CREATE TABLE IF NOT EXISTS document_texts (
  document_id TEXT PRIMARY KEY,
  text_path TEXT NOT NULL,
  text_chars INTEGER NOT NULL,
  text_fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (
  run_id TEXT NOT NULL,
  claim_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  judgment_key TEXT NOT NULL,
  dimension TEXT NOT NULL,
  support TEXT NOT NULL,
  status TEXT NOT NULL,
  confidence TEXT NOT NULL, -- legacy digest column, empty for new claims
  fact_class TEXT NOT NULL,
  created_at TEXT,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, claim_id)
);
CREATE INDEX IF NOT EXISTS idx_claims_opp ON claims (run_id, opportunity_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_claims_citations
  ON claims (run_id, opportunity_id, judgment_key, document_id, json_extract(payload, '$.quote'),
             coalesce(json_extract(payload, '$.additional_citations'), '[]'));
DROP INDEX IF EXISTS uq_claims_evidence;
CREATE TABLE IF NOT EXISTS conflicts (
  run_id TEXT NOT NULL,
  conflict_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  judgment_key TEXT NOT NULL,
  status TEXT NOT NULL,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, conflict_id)
);
CREATE TABLE IF NOT EXISTS scores (
  run_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  score_id TEXT NOT NULL,
  track TEXT NOT NULL,
  tier TEXT,
  computed_at TEXT,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, score_id)
);
CREATE INDEX IF NOT EXISTS idx_scores_opp ON scores (run_id, opportunity_id);
CREATE TABLE IF NOT EXISTS snapshots (
  run_id TEXT NOT NULL,
  snapshot_id TEXT NOT NULL,
  created_at TEXT,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, snapshot_id)
);
CREATE TABLE IF NOT EXISTS gaps (
  run_id TEXT NOT NULL,
  gap_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  status TEXT NOT NULL,
  priority REAL NOT NULL DEFAULT 0,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, gap_id)
);
CREATE INDEX IF NOT EXISTS idx_gaps_opp ON gaps (run_id, opportunity_id, status);
CREATE TABLE IF NOT EXISTS checkpoints (
  run_id TEXT NOT NULL,
  checkpoint_id TEXT NOT NULL,
  opportunity_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  created_at TEXT,
  payload TEXT NOT NULL,
  PRIMARY KEY (run_id, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS idx_checkpoints ON checkpoints (run_id, opportunity_id, created_at);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  opportunity_id TEXT,
  task_id TEXT,
  stage TEXT,
  event_type TEXT NOT NULL,
  created_at TEXT,
  payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_run ON audit (run_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_scope_type ON audit (run_id, opportunity_id, event_type);
CREATE TABLE IF NOT EXISTS budget (
  run_id TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  counter TEXT NOT NULL,
  value INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, scope_id, counter)
);
CREATE TABLE IF NOT EXISTS dedup (
  run_id TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  kind TEXT NOT NULL,
  ref TEXT,
  created_at TEXT,
  PRIMARY KEY (run_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS seqs (
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  scope TEXT NOT NULL,
  value INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, kind, scope)
);
"""

SCHEMA_VERSION = "1"


def _dumps(obj: Any) -> str:
    return util.canonical_json(obj)


def _loads(payload: str) -> dict:
    return json.loads(payload)


class Store:
    """Serialize access to each connection and let SQLite coordinate writers."""

    def __init__(self, path: str | Path, *, frozen_read_only: bool = False,
                 read_only: bool = False) -> None:
        self.path = Path(path)
        self.base_dir = self.path.parent
        self.documents_dir = self.base_dir / "documents"
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._frozen_read_only = frozen_read_only
        self._read_only = read_only or frozen_read_only
        self.event_bus: Any | None = None

    # -- lifecycle -------------------------------------------------------- #
    def connect(self) -> "Store":
        if self._conn is None:
            if self._read_only:
                uri = self.path.resolve().as_uri() + "?mode=ro"
                if self._frozen_read_only:
                    # The archive consumer checks that no uncheckpointed WAL exists.
                    uri += "&immutable=1"
                self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False,
                                             isolation_level=None, cached_statements=0)
                self._conn.row_factory = sqlite3.Row
                return self
            util.ensure_dir(self.base_dir)
            util.ensure_dir(self.documents_dir)
            # A runner and its tool threads can read the same connection concurrently.
            # Give each cursor its own prepared statement in that case.
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False,
                                         isolation_level=None, timeout=30, cached_statements=0)
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(SCHEMA)
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
        return self

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "Store":
        return self.connect()

    def __exit__(self, *exc_info) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.connect()
        assert self._conn is not None
        return self._conn

    def _fetchone(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            cursor = self.conn.execute(sql, parameters)
            try:
                return cursor.fetchone()
            finally:
                cursor.close()

    def _fetchall(self, sql: str, parameters: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            cursor = self.conn.execute(sql, parameters)
            try:
                return cursor.fetchall()
            finally:
                cursor.close()

    @contextmanager
    def _tx(self):
        with self._lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    # -- run -------------------------------------------------------------- #
    def create_run(self, run: Run) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, status, cutoff_date, created_at, payload) VALUES (?,?,?,?,?)",
                (run.run_id, run.status.value, run.cutoff_date, run.created_at, _dumps(run.to_dict())),
            )

    def get_run(self, run_id: str) -> Run:
        row = self._fetchone("SELECT payload FROM runs WHERE run_id=?", (run_id,))
        if row is None:
            raise StoreError(f"run not found: {run_id}")
        return Run.from_dict(_loads(row["payload"]))

    def update_run(self, run: Run) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE runs SET status=?, payload=? WHERE run_id=?",
                         (run.status.value, _dumps(run.to_dict()), run.run_id))

    def set_run_status(self, run_id: str, status: str) -> None:
        run = self.get_run(run_id)
        run.status = run.status.__class__(str(status))
        self.update_run(run)

    def list_runs(self) -> list[Run]:
        rows = self._fetchall("SELECT payload FROM runs ORDER BY created_at DESC")
        return [Run.from_dict(_loads(r["payload"])) for r in rows]

    def save_receipt(self, run_id: str, payload: Mapping[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute("INSERT OR REPLACE INTO receipts (run_id, payload) VALUES (?,?)",
                         (run_id, _dumps(dict(payload))))

    def get_receipt(self, run_id: str) -> dict | None:
        row = self._fetchone("SELECT payload FROM receipts WHERE run_id=?", (run_id,))
        return _loads(row["payload"]) if row else None

    # -- entities --------------------------------------------------------- #
    def add_entity(self, entity: Entity) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO entities (run_id, entity_id, track, canonical_name, primary_unit,"
                " identity_status, raw_row_no, payload) VALUES (?,?,?,?,?,?,?,?)",
                (entity.run_id, entity.entity_id, entity.track.value, entity.canonical_name,
                 entity.primary_unit, entity.identity_status, entity.raw_row_no, _dumps(entity.to_dict())),
            )

    def add_entities(self, entities: Iterable[Entity]) -> int:
        count = 0
        with self._tx() as conn:
            for entity in entities:
                conn.execute(
                    "INSERT OR REPLACE INTO entities (run_id, entity_id, track, canonical_name, primary_unit,"
                    " identity_status, raw_row_no, payload) VALUES (?,?,?,?,?,?,?,?)",
                    (entity.run_id, entity.entity_id, entity.track.value, entity.canonical_name,
                     entity.primary_unit, entity.identity_status, entity.raw_row_no, _dumps(entity.to_dict())),
                )
                count += 1
        return count

    def get_entity(self, entity_id: str, run_id: str | None = None) -> Entity:
        if run_id:
            row = self._fetchone("SELECT payload FROM entities WHERE run_id=? AND entity_id=?",
                                    (run_id, entity_id))
        else:
            row = self._fetchone("SELECT payload FROM entities WHERE entity_id=?", (entity_id,))
        if row is None:
            raise StoreError(f"entity not found: {entity_id}")
        return Entity.from_dict(_loads(row["payload"]))

    def list_entities(self, run_id: str, track: str | None = None,
                      status: str | None = None) -> list[Entity]:
        sql = "SELECT payload FROM entities WHERE run_id=?"
        params: list[Any] = [run_id]
        if track:
            sql += " AND track=?"
            params.append(track)
        if status:
            sql += " AND identity_status=?"
            params.append(status)
        sql += " ORDER BY entity_id"
        return [Entity.from_dict(_loads(r["payload"])) for r in self._fetchall(sql, params)]

    # -- opportunities ---------------------------------------------------- #
    def add_opportunity(self, opp: Opportunity) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO opportunities (run_id, opportunity_id, entity_id, track, execution_unit,"
                " research_status, window_status, window_deadline, parent_opportunity_id, updated_at, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (opp.run_id, opp.opportunity_id, opp.entity_id, opp.track.value, opp.execution_unit,
                 opp.research_status.value, opp.window_status.value, opp.window_deadline,
                 opp.parent_opportunity_id, opp.updated_at or util.utc_now_iso(), _dumps(opp.to_dict())),
            )

    def update_opportunity(self, opp: Opportunity) -> None:
        self.add_opportunity(opp)

    def get_opportunity(self, opportunity_id: str, run_id: str | None = None) -> Opportunity:
        if run_id:
            row = self._fetchone(
                "SELECT payload FROM opportunities WHERE run_id=? AND opportunity_id=?",
                (run_id, opportunity_id),
            )
        else:
            row = self._fetchone("SELECT payload FROM opportunities WHERE opportunity_id=?",
                                    (opportunity_id,))
        if row is None:
            raise StoreError(f"opportunity not found: {opportunity_id}")
        return Opportunity.from_dict(_loads(row["payload"]))

    def list_opportunities(self, run_id: str, track: str | None = None,
                           research_status: str | None = None) -> list[Opportunity]:
        sql = "SELECT payload FROM opportunities WHERE run_id=?"
        params: list[Any] = [run_id]
        if track:
            sql += " AND track=?"
            params.append(track)
        if research_status:
            sql += " AND research_status=?"
            params.append(research_status)
        sql += " ORDER BY opportunity_id"
        return [Opportunity.from_dict(_loads(r["payload"])) for r in self._fetchall(sql, params)]

    # -- tasks ------------------------------------------------------------ #
    def add_task(self, task: QueryTask) -> None:
        self.add_tasks((task,))

    def add_tasks(self, tasks: Sequence[QueryTask], *, count_first_cards: bool = False) -> None:
        """Persist a whole scheduled group and its first-card charges in one transaction."""
        if not tasks:
            return
        with self._tx() as conn:
            for task in tasks:
                if count_first_cards and task.card_id and conn.execute(
                    "SELECT 1 FROM query_tasks WHERE run_id=? AND opportunity_id=?"
                    " AND card_id=? LIMIT 1",
                    (task.run_id, task.opportunity_id, task.card_id),
                ).fetchone() is None:
                    self._increment_budget(conn, task.run_id, task.opportunity_id, "cards", 1)
                conn.execute(
                    "INSERT INTO query_tasks (run_id, task_id, opportunity_id, status, tool,"
                    " card_id, idempotency_key, depends_on, created_at, payload)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (task.run_id, task.task_id, task.opportunity_id, task.status.value, task.tool,
                     task.card_id, task.idempotency_key, _dumps(list(task.depends_on)),
                     task.created_at, _dumps(task.to_dict())),
                )

    def update_task(self, task: QueryTask) -> None:
        with self._tx() as conn:
            self._update_task_row(conn, task)

    @staticmethod
    def _update_task_row(conn: sqlite3.Connection, task: QueryTask) -> bool:
        cursor = conn.execute(
            "UPDATE query_tasks SET status=?, payload=?"
            " WHERE run_id=? AND task_id=? AND opportunity_id=?",
            (task.status.value, _dumps(task.to_dict()), task.run_id, task.task_id,
             task.opportunity_id),
        )
        return cursor.rowcount == 1

    def get_task(self, task_id: str, run_id: str | None = None) -> QueryTask:
        if run_id:
            row = self._fetchone("SELECT payload FROM query_tasks WHERE run_id=? AND task_id=?",
                                    (run_id, task_id))
        else:
            row = self._fetchone("SELECT payload FROM query_tasks WHERE task_id=?", (task_id,))
        if row is None:
            raise StoreError(f"task not found: {task_id}")
        return QueryTask.from_dict(_loads(row["payload"]))

    def list_tasks(self, opportunity_id: str, run_id: str | None = None,
                   status: str | None = None) -> list[QueryTask]:
        sql = "SELECT payload FROM query_tasks WHERE opportunity_id=?"
        params: list[Any] = [opportunity_id]
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at, task_id"
        return [QueryTask.from_dict(_loads(r["payload"])) for r in self._fetchall(sql, params)]

    def find_task_by_key(self, run_id: str, idempotency_key: str) -> QueryTask | None:
        row = self._fetchone("SELECT payload FROM query_tasks WHERE run_id=? AND idempotency_key=?",
                                (run_id, idempotency_key))
        return QueryTask.from_dict(_loads(row["payload"])) if row else None

    def claim_idempotency(self, run_id: str, key: str, kind: str, ref: str = "",
                          now: str | None = None) -> bool:
        """Return True when this key is claimed for the first time."""
        with self._lock:
            conn = self.conn
            cur = conn.execute(
                "INSERT OR IGNORE INTO dedup (run_id, idempotency_key, kind, ref, created_at) VALUES (?,?,?,?,?)",
                (run_id, key, kind, ref, now or util.utc_now_iso()),
            )
            return cur.rowcount == 1

    def stage_tool_result(self, observation: ToolObservation, documents: Sequence[DocumentVersion],
                          texts: Mapping[str, str]) -> None:
        """Save a returned execution before the runner waits for other tools or the model."""
        if observation.stop_reason == RC.P_DUPLICATE_TASK and observation.request_count == 0:
            return
        payload = _dumps({
            "observation": observation.to_dict(),
            "documents": [doc.to_dict() for doc in documents],
            "texts": {key: util.redact_pii(text) for key, text in texts.items()},
        })
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO tool_work (run_id, task_id, pending_result) VALUES (?,?,?)"
                " ON CONFLICT (run_id, task_id)"
                " DO UPDATE SET pending_result=excluded.pending_result",
                (observation.run_id, observation.task_id, payload),
            )

    def staged_tool_result(self, run_id: str, task_id: str) -> tuple[
            ToolObservation, tuple[DocumentVersion, ...], dict[str, str]] | None:
        """Return the exact durable observation and originals awaiting verification."""
        with self._lock:
            row = self._fetchone(
                "SELECT pending_result FROM tool_work WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            )
        if not row or row["pending_result"] is None:
            return None
        result = _loads(row["pending_result"])
        return (ToolObservation.from_dict(result["observation"]),
                tuple(DocumentVersion.from_dict(doc) for doc in result["documents"]),
                result["texts"])

    def tool_requests_charged(self, run_id: str, task_id: str) -> int:
        row = self._fetchone(
            "SELECT requests FROM tool_work WHERE run_id=? AND task_id=?", (run_id, task_id),
        )
        return int(row["requests"]) if row else 0

    def has_staged_tool_result(self, run_id: str, task_id: str) -> bool:
        row = self._fetchone(
            "SELECT 1 FROM tool_work WHERE run_id=? AND task_id=? AND pending_result IS NOT NULL",
            (run_id, task_id),
        )
        return row is not None

    def staged_fixture_requests(self, run_id: str, opportunity_id: str) -> dict[str, int]:
        """Find simulated requests awaiting publication without loading staged originals."""
        rows = self._fetchall(
            "SELECT w.task_id, json_extract(w.pending_result,"
            " '$.observation.actual_params.fixture_requests') AS requests"
            " FROM tool_work w JOIN query_tasks q USING (run_id, task_id)"
            " WHERE w.run_id=? AND q.opportunity_id=? AND w.pending_result IS NOT NULL",
            (run_id, opportunity_id),
        )
        return {row["task_id"]: row["requests"] for row in rows
                if type(row["requests"]) is int and row["requests"] > 0}

    def recover_tool_work(self, run_id: str, opportunity_id: str, *,
                          now: str) -> list[dict[str, str | int]]:
        """Restore resumable task state under the batch lock without changing request charges."""
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT q.payload, d.idempotency_key AS claimed, w.requests,"
                " w.pending_result IS NOT NULL AS staged FROM query_tasks q"
                " LEFT JOIN dedup d ON d.run_id=q.run_id AND d.idempotency_key=q.idempotency_key"
                " AND d.kind='tool_call' AND d.ref=q.task_id"
                " LEFT JOIN tool_work w ON w.run_id=q.run_id AND w.task_id=q.task_id"
                " WHERE q.run_id=? AND q.opportunity_id=?"
                " AND (d.idempotency_key IS NOT NULL OR w.pending_result IS NOT NULL"
                " OR q.status IN ('queued','running'))",
                (run_id, opportunity_id),
            ).fetchall()
            observations = conn.execute(
                "SELECT payload FROM observations WHERE run_id=? AND opportunity_id=?"
                " ORDER BY rowid",
                (run_id, opportunity_id),
            ).fetchall()
            completed = {}
            for row in observations:
                data = _loads(row["payload"])
                if (data.get("stop_reason") != RC.P_DUPLICATE_TASK
                        or data.get("request_count", 0) > 0):
                    completed[data["task_id"]] = data
            recovered: list[dict[str, str | int]] = []
            for row in rows:
                task = QueryTask.from_dict(_loads(row["payload"]))
                observation = completed.get(task.task_id)
                unfinished = task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)
                if observation is not None and unfinished:
                    task.status = (TaskStatus.BLOCKED if observation["status"] == ObsStatus.BLOCKED
                                   else TaskStatus.DONE)
                    task.stop_reason = observation.get("stop_reason")
                    action = "keep_completed_observation"
                elif observation is not None:
                    continue
                elif row["staged"]:
                    task.status = TaskStatus.QUEUED
                    action = "reuse_saved_result"
                elif row["claimed"] is not None or task.status is TaskStatus.RUNNING:
                    conn.execute(
                        "DELETE FROM dedup WHERE run_id=? AND idempotency_key=?"
                        " AND kind='tool_call'",
                        (run_id, task.idempotency_key),
                    )
                    task.status = TaskStatus.QUEUED
                    action = "retry_without_saved_result"
                else:
                    continue
                if task.status is TaskStatus.QUEUED:
                    task.stop_reason = task.last_error = None
                task.updated_at = now
                self._update_task_row(conn, task)
                entry: dict[str, str | int] = {"task_id": task.task_id, "action": action}
                if row["requests"] is not None:
                    entry["recorded_requests"] = int(row["requests"])
                recovered.append(entry)
        return recovered

    # -- observations and documents --------------------------------------- #
    def record_observation(self, observation: ToolObservation,
                           documents: Sequence[DocumentVersion] = (),
                           texts: Mapping[str, str] | None = None,
                           checkpoint: Any | None = None,
                           claims: Sequence[Claim] = (), *,
                           inserted_claims: list[Claim] | None = None,
                           completed_task: QueryTask | None = None,
                           finished_task: QueryTask | None = None) -> int:
        """Commit the observation, originals, texts, claims, and checkpoint together.

        When supplied, completed_task is the updated task for this observation.
        It is committed with the result so a resumed dispatcher cannot see the
        result with the task still queued. Returns the number of newly inserted
        claims, and fills the optional claim receipt only after commit.
        """
        if finished_task is not None:
            if completed_task is not None:
                raise StoreError("only one completed task may be supplied")
            completed_task = finished_task
        if completed_task is not None and (
            completed_task.run_id != observation.run_id
            or completed_task.task_id != observation.task_id
            or completed_task.opportunity_id != observation.opportunity_id
        ):
            raise StoreError("completed task does not match the observation")
        texts = texts or {}
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO observations (run_id, observation_id, task_id, opportunity_id,"
                " status, created_at, payload) VALUES (?,?,?,?,?,?,?)",
                (observation.run_id, observation.observation_id, observation.task_id,
                 observation.opportunity_id, observation.status.value, observation.created_at,
                 _dumps(observation.to_dict())),
            )
            for doc in documents:
                payload = _dumps(doc.to_dict())
                conn.execute(
                    "INSERT OR REPLACE INTO documents (document_id, run_id, source_id, url, url_key, publisher,"
                    " source_family, publish_date, access_level, doc_type, content_fingerprint, payload)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (doc.document_id, doc.run_id, doc.source_id, doc.url, util.url_key(doc.url or doc.document_id),
                     doc.publisher, doc.source_family, doc.publish_date, doc.access_level.value,
                     doc.doc_type.value, doc.content_fingerprint, payload),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO document_origins (document_id, source_id, url, publisher, fetched_at)"
                    " VALUES (?,?,?,?,?)",
                    (doc.document_id, doc.source_id, doc.url, doc.publisher, doc.fetched_at),
                )
                if doc.document_id in texts:
                    self._write_text_and_index(conn, doc.document_id, texts[doc.document_id])
            inserted = [claim for claim in claims if self._insert_claim(conn, claim)]
            if checkpoint is not None:
                self._insert_checkpoint(conn, checkpoint)
            if completed_task is not None:
                if not self._update_task_row(conn, completed_task):
                    raise StoreError(f"task not found: {completed_task.task_id}")
                if observation.stop_reason != RC.P_DUPLICATE_TASK:
                    conn.execute(
                        "UPDATE tool_work SET pending_result=NULL WHERE run_id=? AND task_id=?",
                        (observation.run_id, observation.task_id),
                    )
        if inserted_claims is not None:
            inserted_claims.extend(inserted)
        return len(inserted)

    def upsert_document(self, doc: DocumentVersion, text: str | None = None) -> tuple[str, bool]:
        with self._tx() as conn:
            existing = conn.execute("SELECT document_id FROM documents WHERE document_id=?",
                                    (doc.document_id,)).fetchone()
            created = existing is None
            conn.execute(
                "INSERT OR REPLACE INTO documents (document_id, run_id, source_id, url, url_key, publisher,"
                " source_family, publish_date, access_level, doc_type, content_fingerprint, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc.document_id, doc.run_id, doc.source_id, doc.url, util.url_key(doc.url or doc.document_id),
                 doc.publisher, doc.source_family, doc.publish_date, doc.access_level.value,
                 doc.doc_type.value, doc.content_fingerprint, _dumps(doc.to_dict())),
            )
            conn.execute(
                "INSERT OR IGNORE INTO document_origins (document_id, source_id, url, publisher, fetched_at)"
                " VALUES (?,?,?,?,?)",
                (doc.document_id, doc.source_id, doc.url, doc.publisher, doc.fetched_at),
            )
            if text is not None:
                self._write_text_and_index(conn, doc.document_id, text)
        return doc.document_id, created

    def _write_text_and_index(self, conn: sqlite3.Connection, document_id: str, text: str) -> None:
        # policy: private phone numbers / personal e-mail never enter the ledger
        text = util.redact_pii(text)
        util.ensure_dir(self.documents_dir)
        path = self.documents_dir / f"{document_id}.txt"
        with _DOCUMENT_TEXT_LOCK:
            # Multiple opportunities can use the same content-addressed original.
            if not path.is_file() or path.read_bytes() != text.encode("utf-8"):
                util.write_text(path, text)
        conn.execute(
            "INSERT OR REPLACE INTO document_texts (document_id, text_path, text_chars, text_fingerprint)"
            " VALUES (?,?,?,?)",
            (document_id, str(path), len(text), util.sha256_text(text)),
        )

    def get_document(self, document_id: str) -> DocumentVersion:
        row = self._fetchone("SELECT payload FROM documents WHERE document_id=?", (document_id,))
        if row is None:
            raise StoreError(f"document not found: {document_id}")
        return DocumentVersion.from_dict(_loads(row["payload"]))

    def find_document(self, document_id: str) -> DocumentVersion | None:
        row = self._fetchone("SELECT payload FROM documents WHERE document_id=?", (document_id,))
        return DocumentVersion.from_dict(_loads(row["payload"])) if row else None

    def find_documents_by_url(self, run_id: str, url: str) -> list[DocumentVersion]:
        key = util.url_key(url)
        rows = self._fetchall(
            "SELECT payload FROM documents WHERE run_id=? AND url_key=?", (run_id, key))
        return [DocumentVersion.from_dict(_loads(r["payload"])) for r in rows]

    def find_document_by_fingerprint(self, run_id: str, fingerprint: str) -> DocumentVersion | None:
        row = self._fetchone(
            "SELECT payload FROM documents WHERE run_id=? AND content_fingerprint=? LIMIT 1",
            (run_id, fingerprint))
        return DocumentVersion.from_dict(_loads(row["payload"])) if row else None

    def list_documents(self, run_id: str) -> list[DocumentVersion]:
        rows = self._fetchall("SELECT payload FROM documents WHERE run_id=? ORDER BY document_id",
                                 (run_id,))
        return [DocumentVersion.from_dict(_loads(r["payload"])) for r in rows]

    def document_origins(self, document_id: str) -> list[dict]:
        rows = self._fetchall(
            "SELECT source_id, url, publisher, fetched_at FROM document_origins WHERE document_id=?",
            (document_id,))
        return [dict(r) for r in rows]

    def get_document_text(self, document_id: str) -> str | None:
        row = self._fetchone("SELECT text_path FROM document_texts WHERE document_id=?",
                                (document_id,))
        if row is None:
            return None
        path = Path(row["text_path"])
        with _DOCUMENT_TEXT_LOCK:
            return util.load_text(path) if path.exists() else None

    def get_verified_document_text(self, document_id: str) -> str:
        """Read a batch-local original and verify it against the saved fingerprint."""
        row = self._fetchone(
            "SELECT text_chars, text_fingerprint FROM document_texts WHERE document_id=?",
            (document_id,),
        )
        if row is None:
            raise StoreError(f"文档 {document_id} 缺少正文索引")
        root = self.documents_dir.resolve()
        path = (root / f"{document_id}.txt").resolve()
        if path.parent != root:
            raise StoreError(f"文档 {document_id} 的正文路径越出批次目录")
        try:
            with _DOCUMENT_TEXT_LOCK:
                text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise StoreError(f"文档 {document_id} 缺少可读取的批次内正文") from exc
        if len(text) != row["text_chars"] or util.sha256_text(text) != row["text_fingerprint"]:
            raise StoreError(f"文档 {document_id} 的正文与冻结指纹不一致")
        return text

    def list_document_texts(self, run_id: str) -> dict[str, str]:
        rows = self._fetchall(
            "SELECT t.document_id, t.text_path FROM document_texts t"
            " JOIN documents d ON d.document_id = t.document_id WHERE d.run_id=?", (run_id,))
        out: dict[str, str] = {}
        for row in rows:
            path = Path(row["text_path"])
            with _DOCUMENT_TEXT_LOCK:
                if path.exists():
                    out[row["document_id"]] = util.load_text(path)
        return out

    # -- claims and conflicts --------------------------------------------- #
    @staticmethod
    def _insert_claim(conn: sqlite3.Connection, claim: Claim) -> bool:
        try:
            cur = conn.execute(
                "INSERT INTO claims (run_id, claim_id, opportunity_id, entity_id, document_id,"
                " judgment_key, dimension, support, status, confidence, fact_class, created_at, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim.run_id, claim.claim_id, claim.opportunity_id, claim.entity_id, claim.document_id,
                 claim.judgment_key, claim.dimension.value, claim.support.value, claim.status.value,
                 "", claim.fact_class, claim.created_at, _dumps(claim.to_dict())),
            )
            return cur.rowcount > 0
        except sqlite3.IntegrityError:
            return False

    def add_claim(self, claim: Claim) -> bool:
        """Insert a claim; returns False when the same evidence already exists."""
        with self._lock:
            return self._insert_claim(self.conn, claim)

    def add_claims(self, claims: Sequence[Claim], *, inserted_claims: list[Claim] | None = None) -> int:
        """Return the count and optionally the rows actually added by this commit."""
        with self._tx() as conn:
            inserted = [claim for claim in claims if self._insert_claim(conn, claim)]
        if inserted_claims is not None:
            inserted_claims.extend(inserted)
        return len(inserted)

    def unread_observations(self, run_id: str, opportunity_id: str) -> list[ToolObservation]:
        """Observations whose documents exist but which never produced evidence.

        Used by the resume path: an interrupted run may have committed an
        observation and then crashed before reading/verifying it.
        """
        rows = self._fetchall(
            "SELECT payload FROM observations WHERE run_id=? AND opportunity_id=? ORDER BY created_at",
            (run_id, opportunity_id))
        out: list[ToolObservation] = []
        for row in rows:
            data = _loads(row["payload"])
            if data.get("read_at"):
                continue
            observation = ToolObservation.from_dict(data)
            if not observation.document_ids:
                continue
            if observation.actual_params.get("verification_deferred"):
                out.append(observation)
                continue
            placeholders = ",".join("?" for _ in observation.document_ids)
            found = self._fetchone(
                "SELECT 1 FROM claims WHERE run_id=? AND opportunity_id=? AND document_id IN ("
                + placeholders + ") LIMIT 1",
                (run_id, opportunity_id, *observation.document_ids))
            if found is None:
                out.append(observation)
        return out

    def mark_observation_read(self, run_id: str, observation_id: str, *,
                              now: str, article_reading: dict | None = None) -> None:
        """Mark a committed observation as read/verified (resume idempotency)."""
        row = self._fetchone("SELECT payload FROM observations WHERE run_id=? AND observation_id=?",
                                (run_id, observation_id))
        if row is None:
            return
        data = _loads(row["payload"])
        if data.get("read_at"):
            return
        data["read_at"] = now
        if article_reading:
            data["article_reading"] = article_reading
        with self._tx() as conn:
            conn.execute("UPDATE observations SET payload=? WHERE run_id=? AND observation_id=?",
                         (_dumps(data), run_id, observation_id))

    def find_conflict(self, conflict_id: str, run_id: str | None = None) -> Conflict | None:
        if run_id:
            row = self._fetchone("SELECT payload FROM conflicts WHERE run_id=? AND conflict_id=?",
                                    (run_id, conflict_id))
        else:
            row = self._fetchone("SELECT payload FROM conflicts WHERE conflict_id=?",
                                    (conflict_id,))
        return _conflict_from_dict(_loads(row["payload"])) if row else None

    def reset_failed_tasks(self, run_id: str, opportunity_id: str, *, max_attempts: int = 2) -> int:
        """Re-queue failed tasks with attempts below the retry cap (resume path)."""
        tasks = self.list_tasks(opportunity_id, run_id, status="failed")
        count = 0
        for task in tasks:
            if int(task.attempts or 0) >= max_attempts:
                continue
            task.status = task.status.__class__("queued")
            task.last_error = None
            task.updated_at = util.utc_now_iso()
            self.update_task(task)
            count += 1
        return count

    def list_observations(self, run_id: str, opportunity_id: str | None = None) -> list[ToolObservation]:
        sql = "SELECT payload FROM observations WHERE run_id=?"
        params: list[Any] = [run_id]
        if opportunity_id:
            sql += " AND opportunity_id=?"
            params.append(opportunity_id)
        sql += " ORDER BY created_at"
        rows = self._fetchall(sql, params)
        return [ToolObservation.from_dict(_loads(r["payload"])) for r in rows]

    def next_opportunity_seq(self, run_id: str, entity_id: str) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) FROM opportunities WHERE run_id=? AND entity_id=?",
            (run_id, entity_id))
        return int(row[0] if row else 0) + 1

    def resolve_conflict(self, run_id: str, conflict_id: str, *,
                         keep_claim_ids: Sequence[str], reviewer: str, reason: str,
                         now: str) -> bool:
        """Record a human adjudication and restore the kept claims.

        The rejected side is moved to ``rejected`` (never silently deleted); the
        resolution, reviewer and reason stay on the conflict record.
        """
        row = self._fetchone("SELECT payload FROM conflicts WHERE run_id=? AND conflict_id=?",
                                (run_id, conflict_id))
        if row is None:
            return False
        data = _loads(row["payload"])
        keep = {str(cid) for cid in keep_claim_ids}
        for claim_id in data.get("claim_ids", ()):
            claim = self.find_claim(claim_id, run_id)
            if claim is None:
                continue
            if claim_id in keep:
                claim.status = claim.status.__class__("accepted")
                claim.reason_code = "OK_ACCEPTED"
                claim.reasons = tuple(r for r in claim.reasons if r not in ("R_CONFLICT",))
            else:
                claim.status = claim.status.__class__("rejected")
                claim.reason_code = "R_CONFLICT"
            self.update_claim(claim)
        data["status"] = "resolved"
        data["resolution"] = reason
        data["reviewer"] = reviewer
        data["resolution_reason"] = reason
        data["resolved_at"] = now
        with self._tx() as conn:
            conn.execute("UPDATE conflicts SET status=?, payload=? WHERE run_id=? AND conflict_id=?",
                         ("resolved", _dumps(data), run_id, conflict_id))
        return True

    def update_claim(self, claim: Claim) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE claims SET status=?, payload=? WHERE run_id=? AND claim_id=?",
                         (claim.status.value, _dumps(claim.to_dict()),
                          claim.run_id, claim.claim_id))

    def get_claim(self, claim_id: str, run_id: str | None = None) -> Claim:
        if run_id:
            row = self._fetchone("SELECT payload FROM claims WHERE run_id=? AND claim_id=?",
                                    (run_id, claim_id))
        else:
            row = self._fetchone("SELECT payload FROM claims WHERE claim_id=?", (claim_id,))
        if row is None:
            raise StoreError(f"claim not found: {claim_id}")
        return Claim.from_dict(_loads(row["payload"]))

    def find_claim(self, claim_id: str, run_id: str | None = None) -> Claim | None:
        if run_id:
            row = self._fetchone("SELECT payload FROM claims WHERE run_id=? AND claim_id=?",
                                    (run_id, claim_id))
        else:
            row = self._fetchone("SELECT payload FROM claims WHERE claim_id=?", (claim_id,))
        return Claim.from_dict(_loads(row["payload"])) if row else None

    def list_claims(self, opportunity_id: str, run_id: str | None = None,
                    status: str | None = None) -> list[Claim]:
        sql = "SELECT payload FROM claims WHERE opportunity_id=?"
        params: list[Any] = [opportunity_id]
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at, claim_id"
        return [Claim.from_dict(_loads(r["payload"])) for r in self._fetchall(sql, params)]

    def list_claims_by_run(self, run_id: str, status: str | None = None) -> list[Claim]:
        sql = "SELECT payload FROM claims WHERE run_id=?"
        params: list[Any] = [run_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY opportunity_id, created_at, claim_id"
        return [Claim.from_dict(_loads(r["payload"])) for r in self._fetchall(sql, params)]

    def find_claim_by_evidence(self, run_id: str, opportunity_id: str, judgment_key: str,
                               document_id: str, quote: str) -> Claim | None:
        row = self._fetchone(
            "SELECT payload FROM claims WHERE run_id=? AND opportunity_id=? AND judgment_key=?"
            " AND document_id=? AND json_extract(payload, '$.quote')=?",
            (run_id, opportunity_id, judgment_key, document_id, quote))
        return Claim.from_dict(_loads(row["payload"])) if row else None

    def add_conflict(self, conflict: Conflict) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO conflicts (run_id, conflict_id, opportunity_id, judgment_key, status, payload)"
                " VALUES (?,?,?,?,?,?)",
                (conflict.run_id, conflict.conflict_id, conflict.opportunity_id, conflict.judgment_key,
                 conflict.status, _dumps(conflict.to_dict())),
            )

    def list_conflicts(self, opportunity_id: str, run_id: str | None = None,
                       status: str | None = None) -> list[Conflict]:
        sql = "SELECT payload FROM conflicts WHERE opportunity_id=?"
        params: list[Any] = [opportunity_id]
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY conflict_id"
        rows = self._fetchall(sql, params)
        return [_conflict_from_dict(_loads(r["payload"])) for r in rows]

    # -- scores / snapshots / gaps ---------------------------------------- #
    def save_score(self, score: OpportunityScore) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO scores (run_id, opportunity_id, score_id, track, tier, computed_at, payload)"
                " VALUES (?,?,?,?,?,?,?)",
                (score.run_id, score.opportunity_id, score.score_id, score.track.value,
                 score.tier.value if score.tier else None, score.computed_at, _dumps(score.to_dict())),
            )

    def get_score(self, opportunity_id: str, run_id: str | None = None) -> OpportunityScore | None:
        run_filter = " AND run_id=?" if run_id else ""
        params = [opportunity_id] + ([run_id] if run_id else [])
        row = self._fetchone(
            "SELECT payload FROM scores WHERE opportunity_id=?" + run_filter +
            " ORDER BY computed_at DESC, rowid DESC LIMIT 1", params)
        return OpportunityScore.from_dict(_loads(row["payload"])) if row else None

    def list_scores(self, run_id: str) -> list[OpportunityScore]:
        rows = self._fetchall(
            "SELECT payload FROM scores WHERE run_id=? ORDER BY computed_at, rowid", (run_id,))
        return [OpportunityScore.from_dict(_loads(r["payload"])) for r in rows]

    def save_snapshot(self, snapshot: Snapshot) -> None:
        with self._tx() as conn:
            digest = self.frozen_view_digest(snapshot.run_id)
            snapshot.payload["view_digest_v2"] = digest
            snapshot.snapshot_id = util.make_id(
                "SN", snapshot.run_id, snapshot.evidence_digest, snapshot.config_digest, digest)
            conn.execute("INSERT OR REPLACE INTO snapshots (run_id, snapshot_id, created_at, payload)"
                         " VALUES (?,?,?,?)",
                         (snapshot.run_id, snapshot.snapshot_id, snapshot.created_at, _dumps(snapshot.to_dict())))

    def get_snapshot(self, snapshot_id: str, run_id: str | None = None) -> Snapshot:
        if run_id:
            row = self._fetchone("SELECT payload FROM snapshots WHERE run_id=? AND snapshot_id=?",
                                    (run_id, snapshot_id))
        else:
            row = self._fetchone("SELECT payload FROM snapshots WHERE snapshot_id=?",
                                    (snapshot_id,))
        if row is None:
            raise StoreError(f"snapshot not found: {snapshot_id}")
        data = _loads(row["payload"])
        return Snapshot(snapshot_id=data["snapshot_id"], run_id=data["run_id"],
                        created_at=data["created_at"], config_digest=data["config_digest"],
                        evidence_digest=data["evidence_digest"], payload=data.get("payload", {}))

    def latest_snapshot(self, run_id: str) -> Snapshot | None:
        row = self._fetchone(
            "SELECT snapshot_id FROM snapshots WHERE run_id=?"
            " ORDER BY created_at DESC, snapshot_id DESC LIMIT 1",
            (run_id,),
        )
        return self.get_snapshot(row["snapshot_id"]) if row else None

    def save_gaps(self, gaps: Sequence[Gap]) -> None:
        with self._tx() as conn:
            for gap in gaps:
                conn.execute(
                    "INSERT OR REPLACE INTO gaps (run_id, gap_id, opportunity_id, status, priority, payload)"
                    " VALUES (?,?,?,?,?,?)",
                    (gap.run_id, gap.gap_id, gap.opportunity_id, gap.status, gap.priority,
                     _dumps(gap.to_dict())),
                )

    def list_gaps(self, opportunity_id: str | None = None, run_id: str | None = None,
                  status: str | None = "open") -> list[Gap]:
        clauses = [_CURRENT_GAP_FILTER]
        params: list[Any] = []
        if opportunity_id:
            clauses.append("opportunity_id=?")
            params.append(opportunity_id)
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        sql = "SELECT payload FROM gaps WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority DESC, gap_id"
        return [Gap.from_dict(_loads(r["payload"])) for r in self._fetchall(sql, params)]

    def close_gaps(self, opportunity_id: str, run_id: str | None = None) -> int:
        """Close open gaps before a fresh gap set is written (idempotent)."""
        gaps = self.list_gaps(opportunity_id, run_id=run_id, status="open")
        if not gaps:
            return 0
        updated = []
        for gap in gaps:
            gap.status = "closed"
            updated.append(gap)
        self.save_gaps(updated)
        return len(updated)

    # -- checkpoints ------------------------------------------------------ #
    def _insert_checkpoint(self, conn: sqlite3.Connection, checkpoint: Any) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO checkpoints (run_id, checkpoint_id, opportunity_id, stage, created_at, payload)"
            " VALUES (?,?,?,?,?,?)",
            (checkpoint.run_id, checkpoint.checkpoint_id, checkpoint.opportunity_id, checkpoint.stage,
             checkpoint.created_at, _dumps(checkpoint.to_dict())),
        )

    def save_checkpoint(self, checkpoint: Any) -> None:
        with self._tx() as conn:
            self._insert_checkpoint(conn, checkpoint)

    def set_event_bus(self, bus: Any | None) -> None:
        """Attach an optional event bus; publish happens only after audit commit."""
        self.event_bus = bus

    def get_checkpoint(self, run_id: str, checkpoint_id: str) -> dict[str, Any] | None:
        """Read an exact checkpoint without advancing the opportunity cursor."""
        row = self._fetchone(
            "SELECT payload FROM checkpoints WHERE run_id=? AND checkpoint_id=?",
            (run_id, checkpoint_id),
        )
        return _loads(row["payload"]) if row else None

    def get_last_checkpoint(self, run_id: str, opportunity_id: str) -> dict | None:
        # Several stages can commit within one clock tick; keep their write order.
        row = self._fetchone(
            "SELECT payload FROM checkpoints WHERE run_id=? AND opportunity_id=?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (run_id, opportunity_id))
        return _loads(row["payload"]) if row else None

    def round_execution_refs(
        self, run_id: str, opportunity_id: str, round_index: int,
    ) -> dict[str, list[str]]:
        """Return committed primary collection results in their write order."""
        rows = self._fetchall(
            "SELECT payload FROM checkpoints WHERE run_id=? AND opportunity_id=?"
            " AND json_extract(payload, '$.state.round_index')=?"
            " AND json_type(payload, '$.state.round_execution')='object'"
            " ORDER BY rowid",
            (run_id, opportunity_id, round_index),
        )
        refs: dict[str, list[str]] = {}
        for row in rows:
            record = _loads(row["payload"])["state"]["round_execution"]
            refs[record["observation_id"]] = record["document_ids"]
        return refs

    # -- audit ------------------------------------------------------------ #
    def log_event(self, run_id: str, stage: str, event_type: Any, payload: Mapping[str, Any],
                  *, opportunity_id: str | None = None, task_id: str | None = None,
                  now: str | None = None, event_id: str | None = None,
                  publish: bool = True) -> str:
        """Append an audit event; publish it to the optional event bus after commit.

        ``event_type`` must be a registered :class:`EventType` (string enum) so
        typo-prone free-form event names cannot leak into the audit/UI contract.
        Never stores chain-of-thought or credentials.
        """
        from .events import EventType
        event_type_value = EventType.coerce(event_type).value
        with self._tx() as conn:
            if not event_id:
                seq = self._next_seq(conn, run_id, "audit", "global")
                event_id = util.format_seq_id("A", seq, 6)
            entry = {
                "event_id": event_id,
                "run_id": run_id,
                "opportunity_id": opportunity_id,
                "task_id": task_id,
                "stage": stage,
                "event_type": event_type_value,
                "payload": dict(payload),
                "created_at": now or util.utc_now_iso(),
            }
            conn.execute(
                "INSERT INTO audit (event_id, run_id, opportunity_id, task_id, stage, event_type, created_at, payload)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (event_id, run_id, opportunity_id, task_id, stage, event_type_value,
                 entry["created_at"], _dumps(entry)),
            )
        bus = self.event_bus if publish else None
        if bus is not None:
            try:
                from .events import Event
                bus.publish(Event.from_mapping(entry))
            except Exception as exc:
                # Observers must never break persistence/research.
                _logger.debug("audit event publish failed: %s", exc)
        return event_id

    def list_event_rows(self, run_id: str, *, since_seq: int = 0,
                         limit: int | None = None) -> list[dict]:
        """Structured audit rows for the machine-readable run journal."""
        sql = ("SELECT seq, event_id, run_id, opportunity_id, task_id, stage,"
               " event_type, created_at, payload FROM audit"
               " WHERE run_id=? AND seq>=? ORDER BY seq")
        params: list[Any] = [run_id, int(since_seq)]
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(row) for row in self._fetchall(sql, params)]

    def list_events(self, run_id: str, limit: int | None = None, *,
                    opportunity_id: str | None = None, event_type: str | None = None) -> list[dict]:
        sql = "SELECT payload FROM audit WHERE run_id=?"
        params: list[Any] = [run_id]
        if opportunity_id is not None:
            sql += " AND opportunity_id=?"
            params.append(opportunity_id)
        if event_type is not None:
            sql += " AND event_type=?"
            params.append(event_type)
        sql += " ORDER BY seq"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return [_loads(r["payload"]) for r in self._fetchall(sql, params)]

    def external_request_activity(
        self, run_id: str, opportunity_id: str,
    ) -> tuple[dict[str, int], frozenset[str]]:
        """Return sent requests per task and providers with a confirmed HTTP refusal.

        A provider refusal requires matching external start and response records
        with the provider stamped by its search transport. Legacy start records
        still establish a send even when they have no provider metadata.
        """
        rows = self._fetchall(
            "SELECT task_id, event_type, payload FROM audit WHERE run_id=? AND opportunity_id=?"
            " AND task_id IS NOT NULL AND event_type IN"
            " ('upstream_request_started','upstream_request_finished')",
            (run_id, opportunity_id),
        )
        starts = {}
        refusals = []
        for row in rows:
            payload = _loads(row["payload"]).get("payload", {})
            if payload.get("resource") != "external" or not payload.get("request_id"):
                continue
            key = (row["task_id"], payload["request_id"])
            provider = payload.get("search_provider")
            if row["event_type"] == "upstream_request_started":
                starts[key] = provider
            elif (provider and payload.get("sent") is True and payload.get("responded") is True
                  and payload.get("status") in {401, 403}):
                refusals.append((key, provider))
        counts = Counter(task_id for task_id, _ in starts)
        return dict(counts), frozenset(provider for key, provider in refusals
                                       if starts.get(key) == provider)

    # -- budget / sequences ----------------------------------------------- #
    @staticmethod
    def _increment_budget(conn: sqlite3.Connection, run_id: str, scope_id: str,
                          counter: str, amount: int) -> None:
        conn.execute(
            "INSERT INTO budget (run_id, scope_id, counter, value) VALUES (?,?,?,?)"
            " ON CONFLICT (run_id, scope_id, counter) DO UPDATE SET value=value+excluded.value",
            (run_id, scope_id, counter, amount),
        )

    def add_budget(self, run_id: str, scope_id: str, counter: str, amount: int = 1, *,
                   task_id: str = "") -> int:
        with self._tx() as conn:
            self._increment_budget(conn, run_id, scope_id, counter, int(amount))
            if task_id and counter == "requests":
                self._record_task_request(conn, run_id, task_id, int(amount))
            row = conn.execute(
                "SELECT value FROM budget WHERE run_id=? AND scope_id=? AND counter=?",
                (run_id, scope_id, counter)).fetchone()
            return int(row["value"])

    @staticmethod
    def _record_task_request(
        conn: sqlite3.Connection, run_id: str, task_id: str, amount: int,
    ) -> None:
        conn.execute(
            "INSERT INTO tool_work (run_id, task_id, requests) VALUES (?,?,?)"
            " ON CONFLICT (run_id, task_id) DO UPDATE SET requests=requests+excluded.requests",
            (run_id, task_id, amount),
        )

    @staticmethod
    def _request_usage(
        conn: sqlite3.Connection, run_id: str, opportunity_id: str,
    ) -> tuple[int, int]:
        row = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN scope_id=? THEN value ELSE 0 END), 0),"
            " COALESCE(SUM(value), 0) FROM budget WHERE run_id=? AND counter='requests'",
            (opportunity_id, run_id),
        ).fetchone()
        return row[0], row[1]

    def reserve_first_requests(
        self, run_id: str, candidates: Mapping[str, Sequence[str]], *,
        opportunity_limit: int | None, run_limit: int | None,
    ) -> None:
        """Refresh admitted scopes atomically. Split a tight balance in card order by scope."""
        if not candidates:
            return
        with self._tx() as conn:
            conn.executemany(
                "DELETE FROM first_request_reservations WHERE run_id=? AND opportunity_id=?",
                ((run_id, oid) for oid in candidates),
            )
            queues = {}
            used_run = 0
            for oid, cards in candidates.items():
                used, used_run = self._request_usage(conn, run_id, oid)
                room = max(0, opportunity_limit - used) if opportunity_limit is not None else None
                queues[oid] = deque(list(dict.fromkeys(cards))[:room])
            protected = conn.execute(
                "SELECT COUNT(*) FROM first_request_reservations WHERE run_id=?", (run_id,),
            ).fetchone()[0]
            room = (max(0, run_limit - used_run - protected) if run_limit is not None
                    else sum(map(len, queues.values())))
            rows = []
            while room and queues:
                for oid, cards in list(queues.items()):
                    if cards:
                        rows.append((run_id, oid, cards.popleft()))
                        room -= 1
                    if not cards:
                        del queues[oid]
                    if not room:
                        break
            conn.executemany(
                "INSERT INTO first_request_reservations VALUES (?,?,?)", rows,
            )

    def release_first_requests(self, run_id: str, opportunity_id: str | None = None) -> None:
        """Release unused allowances at a scope boundary or when taking over a stopped batch."""
        with self._tx() as conn:
            if opportunity_id is None:
                conn.execute("DELETE FROM first_request_reservations WHERE run_id=?", (run_id,))
            else:
                conn.execute(
                    "DELETE FROM first_request_reservations WHERE run_id=? AND opportunity_id=?",
                    (run_id, opportunity_id),
                )

    def has_first_request(self, task: QueryTask) -> bool:
        row = self._fetchone(
            "SELECT 1 FROM first_request_reservations"
            " WHERE run_id=? AND opportunity_id=? AND card_id=?",
            (task.run_id, task.opportunity_id, task.card_id),
        )
        return row is not None

    def charge_tool_request(
        self, task: QueryTask, *, opportunity_limit: int | None, run_limit: int | None,
        reserve: int = 0, protect_first: bool = False, first_card: str = "",
        paper_read_reserve: int = 0,
    ) -> bool:
        """Spend one request across both scopes and consume its first allowance if applicable."""
        run_id, oid = task.run_id, task.opportunity_id
        with self._tx() as conn:
            used, run_used = self._request_usage(conn, run_id, oid)
            scope_reserve = batch_reserve = reserve
            if protect_first:
                scope_reserve, batch_reserve = conn.execute(
                    "SELECT COUNT(CASE WHEN opportunity_id=? THEN 1 END), COUNT(*)"
                    " FROM first_request_reservations WHERE run_id=?",
                    (oid, run_id),
                ).fetchone()
                if first_card:
                    allowance = conn.execute(
                        "SELECT 1 FROM first_request_reservations"
                        " WHERE run_id=? AND opportunity_id=? AND card_id=?",
                        (run_id, oid, first_card),
                    ).fetchone()
                    if allowance is None:
                        return False
                    scope_reserve -= 1
                    batch_reserve -= 1
            scope_reserve += paper_read_reserve
            batch_reserve += paper_read_reserve
            if opportunity_limit is not None and used + scope_reserve + 1 > opportunity_limit:
                return False
            if run_limit is not None and run_used + batch_reserve + 1 > run_limit:
                return False
            if protect_first and first_card:
                conn.execute(
                    "DELETE FROM first_request_reservations"
                    " WHERE run_id=? AND opportunity_id=? AND card_id=?",
                    (run_id, oid, first_card),
                )
            self._increment_budget(conn, run_id, oid, "requests", 1)
            self._record_task_request(conn, run_id, task.task_id, 1)
            return True

    def refund_unsent_tool_request(self, task: QueryTask, *, first_card: str = "") -> None:
        """Return a charge when the transport gate proves it did not send the request."""
        with self._tx() as conn:
            self._increment_budget(conn, task.run_id, task.opportunity_id, "requests", -1)
            self._record_task_request(conn, task.run_id, task.task_id, -1)
            if first_card:
                conn.execute(
                    "INSERT OR IGNORE INTO first_request_reservations VALUES (?,?,?)",
                    (task.run_id, task.opportunity_id, first_card),
                )

    def budget_used(self, run_id: str, scope_id: str | None = None) -> dict[str, int]:
        if scope_id:
            rows = self._fetchall("SELECT counter, value FROM budget WHERE run_id=? AND scope_id=?",
                                     (run_id, scope_id))
            return {r["counter"]: int(r["value"]) for r in rows}
        rows = self._fetchall(
            "SELECT counter, SUM(value) AS v FROM budget WHERE run_id=? GROUP BY counter",
            (run_id,),
        )
        return {r["counter"]: int(r["v"]) for r in rows}

    def next_seq(self, run_id: str, kind: str, scope: str) -> int:
        with self._tx() as conn:
            return self._next_seq(conn, run_id, kind, scope)

    @staticmethod
    def _next_seq(conn: sqlite3.Connection, run_id: str, kind: str, scope: str) -> int:
        conn.execute(
            "INSERT INTO seqs (run_id, kind, scope, value) VALUES (?,?,?,1)"
            " ON CONFLICT (run_id, kind, scope) DO UPDATE SET value=value+1",
            (run_id, kind, scope),
        )
        row = conn.execute("SELECT value FROM seqs WHERE run_id=? AND kind=? AND scope=?",
                           (run_id, kind, scope)).fetchone()
        return int(row["value"])

    # -- introspection ---------------------------------------------------- #
    def count_observations(self, run_id: str, opportunity_id: str) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) FROM observations WHERE run_id=? AND opportunity_id=?",
            (run_id, opportunity_id),
        )
        return int(row[0])

    def counts(self, run_id: str) -> dict[str, int]:
        def one(sql: str, *params) -> int:
            row = self._fetchone(sql, params)
            return int(row[0]) if row else 0

        return {
            "entities": one("SELECT COUNT(*) FROM entities WHERE run_id=?", run_id),
            "opportunities": one("SELECT COUNT(*) FROM opportunities WHERE run_id=?", run_id),
            "tasks": one("SELECT COUNT(*) FROM query_tasks WHERE run_id=?", run_id),
            "observations": one("SELECT COUNT(*) FROM observations WHERE run_id=?", run_id),
            "documents": one("SELECT COUNT(*) FROM documents WHERE run_id=?", run_id),
            "claims": one("SELECT COUNT(*) FROM claims WHERE run_id=?", run_id),
            "accepted_claims": one("SELECT COUNT(*) FROM claims WHERE run_id=? AND status='accepted'", run_id),
            "conflicts": one("SELECT COUNT(*) FROM conflicts WHERE run_id=?", run_id),
            "scores": one("SELECT COUNT(*) FROM scores WHERE run_id=?", run_id),
            "gaps_open": one(f"SELECT COUNT(*) FROM gaps WHERE run_id=? AND status='open' AND {_CURRENT_GAP_FILTER}", run_id),
            "audit_events": one("SELECT COUNT(*) FROM audit WHERE run_id=?", run_id),
        }

    def evidence_digest(self, run_id: str) -> str:
        rows = self._fetchall(
            "SELECT claim_id, document_id, judgment_key, fact_class, status, confidence, payload"
            " FROM claims WHERE run_id=? ORDER BY claim_id", (run_id,))
        payload = []
        for row in rows:
            data = _loads(row["payload"])
            entry = {
                "claim_id": row["claim_id"],
                "document_id": row["document_id"],
                "judgment_key": row["judgment_key"],
                "fact_class": row["fact_class"],
                "status": row["status"],
                "quote": data.get("quote", ""),
            }
            if row["confidence"]:
                entry["confidence"] = row["confidence"]
            payload.append(entry)
        return util.digest_obj(payload)

    def frozen_view_digest(self, run_id: str, *, version: int = 2) -> str:
        """Bind business records, without host refresh times, to a frozen batch."""
        tables = {
            "receipts": "run_id", "entities": "entity_id", "opportunities": "opportunity_id",
            "query_tasks": "task_id", "observations": "observation_id", "documents": "document_id",
            "claims": "claim_id", "conflicts": "conflict_id", "scores": "score_id", "gaps": "gap_id",
        }
        payload = {table: [row["payload"] for row in self._fetchall(
            f"SELECT payload FROM {table} WHERE run_id=? ORDER BY {key}", (run_id,),
        )] for table, key in tables.items()}
        if version == 2:
            # A resumed partial opportunity may recompute an identical score later.
            for table, field in (("opportunities", "updated_at"), ("scores", "computed_at")):
                records = [_loads(row) for row in payload[table]]
                for record in records:
                    record.pop(field, None)
                payload[table] = records
        run = self.get_run(run_id).to_dict()
        run.pop("status", None)  # publication changes the lifecycle label, not the frozen view
        payload["run"] = run
        payload["document_texts"] = [tuple(row) for row in self._fetchall(
            "SELECT t.document_id, t.text_chars, t.text_fingerprint FROM document_texts t"
            " JOIN documents d ON d.document_id=t.document_id WHERE d.run_id=? ORDER BY t.document_id",
            (run_id,),
        )]
        return util.digest_obj(payload)

    def config_digest(self, run_id: str) -> str:
        run = self.get_run(run_id)
        return run.config_digest

    def integrity_check(self) -> dict[str, Any]:
        conn = self.conn
        quick = conn.execute("PRAGMA quick_check").fetchone()
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        return {
            "quick_check": quick[0] if quick else "unknown",
            "schema_version": meta.get("schema_version"),
            "tables": [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()],
        }


def _conflict_from_dict(data: Mapping[str, Any]) -> Conflict:
    return Conflict(
        conflict_id=data["conflict_id"], run_id=data["run_id"],
        opportunity_id=data["opportunity_id"], judgment_key=data["judgment_key"],
        claim_ids=tuple(data.get("claim_ids", ())), status=data.get("status", "open"),
        resolution=data.get("resolution", ""),
        reviewer=data.get("reviewer", ""),
        resolution_reason=data.get("resolution_reason", ""),
        created_at=data.get("created_at", ""), resolved_at=data.get("resolved_at", ""),
    )


def open_store(path: str | Path) -> Store:
    return Store(path).connect()


def document_id_for(run_id: str, fingerprint: str, url: str = "") -> str:
    base = fingerprint or util.url_key(url) or "empty"
    return util.make_id("D", run_id, base)
