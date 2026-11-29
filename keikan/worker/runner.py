"""The worker: adopts the job the scheduler chose, then runs it stage by stage.

There is exactly one scheduler and it is `views.pump()`. The worker does not choose
work; it *adopts* a `claimed` job (same lease, new owner) and, if nothing is claimed,
calls the pump itself so the queue still moves when the web process is down. Both
paths are safe because the pump is a single transaction and the lease owner is the
arbiter.

Pause and preemption are checked at every stage boundary, never mid-subprocess. A job
that loses the slot is put back to `queued` with its `paused_at` intact, so unpausing
it makes it eligible again — from the top of the stage, not the middle. The checkout
is cached, so a restart costs seconds, not a re-download.

Failure is not a state the queue shows. Three attempts, then the target moves to
Deferred: a row that will never run again does not belong in a list of what runs next.
"""

from __future__ import annotations

import logging
import os
import platform
import socket
import sqlite3
import time

from .. import __version__, buildinfo, config as cfg, db, notify, sandbox, status, update
from ..web import views
from . import fetch, scanners, triage

log = logging.getLogger("keikan.worker")

RUNTIME = ("claimed", "fetching", "scanning", "triaging", "reporting")
_STAGE_NAMES = {s: s for s in RUNTIME}


class Aborted(RuntimeError):
    """The slot moved on: paused, preempted, or cancelled by the operator."""


# ---------------------------------------------------------------- identity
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


# ---------------------------------------------------------------- leasing
def _lease_ms(conn: sqlite3.Connection) -> int:
    return int(cfg.get(conn, "worker.lease_minutes", 30) or 30) * 60_000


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
        (wid, _lease_ms(conn), row["id"]),
    )
    if cur.rowcount == 0:
        return None
    log.info("adopted job %s", row["id"])
    return int(row["id"])


def _stage(conn: sqlite3.Connection, job_id: int, wid: str, state: str) -> None:
    """Move the job forward, renewing the lease. Raises if the slot is gone."""
    cur = conn.execute(
        "UPDATE jobs SET state = ?, stage_started_at = unixepoch()*1000, "
        "                lease_expires_at = unixepoch()*1000 + ? "
        "WHERE id = ? AND lease_owner = ? AND paused_at IS NULL "
        "  AND state IN ('claimed','fetching','scanning','triaging','reporting')",
        (state, _lease_ms(conn), job_id, wid),
    )
    if cur.rowcount == 0:
        raise Aborted(f"lost the slot before {state}")


def _owned(conn: sqlite3.Connection, job_id: int, wid: str) -> bool:
    row = conn.execute("SELECT lease_owner, paused_at, state FROM jobs WHERE id = ?",
                       (job_id,)).fetchone()
    return bool(row and row["lease_owner"] == wid and row["paused_at"] is None
                and row["state"] in RUNTIME)


def _park(conn: sqlite3.Connection, job_id: int) -> None:
    """Put an interrupted job back in line without losing its hold."""
    row = conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row and row["state"] in RUNTIME:
        conn.execute(
            "UPDATE jobs SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL "
            "WHERE id = ?", (job_id,))
    conn.execute("UPDATE jobs SET stage_started_at = NULL WHERE id = ?", (job_id,))


def _budget_park(conn: sqlite3.Connection, report: dict, job_id: int, reason: str) -> dict:
    """Hand the job back when the LLM cannot be used, without burning an attempt.

    A spent dollar window is temporary: the same job keeps its place and runs when the
    window frees. Nothing else starts either, because `pump` checks the same block.
    """
    _park(conn, job_id)
    conn.execute("UPDATE jobs SET last_error = ? WHERE id = ?",
                 (f"budget: {reason}"[:500], job_id))
    views.log_event(conn, "job.budget", "worker",
                    {"job_id": job_id, "reason": reason[:300]}, level="warn", job_id=job_id)
    conn.commit()
    log.info("job %s handed back: %s", job_id, reason)
    return {**report, "state": "parked", "reason": f"budget: {reason}"}


