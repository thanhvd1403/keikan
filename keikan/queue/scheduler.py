"""The single scan slot: who runs, who waits, and what a dead worker leaves behind.

The web calls pump() from its loop, the worker adopts the claim; one scheduler, two
entry points. Keep this module free of web imports.
"""

from __future__ import annotations

import sqlite3

from .. import config as cfg, status, update
from ..events import log_event
from .model import (
    LEASE_MS,
    PUMP_OWNER,
    RUNNING_SQL,
    eligible_targets,
    rank,
    slot_holder,
    user_head,
)


def hold_runner_if_buried(conn: sqlite3.Connection, actor: str = "user") -> bool:
    """Dragging the runner below another target is a request to stop it.

    Preemption and this are different promises. `play` parks the old runner with a
    `preempt` mark, which makes it eligible again the moment the slot frees — the
    operator asked for one thing to jump the line, not for the other to be cancelled.
    Moving the *running* row down is the opposite: the operator is done with it, so it
    is held (visible `paused`) and the new top runs. Without this, dragging the runner
    down looks like it did nothing until its turn came round again.
    """
    runner = slot_holder(conn)
    if runner is None or runner["lane"] != "user":
        return False
    if user_head(conn) == runner["target_id"]:
        return False
    conn.execute(
        "UPDATE jobs SET paused_at = unixepoch()*1000, paused_by = 'user' "
        "WHERE id = ? AND paused_at IS NULL",
        (runner["job_id"],),
    )
    log_event(conn, "queue.handover", actor,
              {"target_id": runner["target_id"],
               "reason": "moved below the top of the prioritized queue"})
    return True


def enforce_priority(conn: sqlite3.Connection) -> int:
    """Park the runner if something outranks it.

    Parking means *interrupted and requeued*, never "held": the job goes back to
    queued with a preempt mark so it is eligible again when the slot frees.
    """
    runner = slot_holder(conn)
    if runner is None:
        return 0
    eligible = eligible_targets(conn)
    if not eligible:
        return 0
    if rank(eligible[0]) < rank(runner):
        return conn.execute(
            "UPDATE jobs SET state = 'queued', paused_at = unixepoch()*1000, "
            "                paused_by = 'preempt', "
            "                lease_owner = NULL, lease_expires_at = NULL "
            "WHERE id = ?",
            (runner["job_id"],),
        ).rowcount
    return 0


def pump(conn: sqlite3.Connection, owner: str | None = None) -> int | None:
    """Fill the single scan slot from the top of the queue. Never idle with work left.

    Tx-free on purpose: every caller already holds a transaction. Returns the job id
    that took the slot, if any. The pump owns *scheduling*: it claims the head, creates
    a job when the head has none, renews its own lease, and recovers abandoned leases.

    `owner` is who gets the lease. The web passes PUMP_OWNER and the worker adopts the
    claim; the worker passes its own id and skips the hand-off. One scheduler, two
    entry points.
    """
    owner = owner or PUMP_OWNER
    if bool(cfg.get(conn, "queue.global_paused", False)):
        return None
    # A requested or running self-update owns the pipeline: the files under the worker
    # are about to move, so nothing new may start until the update unit has finished.
    if update.maintenance(conn):
        return None

    # keep our own claim alive so it does not look abandoned
    conn.execute(
        "UPDATE jobs SET lease_expires_at = unixepoch()*1000 + ? "
        "WHERE lease_owner = ? AND paused_at IS NULL "
        f"  AND state IN {RUNNING_SQL}",
        (LEASE_MS, owner),
    )
    # A process that died mid-scan must not keep the slot. Two shapes: an expired
    # lease someone else owns, and a running state with no lease at all (killed
    # between the state update and the lease write, or an operator edit).
    conn.execute(
        "UPDATE jobs SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL, "
        "                attempts = attempts + 1 "
        "WHERE paused_at IS NULL "
        f"  AND state IN {RUNNING_SQL} "
        "  AND ("
        "    (lease_owner IS NOT NULL AND lease_owner != ? "
        "       AND lease_expires_at IS NOT NULL AND lease_expires_at < unixepoch()*1000)"
        "    OR (lease_owner IS NULL "
        "       AND (lease_expires_at IS NULL OR lease_expires_at < unixepoch()*1000))"
        "  )",
        (owner,),
    )

    enforce_priority(conn)

    # No triage, no scan: a checkout whose candidates can never be judged is wasted
    # work. This is checked after lease recovery so a dead worker still frees the slot.
    if status.scan_block(conn):
        return None

    if slot_holder(conn) is not None:
        return None

    eligible = eligible_targets(conn)
    if not eligible:
        return None

    head = eligible[0]

    # The running task is always the top row of the prioritized queue. Moving the
    # claimed target here is what keeps that true: on play the target lands above the
    # previous runner (which becomes #1), and on pause the next target moves above the
    # held one.
    promoted = head["lane"] != "user"
    position = conn.execute(
        "SELECT COALESCE(MIN(position), 1) - 1 AS p FROM targets "
        "WHERE lane = 'user' AND state = 'active' AND id <> ?",
        (head["id"],),
    ).fetchone()["p"]
    conn.execute(
        "UPDATE targets SET lane = 'user', position = ? WHERE id = ?",
        (position, head["id"]),
    )
    if promoted:
        log_event(conn, "target.promote", owner,
                  {"target_id": head["id"], "reason": "agent queue item took the slot"})

    budget = int(cfg.get(conn, "triage.budget_per_target", 0) or 0)
    job_id = ensure_job(conn, head["id"], budget)
    conn.execute(
        "UPDATE jobs SET state = 'claimed', paused_at = NULL, paused_by = NULL, "
        "                lease_owner = ?, "
        "                lease_expires_at = unixepoch()*1000 + ?, "
        "                started_at = COALESCE(started_at, unixepoch()*1000) "
        "WHERE id = ?",
        (owner, LEASE_MS, job_id),
    )
    log_event(conn, "queue.start", owner, {"job_id": job_id, "target_id": head["id"]})
    return int(job_id)


