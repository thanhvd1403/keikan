"""Durable agent sessions and message logs.

Adapted from OpenCode's session storage and runner design (anomalyco/opencode,
MIT; see THIRD_PARTY_NOTICES.md): a session row plus an ordered message history
in SQLite, stable session IDs, child sessions for subagents, durable tool-call
results, and reloading persisted history before the next provider turn so an
interrupted conversation continues instead of starting over.

Reference files at tag v1.19.4:
  packages/core/src/session/sql.ts
  packages/core/src/session/store.ts
  packages/core/src/session/runner/llm.ts
  packages/core/src/session/runner/to-llm-message.ts
  packages/opencode/src/session/session.ts
  packages/opencode/src/session/message-v2.ts

The deliberate difference from OpenCode's V2 event-sourced store is scale: keikan
has one worker and one SQLite file, so messages are stored as their exact
OpenAI-compatible JSON payloads with a small `meta` column for finish reasons,
compaction markers and interrupted-tool markers. The full log is append-only;
context compaction adds a checkpoint row with `meta.compaction`, and the active
context is rebuilt from the latest checkpoint plus later rows (OpenCode's
filterCompacted behaviour), while older rows stay inspectable for logs.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from ..llm.wire import new_session_id

log = logging.getLogger("keikan.agent.session")

STATUSES = ("running", "completed", "budget", "interrupted", "error", "cancelled")
ROOT_RESUMABLE = ("running", "budget", "interrupted", "error")
CHILD_RESUMABLE = ("running", "budget", "interrupted")
MESSAGE_ROLES = ("system", "user", "assistant", "tool")


@dataclass
class SessionRecord:
    id: str
    job_id: int | None
    parent_id: str | None
    purpose: str
    agent: str | None
    title: str
    model: str | None
    work_dir: str | None
    status: str
    resume_count: int = 0
    metadata: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cached: int = 0
    tokens_cached_write: int = 0
    last_error: str | None = None
    created_at: int = 0
    updated_at: int = 0

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SessionRecord":
        try:
            meta = json.loads(row["metadata"]) if row["metadata"] else {}
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        return cls(
            id=row["id"], job_id=row["job_id"], parent_id=row["parent_id"],
            purpose=row["purpose"], agent=row["agent"], title=row["title"] or "",
            model=row["model"], work_dir=row["work_dir"], status=row["status"],
            resume_count=int(row["resume_count"] or 0), metadata=meta,
            cost_usd=float(row["cost_usd"] or 0),
            tokens_in=int(row["tokens_in"] or 0), tokens_out=int(row["tokens_out"] or 0),
            tokens_cached=int(row["tokens_cached"] or 0),
            tokens_cached_write=int(row["tokens_cached_write"] or 0),
            last_error=row["last_error"],
            created_at=int(row["created_at"] or 0),
            updated_at=int(row["updated_at"] or 0),
        )


def _now() -> int:
    return int(time.time() * 1000)


def _run(conn: sqlite3.Connection, fn):
    """Execute a short write transaction on this connection.

    Connections from db.connect() are autocommit unless the caller already opened
    db.tx(); in that case leave the surrounding transaction to its owner.
    """
    if conn.in_transaction:
        return fn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        value = fn()
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
        return value


class SessionStore:
    """One SQLite-backed store for sessions and their message logs."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------ sessions
    def create(self, *, purpose: str, agent: str | None = None,
               title: str = "", job_id: int | None = None,
               parent_id: str | None = None, model: str | None = None,
               work_dir: str | None = None, system: str = "", task: str | None = None,
               metadata: dict | None = None, session_id: str | None = None) -> SessionRecord:
        sid = session_id or new_session_id()
        now = _now()
        meta = dict(metadata or {})

        def write():
            self.conn.execute(
                """
                INSERT INTO sessions (id, job_id, parent_id, purpose, agent, title, model,
                                      work_dir, status, metadata, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)
                """,
                (sid, job_id, parent_id, purpose, agent, title[:300], model, work_dir,
                 json.dumps(meta, ensure_ascii=False, default=str) if meta else None,
                 now, now),
            )
            if system:
                self._insert_message(sid, {"role": "system", "content": system}, None, now)
            if task is not None:
                self._insert_message(sid, {"role": "user", "content": task}, None, now)
            return self.get(sid)

        return _run(self.conn, write)

    def get(self, session_id: str) -> SessionRecord | None:
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return SessionRecord.from_row(row) if row else None

    def require(self, session_id: str) -> SessionRecord:
        rec = self.get(session_id)
        if rec is None:
            raise KeyError(f"session not found: {session_id}")
        return rec

    def resumable(self, *, job_id: int | None, purpose: str,
                  agent: str | None = None, parent_id: str | None = None,
                  statuses: tuple[str, ...] = ROOT_RESUMABLE) -> SessionRecord | None:
        """Latest session for this job/purpose that can be continued."""
        marks = ",".join("?" for _ in statuses)
        sql = (f"SELECT * FROM sessions WHERE purpose = ? AND status IN ({marks}) "
               "AND (parent_id IS ?)")
        args: list[Any] = [purpose, *statuses, parent_id]
        if job_id is None:
            sql += " AND job_id IS NULL"
        else:
            sql += " AND job_id = ?"
            args.append(job_id)
        if agent is not None:
            sql += " AND agent = ?"
            args.append(agent)
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT 1"
        row = self.conn.execute(sql, args).fetchone()
        return SessionRecord.from_row(row) if row else None

    def children(self, parent_id: str) -> list[SessionRecord]:
        rows = self.conn.execute(
            "SELECT * FROM sessions WHERE parent_id = ? ORDER BY created_at, rowid",
            (parent_id,)).fetchall()
        return [SessionRecord.from_row(r) for r in rows]

    def list(self, *, job_id: int | None = None, limit: int = 100) -> list[dict]:
        args: list[Any] = []
        where = ""
        if job_id is not None:
            where = "WHERE s.job_id = ?"
            args.append(job_id)
        args.append(max(1, int(limit)))
        rows = self.conn.execute(
            f"""
            SELECT s.*, (SELECT COUNT(*) FROM session_messages m
                         WHERE m.session_id = s.id) AS message_count
            FROM sessions s {where}
            ORDER BY s.updated_at DESC, s.rowid DESC LIMIT ?
            """, args).fetchall()
        out = []
        for row in rows:
            item = dict(SessionRecord.from_row(row).__dict__)
            item["message_count"] = int(row["message_count"] or 0)
            out.append(item)
        return out

    def mark_running(self, session_id: str) -> None:
        """Mark a session active; count this as a resume unless it is brand new."""
        def write():
            now = _now()
            row = self.conn.execute(
                "SELECT status FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                return
            bump = 1 if row["status"] != "running" else 0
            self.conn.execute(
                "UPDATE sessions SET status = 'running', last_error = NULL, "
                "resume_count = resume_count + ?, updated_at = ? WHERE id = ?",
                (bump, now, session_id),
            )
        _run(self.conn, write)

    def set_status(self, session_id: str, status: str, *, error: str | None = None,
                   metadata: dict | None = None) -> None:
        if status not in STATUSES:
            raise ValueError(f"invalid session status: {status}")

        def write():
            now = _now()
            row = self.conn.execute(
                "SELECT metadata FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                return
            try:
                meta = json.loads(row["metadata"]) if row["metadata"] else {}
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            if metadata:
                meta.update(metadata)
            self.conn.execute(
                "UPDATE sessions SET status = ?, last_error = ?, metadata = ?, updated_at = ? "
                "WHERE id = ?",
                (status, (error or "")[:1000] or None,
                 json.dumps(meta, ensure_ascii=False, default=str) if meta else None,
                 now, session_id),
            )
        _run(self.conn, write)

    def update_metadata(self, session_id: str, patch: dict, *,
                        model: str | None = None) -> None:
        def write():
            row = self.conn.execute(
                "SELECT metadata FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                return
            try:
                meta = json.loads(row["metadata"]) if row["metadata"] else {}
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            meta.update(patch or {})
            if model is not None:
                self.conn.execute(
                    "UPDATE sessions SET metadata = ?, model = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(meta, ensure_ascii=False, default=str), model, _now(),
                     session_id),
                )
            else:
                self.conn.execute(
                    "UPDATE sessions SET metadata = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(meta, ensure_ascii=False, default=str), _now(), session_id),
                )
        _run(self.conn, write)

    def record_usage(self, session_id: str, usage: Any) -> None:
        if usage is None:
            return
        tin = int(getattr(usage, "tokens_in", 0) or 0)
        tout = int(getattr(usage, "tokens_out", 0) or 0)
        tc = int(getattr(usage, "tokens_cached", 0) or 0)
        tw = int(getattr(usage, "tokens_cached_write", 0) or 0)
        cost = getattr(usage, "cost_usd", None)
        if not (tin or tout or tc or tw or cost):
            return
        try:
            cost_val = float(cost or 0)
        except (TypeError, ValueError):
            cost_val = 0.0

        def write():
            self.conn.execute(
                "UPDATE sessions SET tokens_in = tokens_in + ?, tokens_out = tokens_out + ?, "
                "tokens_cached = tokens_cached + ?, tokens_cached_write = tokens_cached_write + ?, "
                "cost_usd = cost_usd + ?, updated_at = ? WHERE id = ?",
                (tin, tout, tc, tw, cost_val, _now(), session_id),
            )
        _run(self.conn, write)

    # ------------------------------------------------------------ messages
    def _insert_message(self, session_id: str, message: dict, meta: dict | None,
                        now: int | None = None) -> int:
        role = str(message.get("role") or "")
        if role not in MESSAGE_ROLES:
            raise ValueError(f"invalid message role: {role!r}")
        max_row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS n FROM session_messages WHERE session_id = ?",
            (session_id,)).fetchone()
        seq = int(max_row["n"] or 0) + 1
        ts = now or _now()
        self.conn.execute(
            "INSERT INTO session_messages (session_id, seq, role, data, meta, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, seq, role,
             json.dumps(message, ensure_ascii=False, default=str),
             json.dumps(meta, ensure_ascii=False, default=str) if meta else None,
             ts),
        )
        return seq

    def append_message(self, session_id: str, message: dict,
                       meta: dict | None = None) -> int:
        def write():
            if self.conn.execute("SELECT 1 FROM sessions WHERE id = ?",
                                 (session_id,)).fetchone() is None:
                raise KeyError(f"session not found: {session_id}")
            seq = self._insert_message(session_id, message, meta)
            self.conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?", (_now(), session_id))
            return seq
        return _run(self.conn, write)

    def _rows(self, session_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT seq, role, data, meta, created_at FROM session_messages "
            "WHERE session_id = ? ORDER BY seq", (session_id,)).fetchall()

    @staticmethod
    def _decode(row: sqlite3.Row) -> tuple[dict, dict]:
        try:
            data = json.loads(row["data"])
        except (TypeError, ValueError):
            data = {"role": row["role"], "content": str(row["data"] or "")}
        try:
            meta = json.loads(row["meta"]) if row["meta"] else {}
        except (TypeError, ValueError):
            meta = {}
        return data if isinstance(data, dict) else {"role": row["role"], "content": data}, (
            meta if isinstance(meta, dict) else {})

    def messages(self, session_id: str) -> list[dict]:
        """Active model context: system message(s) plus history since the last compaction."""
        rows = self._rows(session_id)
        if not rows:
            return []
        checkpoint_seq: int | None = None
        for row in rows:
            _, meta = self._decode(row)
            if row["role"] == "user" and meta.get("compaction"):
                checkpoint_seq = int(row["seq"])
        selected: list[dict] = []
        for row in rows:
            if checkpoint_seq is not None and int(row["seq"]) < checkpoint_seq:
                if row["role"] != "system":
                    continue
            data, _ = self._decode(row)
            selected.append(data)
        return selected

    def log(self, session_id: str) -> list[dict]:
        """Full chronological transcript for inspection, including compacted history."""
        out: list[dict] = []
        for row in self._rows(session_id):
            data, meta = self._decode(row)
            out.append({
                "seq": int(row["seq"]), "role": row["role"], "data": data,
                "meta": meta or None, "created_at": int(row["created_at"] or 0),
            })
        return out

    def repair_interrupted_tools(self, session_id: str) -> int:
        """Settle trailing tool calls that never got a result before a crash.

        OpenCode's runner fails pending/running tool calls with
        "Tool execution interrupted" before starting the next provider turn. Our
        loop executes tools synchronously, so an interrupted call can only be at
        the tail after the last assistant message.
        """
        rows = self._rows(session_id)
        if not rows:
            return 0
        msgs: list[tuple[sqlite3.Row, dict]] = [(row, self._decode(row)[0]) for row in rows]
        last_assistant = None
        for i in range(len(msgs) - 1, -1, -1):
            data = msgs[i][1]
            if data.get("role") == "assistant" and data.get("tool_calls"):
                last_assistant = i
                break
        if last_assistant is None:
            return 0
        after = msgs[last_assistant + 1:]
        # A pending call is only normal at the tail; once a later non-tool turn
        # exists, the history is already past it.
        if any(data.get("role") != "tool" for _, data in after):
            return 0
        resolved = {str(data.get("tool_call_id") or "") for _, data in after}
        calls = msgs[last_assistant][1].get("tool_calls") or []
        missing = [str(c.get("id") or "") for c in calls
                   if isinstance(c, dict) and str(c.get("id") or "") not in resolved]
        added = 0
        for call_id in missing:
            msg = {
                "role": "tool", "tool_call_id": call_id,
                "content": json.dumps({"error": "Tool execution interrupted"}),
            }
            self.append_message(session_id, msg, {"interrupted": True,
                                                   "tool_call_id": call_id})
            added += 1
        if added:
            log.warning("session %s: settled %s interrupted tool call(s)", session_id, added)
        return added


__all__ = ["SessionStore", "SessionRecord", "STATUSES", "ROOT_RESUMABLE",
           "CHILD_RESUMABLE"]
