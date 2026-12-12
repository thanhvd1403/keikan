"""Settings: the /config page's rows and the one validated write path.

Every mutation goes through `set_config`, so validation (JSON shape, the token
budget's integer rule) cannot be skipped by a new caller.
"""

from __future__ import annotations

import json
import sqlite3

from . import config as cfg, config_docs, db
from .events import log_event
from .queue.model import UNFINISHED_JOB_STATES


def config_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM config ORDER BY key").fetchall()


def config_sections(conn: sqlite3.Connection) -> list[dict]:
    """Config rows grouped by area, each with its one-line description."""
    return config_docs.sections(config_rows(conn))


def set_config(conn: sqlite3.Connection, key: str, raw: str, actor: str = "user",
               text: bool = False) -> None:
    if text:
        # Free-text keys are stored as JSON strings so the table stays uniform, but the
        # editor sends them as the text the operator typed.
        value = raw.strip()
        if len(value) > 4000:
            raise ValueError("this field is limited to 4000 characters")
    else:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"not valid JSON: {exc.msg}") from exc
    if key == "triage.budget_per_target":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("triage.budget_per_target must be a whole number (0 = unlimited)")
    cfg.set_value(conn, key, value, actor=actor)
    with db.tx(conn):
        if key == "triage.budget_per_target":
            # The cap is copied onto a job when it is scheduled. Applying a new one only
            # to future jobs would leave a day of already-queued scans unlimited, which is
            # the opposite of what setting a limit means.
            marks = ",".join("?" * len(UNFINISHED_JOB_STATES))
            conn.execute(
                f"UPDATE jobs SET token_budget = ? WHERE state IN ({marks})",
                (value, *UNFINISHED_JOB_STATES),
            )
        log_event(conn, "config.set", actor, {"key": key, "value": value})
