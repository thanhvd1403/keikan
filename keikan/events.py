"""One writer for the events table.

The dashboard, the worker, recon and the updater all record what happened; keeping
the INSERT here is what stops the column list from drifting between them.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any


def log_event(conn: sqlite3.Connection, kind: str, actor: str, data: Any = None,
              level: str = "info", job_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO events (kind, actor, level, job_id, data) VALUES (?, ?, ?, ?, ?)",
        (kind, actor, level, job_id, json.dumps(data) if data is not None else None),
    )
