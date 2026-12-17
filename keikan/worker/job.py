"""One job, stage by stage: fetch, scan, triage, report, and how it fails.

Pause and preemption are checked at every stage boundary, never mid-subprocess. A
job that loses the slot goes back to `queued` with its hold intact; the checkout is
cached, so picking it up again costs seconds instead of a re-download.
"""

from __future__ import annotations

import logging
import pathlib
import sqlite3
import time

from .. import config as cfg, notify, sandbox, status
from ..events import log_event
from . import fetch, scanners, triage
from .lease import RUNTIME, Aborted, owned, stage

log = logging.getLogger("keikan.worker")

def _park(conn: sqlite3.Connection, job_id: int) -> None:
    """Put an interrupted job back in line without losing its hold."""
    row = conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row and row["state"] in RUNTIME:
        conn.execute(
            "UPDATE jobs SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL "
            "WHERE id = ?", (job_id,))
    conn.execute("UPDATE jobs SET stage_started_at = NULL WHERE id = ?", (job_id,))


RESUME_STAGES = ("triaging", "reviewing")


def _resume_checkout(conn: sqlite3.Connection, job) -> pathlib.Path | None:
    """Where a job that already finished scanning should resume.

    A budget window parks the job without spending an attempt. The deterministic
    fetch + scan and (once triage started) the copied rootfs are kept, so the next
    claim resumes at triage or review on the same pinned commit.
    """
    if job["resume_stage"] not in RESUME_STAGES:
        return None
    repo_dir = str(job["repo_dir"] or "").strip()
    if not job["commit_sha"] or not repo_dir:
        return None
    path = pathlib.Path(repo_dir)
    if not path.is_dir():
        # The cached checkout was evicted. Remove any kept sandbox too: its repo link
        # points at the old path and the fresh scan needs a clean job directory.
        conn.execute("UPDATE jobs SET resume_stage = NULL WHERE id = ?", (job["id"],))
        sandbox.destroy(conn, None, job["id"])
        conn.commit()
        log.warning("job %s resume checkout missing at %s; re-fetching and scanning",
                    job["id"], repo_dir)
        return None
    return path


def _keep_resumable_env(conn: sqlite3.Connection, job_id: int) -> bool:
    """A queued job at a triage/review checkpoint keeps its work dir and rootfs."""
    row = conn.execute(
        "SELECT state, resume_stage, paused_at, work_env FROM jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    return bool(row and row["state"] == "queued"
                and row["resume_stage"] in RESUME_STAGES
                and row["paused_at"] is None and row["work_env"])


def budget_park(conn: sqlite3.Connection, report: dict, job_id: int, reason: str) -> dict:
    """Hand the job back when the LLM cannot be used, without burning an attempt.

    A spent dollar window is temporary: the same job keeps its place and runs when the
    window frees. Nothing else starts either, because `pump` checks the same block.
    `resume_stage` is left untouched; a job parked at the triage checkpoint keeps its
    job directory, so the next claim does not re-fetch, re-scan or re-copy the rootfs.
    """
    _park(conn, job_id)
    conn.execute("UPDATE jobs SET last_error = ? WHERE id = ?",
                 (f"budget: {reason}"[:500], job_id))
    log_event(conn, "job.budget", "worker",
                    {"job_id": job_id, "reason": reason[:300]}, level="warn", job_id=job_id)
    conn.commit()
    log.info("job %s handed back: %s", job_id, reason)
    return {**report, "state": "parked", "reason": f"budget: {reason}"}


def spend_stop(verdict: dict) -> str:
    """The spend-limit message from a triage report, or "".

    `BudgetStop` also covers a per-job token cap; that one ends the session but is not a
    reason to stop the whole queue, so only a dollar window matches here.
    """
    for key in ("error", "summary"):
        text = str(verdict.get(key) or "")
        if "spend limit" in text:
            return text
    return ""