def ensure_job(conn: sqlite3.Connection, target_id: int, budget: int) -> int:
    """The job that should run for this target: reuse a pending one, else create."""
    job = conn.execute(
        "SELECT id FROM jobs WHERE target_id = ? AND commit_sha = '' ORDER BY id DESC LIMIT 1",
        (target_id,),
    ).fetchone()
    if job is None:
        job = conn.execute(
            "SELECT id FROM jobs WHERE target_id = ? AND state IN "
            "('queued','claimed','fetching','scanning','triaging','reporting','deferred') "
            "ORDER BY id DESC LIMIT 1",
            (target_id,),
        ).fetchone()
    if job is not None:
        return int(job["id"])
    cur = conn.execute(
        "INSERT INTO jobs (target_id, commit_sha, state, priority, token_budget) "
        "VALUES (?, '', 'queued', 0, ?)",
        (target_id, budget),
    )
    return int(cur.lastrowid)


def schedule_immediately(conn: sqlite3.Connection, target_id: int, budget: int,
                          unarchive: bool, preempt: bool = True) -> tuple[int, int]:
    """Make this target the head of the prioritised queue and the only running job.

    Must be called inside a transaction. Returns (job_id, jobs_paused). `preempt=False`
    still moves the target to the head but leaves the slot alone — used when the LLM is
    stopped, where there is nothing to preempt and nothing may start.
    """
    if unarchive:
        conn.execute("UPDATE targets SET deferred_at = NULL WHERE id = ?", (target_id,))
    position = conn.execute(
        "SELECT COALESCE(MIN(position), 1) - 1 AS p FROM targets "
        "WHERE lane = 'user' AND state = 'active'"
    ).fetchone()["p"]
    conn.execute(
        "UPDATE targets SET lane = 'user', position = ?, state = 'active' WHERE id = ?",
        (position, target_id),
    )
    job_id = ensure_job(conn, target_id, budget)
    conn.execute(
        """
        UPDATE jobs SET state = 'queued', paused_at = NULL, paused_by = NULL,
                        lease_owner = NULL, lease_expires_at = NULL,
                        attempts = 0, next_attempt_at = NULL
        WHERE id = ? AND state NOT IN ('done','failed','cancelled')
        """,
        (job_id,),
    )
    preempted = 0
    if preempt:
        preempted = conn.execute(
            "UPDATE jobs SET state = 'queued', paused_at = unixepoch()*1000, "
            "                paused_by = 'preempt', "
            "                lease_owner = NULL, lease_expires_at = NULL "
            "WHERE paused_at IS NULL AND id != ? "
            "  AND state IN ('claimed','fetching','scanning','triaging','reporting')",
            (job_id,),
        ).rowcount
    return job_id, preempted


def is_globally_paused(conn: sqlite3.Connection) -> bool:
    return bool(cfg.get(conn, "queue.global_paused", False))
