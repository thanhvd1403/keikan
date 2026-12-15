"""Worker identity and the lease on the job the scheduler handed over.

The pump decides what runs; this module makes the claim real: who the worker is,
how long the lease lasts, and how a stage proves it still owns the slot.
"""

from __future__ import annotations

import logging
import os
import platform
import socket
import sqlite3

from .. import __version__, config as cfg

log = logging.getLogger("keikan.worker")

RUNTIME = ("claimed", "fetching", "scanning", "triaging", "reporting")


class Aborted(RuntimeError):
    """The slot moved on: paused, preempted, or cancelled by the operator."""


def worker_id() -> str:
    return f"worker@{socket.gethostname()}:{os.getpid()}"


def register(conn: sqlite3.Connection, wid: str) -> None:
    conn.execute(
        """
        INSERT INTO workers (id, hostname, pid, version, note) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET last_seen = unixepoch()*1000,
                                      version = excluded.version,
                                      note = excluded.note
        """,
        (wid, socket.gethostname(), os.getpid(), __version__,
         f"{platform.python_version()} {platform.system()}"),
    )
    for stale in conn.execute(
            "DELETE FROM workers WHERE last_seen < unixepoch()*1000 - 86400000 RETURNING id"):
        log.info("forgot stale worker %s", stale["id"])


def heartbeat(conn: sqlite3.Connection, wid: str) -> None:
    conn.execute("UPDATE workers SET last_seen = unixepoch()*1000 WHERE id = ?", (wid,))


def lease_ms(conn: sqlite3.Connection) -> int:
    return int(cfg.get(conn, "worker.lease_minutes", 30) or 30) * 60_000


def touch(conn: sqlite3.Connection, job_id: int, wid: str) -> str | None:
    """Check the claim and renew it. Returns a stop reason when the slot is gone.

    Called at every agent step: with unlimited agent sessions a job can outlive the
    30-minute lease or the dashboard's worker liveness window, so both the job lease
    and the worker's last_seen row are refreshed here (each thread uses its own
    SQLite connection).
    """
    wid = str(wid or "")
    if not wid:
        return f"job {job_id} has no lease owner"
    row = conn.execute(
        "SELECT lease_owner, paused_at, state FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if (row is None or row["lease_owner"] != wid or row["paused_at"] is not None
            or row["state"] not in RUNTIME):
        return f"lost the slot for job {job_id} (paused, preempted, or cancelled)"
    conn.execute(
        "UPDATE jobs SET lease_expires_at = unixepoch()*1000 + ? "
        "WHERE id = ? AND lease_owner = ?",
        (lease_ms(conn), job_id, wid),
    )
    conn.execute("UPDATE workers SET last_seen = unixepoch()*1000 WHERE id = ?", (wid,))
    return None


def take(conn: sqlite3.Connection, wid: str) -> int | None:
    """Adopt the claimed job. Only `claimed` is adoptable: anything further along is
    either ours already or a lease the pump will recover."""
    row = conn.execute(
        """
        SELECT j.id FROM jobs j
        JOIN targets t ON t.id = j.target_id
        WHERE j.state = 'claimed' AND j.paused_at IS NULL
          AND t.state = 'active' AND t.deferred_at IS NULL
          AND (j.next_attempt_at IS NULL OR j.next_attempt_at <= unixepoch()*1000)
        ORDER BY j.id
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        return None
    cur = conn.execute(
        "UPDATE jobs SET lease_owner = ?, lease_expires_at = unixepoch()*1000 + ? "
        "WHERE id = ? AND state = 'claimed' AND paused_at IS NULL",
        (wid, lease_ms(conn), row["id"]),
    )
    if cur.rowcount == 0:
        return None
    log.info("adopted job %s", row["id"])
    return int(row["id"])


def stage(conn: sqlite3.Connection, job_id: int, wid: str, state: str) -> None:
    """Move the job forward, renewing the lease. Raises if the slot is gone."""
    cur = conn.execute(
        "UPDATE jobs SET state = ?, stage_started_at = unixepoch()*1000, "
        "                lease_expires_at = unixepoch()*1000 + ? "
        "WHERE id = ? AND lease_owner = ? AND paused_at IS NULL "
        "  AND state IN ('claimed','fetching','scanning','triaging','reporting')",
        (state, lease_ms(conn), job_id, wid),
    )
    if cur.rowcount == 0:
        raise Aborted(f"lost the slot before {state}")


def owned(conn: sqlite3.Connection, job_id: int, wid: str) -> bool:
    row = conn.execute("SELECT lease_owner, paused_at, state FROM jobs WHERE id = ?",
                       (job_id,)).fetchone()
    return bool(row and row["lease_owner"] == wid and row["paused_at"] is None
                and row["state"] in RUNTIME)
