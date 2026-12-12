"""The extensions table: installed skills, tools and MCP servers, and the switch."""

from __future__ import annotations

import json
import sqlite3

from . import db
from .events import log_event


def extension_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM extensions ORDER BY kind, name").fetchall()


def add_extension(conn: sqlite3.Connection, kind: str, name: str, spec: str,
                  actor: str = "user") -> None:
    if kind not in ("skill", "tool", "mcp"):
        raise ValueError("kind must be skill, tool or mcp")
    if not name.strip():
        raise ValueError("name is required")
    try:
        parsed = json.loads(spec)
    except json.JSONDecodeError as exc:
        raise ValueError(f"spec is not valid JSON: {exc.msg}") from exc
    with db.tx(conn):
        conn.execute(
            """
            INSERT INTO extensions (kind, name, spec) VALUES (?, ?, ?)
            ON CONFLICT(kind, name) DO UPDATE SET spec = excluded.spec
            """,
            (kind, name.strip(), json.dumps(parsed)),
        )
        log_event(conn, "extension.added", actor, {"kind": kind, "name": name})


def toggle_extension(conn: sqlite3.Connection, ext_id: int, actor: str = "user") -> None:
    with db.tx(conn):
        conn.execute("UPDATE extensions SET enabled = 1 - enabled WHERE id = ?", (ext_id,))
        log_event(conn, "extension.toggled", actor, {"id": ext_id})
