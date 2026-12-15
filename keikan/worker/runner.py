"""The worker loop: adopt the job the scheduler chose, otherwise pump, otherwise rest.

There is exactly one scheduler and it is `pump()`. The worker does not choose work;
it *adopts* a `claimed` job (same lease, new owner) and, if nothing is claimed, calls
the pump itself so the queue still moves when the web process is down. Both paths are
safe because the pump is one transaction and the lease owner is the arbiter.

`job.py` runs the stages; `lease.py` owns identity and the claim. This module only
decides what to do next: heartbeat, update gate, scan, recon, sleep.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time

from .. import buildinfo, config as cfg, db, notify, sandbox, status, update
from ..events import log_event
from ..queue import is_globally_paused, pump
from . import scanners
from .job import memory_available_mb, run_job
from .lease import heartbeat, register, take, worker_id

log = logging.getLogger("keikan.worker")


# ---------------------------------------------------------------- recon
def recon_due(conn: sqlite3.Connection) -> bool:
    if not bool(cfg.get(conn, "recon.enabled", True)):
        return False
    # Discovery is LLM work and obeys both switches: the global pause and the budget.
    if is_globally_paused(conn) or status.llm_block(conn):
        return False
    interval = int(cfg.get(conn, "recon.interval_minutes", 240) or 240) * 60_000
    row = conn.execute("SELECT MAX(started_at) AS last FROM recon_runs").fetchone()
    return not row["last"] or row["last"] < time.time() * 1000 - interval


def _recon(conn: sqlite3.Connection, wid: str, force: bool = False) -> dict:
    from ..recon import agent as recon_agent

    try:
        summary = recon_agent.run(conn, worker=wid, force=force)
        log.info("recon: %s", summary)
        return summary if isinstance(summary, dict) else {}
    except Exception as exc:  # noqa: BLE001
        log.exception("recon crashed")
        conn.rollback()
        return {"error": f"{type(exc).__name__}: {exc}"}


def _take_command(conn: sqlite3.Connection) -> sqlite3.Row | None:
    with db.tx(conn):
        row = conn.execute(
            "SELECT * FROM commands WHERE kind = 'recon_now' AND state = 'new' "
            "ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE commands SET state = 'taken', taken_at = unixepoch()*1000 WHERE id = ?",
            (row["id"],),
        )
        return row


def service_commands(conn: sqlite3.Connection, wid: str) -> bool:
    """Run one queued operator command (currently only `recon_now`)."""
    row = _take_command(conn)
    if row is None:
        return False
    block = status.llm_block(conn)
    # recon_now is an explicit operator request, so it runs even while the automatic
    # recon switch (recon.enabled) is off; only a blocked LLM stops it.
    result: dict = {"error": block} if block else _recon(conn, wid, force=True)
    state = "failed" if result.get("error") else "done"
    conn.execute(
        "UPDATE commands SET state = ?, result = ? WHERE id = ?",
        (state, json.dumps(result, ensure_ascii=False, default=str)[:4000], row["id"]),
    )
    conn.commit()
    log_event(conn, "recon.now", "worker",
              {"command_id": row["id"], "state": state,
               "added": result.get("added", []),
               "error": str(result.get("error") or "")[:200]},
              level="info" if state == "done" else "warn")
    conn.commit()
    return True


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

            # "recon now" from the queue page: run before claiming the next scan so a
            # queued job cannot delay it again.
            if service_commands(conn, wid):
                notify.flush(conn)
                if once:
                    break
                continue

            job_id = take(conn, wid)
            if job_id is None:
                with db.tx(conn):
                    pump(conn, owner=wid)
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


__all__ = ["main", "run_job", "take", "recon_due", "memory_available_mb",
           "service_commands"]