def _spend_stop(verdict: dict) -> str:
    """The spend-limit message from a triage report, or "".

    `BudgetStop` also covers a per-job token cap; that one ends the session but is not a
    reason to stop the whole queue, so only a dollar window matches here.
    """
    for key in ("error", "summary"):
        text = str(verdict.get(key) or "")
        if "spend limit" in text:
            return text
    return ""


# ---------------------------------------------------------------- one job
def run_job(conn: sqlite3.Connection, wid: str, job_id: int) -> dict:
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    target = conn.execute("SELECT * FROM targets WHERE id = ?",
                          (job["target_id"],)).fetchone()
    report: dict = {"job_id": job_id, "target": f"{target['owner']}/{target['repo']}"}
    started = time.time()
    try:
        # Adopted just before the window closed: hand it straight back, before the
        # checkout or a single scanner runs.
        block = status.scan_block(conn)
        if block:
            return _budget_park(conn, report, job_id, block)

        _stage(conn, job_id, wid, "fetching")
        snapshot = fetch.fetch(conn, target)
        try:
            conn.execute(
                "UPDATE jobs SET commit_sha = ?, branch = ?, committed_at = ?, repo_dir = ? "
                "WHERE id = ?",
                (snapshot.sha, snapshot.branch, snapshot.committed_at,
                 str(snapshot.path), job_id),
            )
        except sqlite3.IntegrityError:
            return _duplicate(conn, job, target, snapshot)

        conn.execute(
            "UPDATE jobs SET priority = COALESCE((SELECT score FROM targets WHERE id = ?), 0) "
            "WHERE id = ?", (target["id"], job_id))
        report["commit"] = snapshot.sha[:12]
        report["cached"] = snapshot.cached

        floor = int(cfg.get(conn, "scan.min_available_mb", 220) or 0)
        available = memory_available_mb()
        if available is not None and floor and available < floor:
            _requeue(conn, job_id, delay_s=60,
                     error=f"low memory: {available} MB available, floor {floor} MB")
            return {**report, "state": "waiting for memory"}

        _stage(conn, job_id, wid, "scanning")
        candidates = scanners.run(conn, job_id, snapshot.path)
        report["candidates"] = len(candidates)

        if not _owned(conn, job_id, wid):
            raise Aborted("lost the slot after scanning")

        # The window can close mid-scan; do not start a triage session that cannot finish.
        block = status.scan_block(conn)
        if block:
            return _budget_park(conn, report, job_id, block)

        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        _stage(conn, job_id, wid, "triaging")
        verdict = triage.triage(conn, job, target, snapshot.path)
        report["triage"] = verdict

        # The window closed during triage. The session is over, but the job is not done:
        # park it so the remaining candidates are judged when money is available.
        stop = _spend_stop(verdict)
        if stop:
            return _budget_park(conn, report, job_id, stop)

        _stage(conn, job_id, wid, "reporting")
        reachable = _count(conn, job_id, "reachable")
        total = _count(conn, job_id, None)
        summary = (verdict.get("summary") or verdict.get("skipped")
                   or verdict.get("error") or "")
        conn.execute(
            "UPDATE jobs SET state = 'done', finished_at = unixepoch()*1000, "
            "                last_error = NULL, lease_owner = NULL, lease_expires_at = NULL, "
            "                stage_started_at = NULL, agent_summary = ? "
            "WHERE id = ?",
            (summary[:4000] or None, job_id),
        )
        views.log_event(conn, "job.done", "worker", {
            "job_id": job_id, "target_id": target["id"], "commit": snapshot.sha[:12],
            "candidates": len(candidates), "reachable": reachable,
            "seconds": int(time.time() - started),
        }, job_id=job_id)
        notify.job_done(conn, job, target, reachable, total)
        conn.commit()
        report.update(state="done", reachable=reachable, findings=total,
                      seconds=int(time.time() - started))
        log.info("job %s done: %s candidates, %s reachable, %ss",
                 job_id, len(candidates), reachable, report["seconds"])
        return report

    except Aborted as exc:
        _park(conn, job_id)
        views.log_event(conn, "job.park", "worker",
                        {"job_id": job_id, "reason": str(exc)}, job_id=job_id)
        conn.commit()
        log.info("job %s parked: %s", job_id, exc)
        return {**report, "state": "parked", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a job failure must not kill the loop
        log.exception("job %s failed", job_id)
        return _fail(conn, job_id, target, exc)
    finally:
        sandbox.destroy(conn, None, job_id)
        try:
            conn.commit()
        except sqlite3.Error:
            pass


def _duplicate(conn: sqlite3.Connection, job, target, snapshot) -> dict:
    """Same commit as an earlier job: the rescan is free, so this one is a no-op."""
    conn.execute(
        "UPDATE jobs SET state = 'cancelled', finished_at = unixepoch()*1000, "
        "                lease_owner = NULL, lease_expires_at = NULL, "
        "                last_error = ? WHERE id = ?",
        (f"duplicate commit {snapshot.sha[:12]}: already scanned", job["id"]),
    )
    views.log_event(conn, "job.duplicate", "worker",
                    {"job_id": job["id"], "target_id": target["id"],
                     "commit": snapshot.sha[:12]}, job_id=job["id"])
    conn.commit()
    return {"job_id": job["id"], "state": "cancelled", "reason": "duplicate commit"}


def _requeue(conn: sqlite3.Connection, job_id: int, delay_s: int, error: str) -> None:
    conn.execute(
        "UPDATE jobs SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL, "
        "                next_attempt_at = unixepoch()*1000 + ?, last_error = ? "
        "WHERE id = ?",
        (delay_s * 1000, error[:500], job_id),
    )
    conn.commit()


def _fail(conn: sqlite3.Connection, job_id: int, target, exc: Exception) -> dict:
    row = conn.execute("SELECT attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()
    attempts = int((row["attempts"] if row else 0) or 0) + 1
    max_attempts = int(cfg.get(conn, "queue.max_attempts", 3) or 3)
    error = f"{type(exc).__name__}: {exc}"
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    if attempts >= max_attempts:
        conn.execute(
            "UPDATE jobs SET state = 'failed', attempts = ?, finished_at = unixepoch()*1000, "
            "                last_error = ?, lease_owner = NULL, lease_expires_at = NULL, "
            "                stage_started_at = NULL WHERE id = ?",
            (attempts, error[:1000], job_id),
        )
        # The rule: a failed target leaves the queue. It stays a candidate in Deferred,
        # with its job history intact, so "why did this fail" is answerable later.
        conn.execute("UPDATE targets SET deferred_at = unixepoch()*1000 WHERE id = ?",
                     (target["id"],))
        views.log_event(conn, "job.failed", "worker",
                        {"job_id": job_id, "target_id": target["id"], "attempts": attempts,
                         "error": error[:500], "deferred": True}, level="error", job_id=job_id)
        notify.job_failed(conn, job, target, error)
        state = "failed"
    else:
        base = int(cfg.get(conn, "queue.retry_backoff_minutes", 2) or 2)
        delay = base * (2 ** (attempts - 1))
        conn.execute(
            "UPDATE jobs SET state = 'queued', attempts = ?, last_error = ?, "
            "                next_attempt_at = unixepoch()*1000 + ?, "
            "                lease_owner = NULL, lease_expires_at = NULL, "
            "                stage_started_at = NULL WHERE id = ?",
            (attempts, error[:1000], delay * 60_000, job_id),
        )
        views.log_event(conn, "job.retry", "worker",
                        {"job_id": job_id, "attempts": attempts, "in_minutes": delay,
                         "error": error[:300]}, level="warn", job_id=job_id)
        state = f"retry in {delay}m"
    conn.commit()
    return {"job_id": job_id, "state": state, "error": error}


# ---------------------------------------------------------------- helpers
def _count(conn: sqlite3.Connection, job_id: int, state: str | None) -> int:
    if state:
        row = conn.execute("SELECT COUNT(*) AS n FROM findings WHERE job_id = ? "
                           "AND triage_state = ?", (job_id, state)).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) AS n FROM findings WHERE job_id = ?",
                           (job_id,)).fetchone()
    return int(row["n"] or 0)


