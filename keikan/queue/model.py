"""Queue vocabulary and the reads that decide who may run.

No web imports: the worker imports this module too.
"""

from __future__ import annotations

import sqlite3

from .. import config as cfg

LANES = ("user", "agent")
RUNNING_STATES = ("claimed", "fetching", "scanning", "triaging", "reporting")
UNFINISHED_JOB_STATES = ("queued",) + RUNNING_STATES
RUNNING_SQL = "(" + ", ".join(f"'{state}'" for state in RUNNING_STATES) + ")"
PUMP_OWNER = "pump"
LEASE_MS = 300_000


def get_target(conn: sqlite3.Connection, target_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if row is None:
        raise ValueError("no such target")
    return row


def running_target_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT target_id FROM jobs WHERE paused_at IS NULL AND state IN "
        "('claimed','fetching','scanning','triaging','reporting') ORDER BY id LIMIT 1"
    ).fetchone()
    return row["target_id"] if row else None


def eligible_targets(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Targets that want the scan slot, in the order they should get it.

    A target is eligible when it is active, not archived, not held, not already
    running, and either has a queued job, has never been scanned, or is past its
    rescan window. The queue is therefore the work list — the pump creates the job.
    """
    rescan_ms = int(cfg.get(conn, "queue.rescan_after_days", 14) or 14) * 86_400_000
    return conn.execute(
        f"""
        SELECT t.id, t.lane, t.position FROM targets t
        WHERE t.state = 'active' AND t.deferred_at IS NULL
          AND NOT EXISTS (
            SELECT 1 FROM jobs j WHERE j.target_id = t.id
              AND j.state NOT IN ('done','failed','cancelled')
              AND j.paused_at IS NOT NULL
              AND COALESCE(j.paused_by,'user') <> 'preempt')
          AND NOT EXISTS (
            SELECT 1 FROM jobs j WHERE j.target_id = t.id
              AND j.state IN {RUNNING_SQL})
          AND (
            NOT EXISTS (SELECT 1 FROM jobs j WHERE j.target_id = t.id)
            OR EXISTS (SELECT 1 FROM jobs j WHERE j.target_id = t.id
                         AND j.state = 'queued'
                         AND (j.next_attempt_at IS NULL
                              OR j.next_attempt_at <= unixepoch()*1000))
            OR EXISTS (SELECT 1 FROM jobs j WHERE j.target_id = t.id AND j.state = 'done'
                       AND COALESCE(j.finished_at, 0) < unixepoch()*1000 - ?)
          )
        ORDER BY (t.lane = 'user') DESC, t.position, t.id
        """,
        (rescan_ms,),
    ).fetchall()


def rank(row) -> tuple:
    """Sort key shared by every scheduling decision: prioritized lane, then position."""
    return (0 if row["lane"] == "user" else 1, row["position"], row["id"])


def slot_holder(conn: sqlite3.Connection):
    """The job currently holding the slot, with its target's ordering columns.

    Column names are explicit: `SELECT j.id, t.id` would give sqlite3.Row two columns
    called `id`, and the first one silently wins. `job_id` and `target_id` are never
    interchangeable here.
    """
    return conn.execute(
        f"""
        SELECT j.id AS job_id, j.target_id, t.lane, t.position, t.id AS id
        FROM jobs j JOIN targets t ON j.target_id = t.id
        WHERE j.paused_at IS NULL AND j.state IN {RUNNING_SQL}
        ORDER BY j.id LIMIT 1
        """
    ).fetchone()


def user_head(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT id FROM targets WHERE state = 'active' AND deferred_at IS NULL "
        "  AND lane = 'user' ORDER BY position, id LIMIT 1"
    ).fetchone()
    return int(row["id"]) if row else None