def run_job(conn: sqlite3.Connection, wid: str, job_id: int) -> dict:
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    target = conn.execute("SELECT * FROM targets WHERE id = ?",
                          (job["target_id"],)).fetchone()
    report: dict = {"job_id": job_id, "target": f"{target['owner']}/{target['repo']}"}
    started = time.time()
    resumed_repo = _resume_checkout(conn, job)
    try:
        # Adopted just before the window closed: hand it straight back, before the
        # checkout or a single scanner runs.
        block = status.scan_block(conn)
        if block:
            return budget_park(conn, report, job_id, block)

        if resumed_repo is not None:
            report["commit"] = str(job["commit_sha"])[:12]
            report["resumed"] = True
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM findings WHERE job_id = ? "
                "AND tool IN ('ast-grep', 'gitleaks')", (job_id,)).fetchone()
            report["candidates"] = int(row["n"] or 0)
            snapshot_path = resumed_repo
            log.info("job %s resuming at %s (%s)", job_id, job["resume_stage"],
                     report["commit"])
        else:
            stage(conn, job_id, wid, "fetching")
            snapshot = fetch.fetch(conn, target)
            try:
                conn.execute(
                    "UPDATE jobs SET commit_sha = ?, branch = ?, committed_at = ?, "
                    "repo_dir = ? WHERE id = ?",
                    (snapshot.sha, snapshot.branch, snapshot.committed_at,
                     str(snapshot.path), job_id),
                )
            except sqlite3.IntegrityError:
                return _duplicate(conn, job, target, snapshot)

            conn.execute(
                "UPDATE jobs SET priority = COALESCE((SELECT score FROM targets "
                "WHERE id = ?), 0) WHERE id = ?", (target["id"], job_id))
            report["commit"] = snapshot.sha[:12]
            report["cached"] = snapshot.cached

            floor = int(cfg.get(conn, "scan.min_available_mb", 220) or 0)
            available = memory_available_mb()
            if available is not None and floor and available < floor:
                _requeue(conn, job_id, delay_s=60,
                         error=f"low memory: {available} MB available, floor {floor} MB")
                return {**report, "state": "waiting for memory"}

            stage(conn, job_id, wid, "scanning")
            candidates = scanners.run(conn, job_id, snapshot.path)
            report["candidates"] = len(candidates)

            if not owned(conn, job_id, wid):
                raise Aborted("lost the slot after scanning")

            snapshot_path = snapshot.path
            # The scan is complete: if the window closes before or during triage,
            # the next claim resumes here instead of repeating the deterministic work.
            conn.execute(
                "UPDATE jobs SET resume_stage = 'triaging' WHERE id = ?", (job_id,))
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

        # The window can close mid-scan; do not start a triage session that cannot finish.
        block = status.scan_block(conn)
        if block:
            return budget_park(conn, report, job_id, block)

        stage(conn, job_id, wid, "triaging")
        verdict = triage.triage(conn, job, target, snapshot_path, keep_env=True)
        report["triage"] = verdict

        # Pause/preemption during a long unlimited agent session: the agent loop stops
        # at the next step boundary with stopped=cancelled; hand the job back intact.
        review = verdict.get("review") or {}
        if verdict.get("stopped") == "cancelled" or review.get("stopped") == "cancelled":
            raise Aborted(verdict.get("error") or review.get("error") or "lost the slot")

        pending = _count(conn, job_id, "pending")
        skipped = bool(verdict.get("skipped"))
        if pending and not skipped:
            stop = spend_stop(verdict)
            if stop:
                return budget_park(conn, report, job_id, stop)
            reason = verdict.get("error") or verdict.get("stopped") or "unknown"
            raise RuntimeError(f"triage incomplete: {pending} finding(s) still pending "
                               f"({reason})")

        # A phase-1-complete job whose review was interrupted by a dollar window is
        # parked at the review checkpoint instead of being marked done half-reviewed.
        if review and not review.get("skipped"):
            review_stopped = review.get("stopped") or ""
            if review_stopped == "budget":
                stop = spend_stop(review)
                if stop:
                    return budget_park(conn, report, job_id, stop)
            if review_stopped not in ("", "done"):
                detail = review.get("error") or review_stopped
                raise RuntimeError(f"review incomplete: {detail}")

        stage(conn, job_id, wid, "reporting")
        true_count = _count(conn, job_id, "true")
        total = _count(conn, job_id, None)
        summary = (verdict.get("summary") or verdict.get("skipped")
                   or verdict.get("error") or "")
        conn.execute(
            "UPDATE jobs SET state = 'done', finished_at = unixepoch()*1000, "
            "                last_error = NULL, lease_owner = NULL, lease_expires_at = NULL, "
            "                stage_started_at = NULL, resume_stage = NULL, "
            "                agent_summary = ? "
            "WHERE id = ?",
            (summary[:4000] or None, job_id),
        )
        log_event(conn, "job.done", "worker", {
            "job_id": job_id, "target_id": target["id"],
            "commit": str(job["commit_sha"] or "")[:12],
            "candidates": report.get("candidates", 0), "true": true_count,
            "seconds": int(time.time() - started),
        }, job_id=job_id)
        notify.job_done(conn, job, target, true_count, total)
        conn.commit()
        report.update(state="done", true=true_count, findings=total,
                      seconds=int(time.time() - started))
        log.info("job %s done: %s candidates, %s true, %ss",
                 job_id, report.get("candidates", 0), true_count, report["seconds"])
        return report

    except Aborted as exc:
        _park(conn, job_id)
        log_event(conn, "job.park", "worker",
                        {"job_id": job_id, "reason": str(exc)}, job_id=job_id)
        conn.commit()
        log.info("job %s parked: %s", job_id, exc)
        return {**report, "state": "parked", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a job failure must not kill the loop
        log.exception("job %s failed", job_id)
        return _fail(conn, job_id, target, exc)
    finally:
        if _keep_resumable_env(conn, job_id):
            log.info("job %s kept sandbox for triage/review resume", job_id)
        else:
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
    log_event(conn, "job.duplicate", "worker",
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
            "                stage_started_at = NULL, resume_stage = NULL WHERE id = ?",
            (attempts, error[:1000], job_id),
        )
        # The rule: a failed target leaves the queue. It stays a candidate in Deferred,
        # with its job history intact, so "why did this fail" is answerable later.
        conn.execute("UPDATE targets SET deferred_at = unixepoch()*1000 WHERE id = ?",
                     (target["id"],))
        log_event(conn, "job.failed", "worker",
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
        log_event(conn, "job.retry", "worker",
                        {"job_id": job_id, "attempts": attempts, "in_minutes": delay,
                         "error": error[:300]}, level="warn", job_id=job_id)
        state = f"retry in {delay}m"
    conn.commit()
    return {"job_id": job_id, "state": state, "error": error}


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