def memory_available_mb() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        return None
    return None


def recon_due(conn: sqlite3.Connection) -> bool:
    if not bool(cfg.get(conn, "recon.enabled", True)):
        return False
    # Discovery is LLM work and obeys both switches: the global pause and the budget.
    if views.is_globally_paused(conn) or status.llm_block(conn):
        return False
    interval = int(cfg.get(conn, "recon.interval_minutes", 240) or 240) * 60_000
    row = conn.execute("SELECT MAX(started_at) AS last FROM recon_runs").fetchone()
    return not row["last"] or row["last"] < time.time() * 1000 - interval


def _recon(conn: sqlite3.Connection, wid: str) -> None:
    from ..recon import agent as recon_agent

    try:
        summary = recon_agent.run(conn, worker=wid)
        log.info("recon: %s", summary)
    except Exception:  # noqa: BLE001
        log.exception("recon crashed")
        conn.rollback()


# ---------------------------------------------------------------- loop
def _single_instance() -> object | None:
    """One worker per database. The flock dies with the process, which is the point."""
    lock_path = db.db_path().resolve().parent / "worker.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+")  # noqa: SIM115 - held for the process lifetime
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def main(db_path: str | None = None, once: bool = False) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    lock = None if once else _single_instance()
    if lock is None and not once:
        log.error("another worker is running (var/worker.lock is held)")
        return 1

    conn = db.connect(db_path)
    db.migrate(conn)
    cfg.seed_defaults(conn)
    if not bool(cfg.get(conn, "worker.enabled", True)):
        log.error("worker.enabled is false")
        return 1
    wid = worker_id()
    register(conn, wid)
    swept = sandbox.sweep(conn)
    if swept:
        log.info("swept %s orphaned job director%s", swept, "y" if swept == 1 else "ies")
    log.info("keikan worker %s ready (%s)", buildinfo.current().label, wid)
    log.info("scanners: %s", {k: bool(v) for k, v in scanners.inventory().items()})
    log.info("sandbox: %s", sandbox.describe(conn))

    tick = max(1, int(cfg.get(conn, "worker.tick_seconds", 5) or 5))
    heartbeat_interval = max(5, int(cfg.get(conn, "worker.heartbeat_seconds", 15) or 15))
    last_beat = 0.0

    try:
        while True:
            now = time.monotonic()
            if now - last_beat >= heartbeat_interval:
                heartbeat(conn, wid)
                conn.commit()
                last_beat = now

            if update.maintenance(conn):
                # The update unit stops the services itself, but a manual `keikan
                # update --apply` can run against a live worker. Neither may claim.
                if once:
                    break
                time.sleep(tick)
                continue

            job_id = take(conn, wid)
            if job_id is None:
                with db.tx(conn):
                    views.pump(conn, owner=wid)
                job_id = take(conn, wid)
            if job_id is not None:
                run_job(conn, wid, job_id)
                sandbox.sweep(conn)
                notify.flush(conn)
                if once:
                    break
                continue

            if recon_due(conn):
                _recon(conn, wid)
                if once:
                    break
                continue

            notify.flush(conn)
            if once:
                break
            time.sleep(tick)
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        conn.execute("UPDATE workers SET note = 'stopped' WHERE id = ?", (wid,))
        conn.commit()
        conn.close()
        if lock is not None:
            lock.close()
    return 0


__all__ = ["main", "run_job", "take", "recon_due", "memory_available_mb"]
