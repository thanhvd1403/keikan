"""Self-update: notice a newer commit on main, hand over, come back on the new code.

Two halves, deliberately separate:

* the web process only *notices* (an hourly `git fetch`) and *requests* — a file in the
  state directory, written by a click or by `update.auto_apply`;
* a root systemd path unit runs `keikan update --apply`, which pulls, reinstalls
  dependencies when they changed, migrates, and requeues the job that was in flight.
  The unit stops keikan before that and starts it again afterwards, so no process is
  running old code while files are being replaced.

The request file is a trigger, not an instruction: apply re-resolves the configured
branch from the configured remote, so a forged request cannot install a commit the
remote does not have. Local modifications are refused, never discarded.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import sqlite3
import subprocess
import sys
import time

from . import config as cfg, db

log = logging.getLogger("keikan.update")

REPO = pathlib.Path(__file__).resolve().parent.parent
REQUEST_NAME = "update.request"
RUNNING_STATES = ("claimed", "fetching", "scanning", "triaging", "reporting")
COLUMNS = ("checked_at", "local_sha", "remote_sha", "behind", "phase", "detail",
           "error", "requested_at", "requested_by")
MAX_ERROR = 500


# ---------------------------------------------------------------- state
def load(conn: sqlite3.Connection) -> dict:
    blank = {k: None for k in COLUMNS}
    blank["behind"] = 0
    try:
        row = conn.execute("SELECT * FROM update_state WHERE id = 1").fetchone()
    except sqlite3.OperationalError:   # pre-migration database: behave as "no update"
        return blank
    if row is None:
        return blank
    state = {k: row[k] for k in COLUMNS}
    state["behind"] = int(state.get("behind") or 0)
    return state


def _write(conn: sqlite3.Connection, **fields) -> None:
    keys = [k for k in fields if k in COLUMNS]
    if not keys:
        return
    sets = ", ".join(f"{k} = ?" for k in keys)
    with db.tx(conn):
        conn.execute(f"UPDATE update_state SET {sets} WHERE id = 1",
                     tuple(fields[k] for k in keys))


def _event(conn: sqlite3.Connection, kind: str, data: dict, level: str = "info") -> None:
    """Local import: views imports this module for the pump gate."""
    from .web import views

    views.log_event(conn, kind, "update", data, level=level)


def _state_dir(conn: sqlite3.Connection) -> pathlib.Path:
    row = conn.execute("PRAGMA database_list").fetchone()
    file = (row[2] if row else "") or ""
    return pathlib.Path(file).resolve().parent if file else pathlib.Path(".")


def _db_file(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return (row[2] if row else "") or ""


def request_file(conn: sqlite3.Connection) -> pathlib.Path:
    return _state_dir(conn) / REQUEST_NAME


# ---------------------------------------------------------------- gate
def maintenance(conn: sqlite3.Connection) -> str:
    """Non-empty while the pipeline must not start anything (requested or applying)."""
    state = load(conn)
    if state["phase"] == "updating":
        return state["detail"] or "an update is in progress"
    if state["phase"] == "requested":
        return "update requested — waiting for the host to restart keikan"
    return ""


# ---------------------------------------------------------------- noticing
def check(conn: sqlite3.Connection, force: bool = False) -> dict:
    """Fetch the branch and record whether HEAD is behind it. Never raises."""
    conf = cfg.load(conn)
    state = load(conn)
    if not force and state["phase"] in ("requested", "updating"):
        return state
    if not force and not bool(conf.get("update.enabled", True)):
        return state

    now = int(time.time() * 1000)
    if not (REPO / ".git").exists():
        return _record(conn, now, error="not a git checkout: self-update is unavailable")

    remote = str(conf.get("update.remote") or "origin")
    branch = str(conf.get("update.branch") or "main")
    try:
        local = _git("rev-parse", "HEAD").strip()
        _git("fetch", "--quiet", remote, branch, timeout=60)
        target = _git("rev-parse", "FETCH_HEAD").strip()
        behind = int(_git("rev-list", "--count", f"HEAD..{target}").strip() or "0")
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        log.warning("update check failed: %s", exc)
        return _record(conn, now, error=str(exc))

    state = _record(conn, now, local_sha=local[:12], remote_sha=target[:12],
                    behind=behind, error=None)
    if behind == 0 and state["phase"] == "failed":
        # The operator fixed it by hand; drop the stale failure.
        _write(conn, phase=None, detail=None, error=None)
        state = load(conn)
    if behind > 0 and bool(conf.get("update.auto_apply", False)) and not state["phase"]:
        request(conn, "auto")
        state = load(conn)
    return state


def _record(conn: sqlite3.Connection, now: int, **fields) -> dict:
    fields["checked_at"] = now
    _write(conn, **fields)
    return load(conn)


# ---------------------------------------------------------------- asking
def request(conn: sqlite3.Connection, actor: str = "user") -> str:
    state = load(conn)
    if state["phase"] in ("requested", "updating"):
        return f"update already {state['phase']}"
    if not state["behind"]:
        return "already up to date"

    payload = {"sha": state["remote_sha"], "at": int(time.time() * 1000), "by": actor}
    path = request_file(conn)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    try:
        path.chmod(0o640)
    except OSError:
        pass
    with db.tx(conn):
        conn.execute(
            "UPDATE update_state SET phase = 'requested', detail = ?, error = NULL, "
            "       requested_at = ?, requested_by = ? WHERE id = 1",
            (f"update to {state['remote_sha']} requested", payload["at"], actor))
        _event(conn, "update.request", payload)
    return (f"update requested — {state['local_sha']} → {state['remote_sha']}; "
            "keikan will stop, update and start again")


def cancel(conn: sqlite3.Connection, actor: str = "user") -> str:
    request_file(conn).unlink(missing_ok=True)
    with db.tx(conn):
        conn.execute(
            "UPDATE update_state SET phase = NULL, detail = NULL, error = NULL, "
            "       requested_at = NULL, requested_by = NULL WHERE id = 1")
        _event(conn, "update.cancel", {"by": actor})
    return "update request cleared"


def recover(conn: sqlite3.Connection) -> None:
    """A web start after an interrupted apply: never leave the pipeline gated forever."""
    if load(conn)["phase"] != "updating":
        return
    with db.tx(conn):
        conn.execute(
            "UPDATE update_state SET phase = 'failed', detail = ?, error = ? WHERE id = 1",
            ("interrupted", "the update was interrupted before it finished"))
        _event(conn, "update.failed", {"error": "interrupted"}, level="error")


# ---------------------------------------------------------------- applying
def requeue_unfinished(conn: sqlite3.Connection) -> int:
    """Hand every in-flight job back to the queue, keeping its place and attempts."""
    marks = ", ".join("?" for _ in RUNNING_STATES)
    with db.tx(conn):
        cur = conn.execute(
            "UPDATE jobs SET state = 'queued', lease_owner = NULL, lease_expires_at = NULL, "
            "                stage_started_at = NULL, work_env = NULL "
            f"WHERE state IN ({marks})", RUNNING_STATES)
        requeued = cur.rowcount
        if requeued:
            _event(conn, "job.requeue", {"jobs": requeued, "reason": "self-update"})
    return requeued


def apply(conn: sqlite3.Connection, force: bool = False) -> dict:
    """Pull, reinstall if needed, migrate, unblock. Raises on failure (state records it)."""
    state = load(conn)
    request_path = request_file(conn)
    if not force and not request_path.exists() and state["phase"] != "requested":
        raise RuntimeError("no update was requested (pass --force to override)")

    conf = cfg.load(conn)
    remote = str(conf.get("update.remote") or "origin")
    branch = str(conf.get("update.branch") or "main")

    with db.tx(conn):
        conn.execute("UPDATE update_state SET phase = 'updating', detail = ?, "
                     "       error = NULL WHERE id = 1",
                     (f"pulling {remote}/{branch}",))
        _event(conn, "update.start", {"from": state["local_sha"], "to": state["remote_sha"]})
    requeued = requeue_unfinished(conn)

    try:
        dirty = _git("status", "--porcelain").strip()
        if dirty:
            raise RuntimeError("the checkout has local changes; commit or stash them first")
        old = _git("rev-parse", "HEAD").strip()
        _git("pull", "--ff-only", "--quiet", remote, branch, timeout=300)
        new = _git("rev-parse", "HEAD").strip()
        changed = [p for p in _git("diff", "--name-only", old, new).split() if p]
        reinstalled = False
        if any(p in ("requirements.txt", "pyproject.toml") for p in changed):
            _pip()
            reinstalled = True
        _init(conn)
        try:
            _verify()
        except Exception:
            # A commit that cannot even import would take the dashboard down with no
            # way back in without SSH. The tree was clean and the pull fast-forwarded,
            # so undoing it is exact; the unit then starts the previous commit.
            _git("reset", "--hard", old)
            _init(conn)
            raise RuntimeError(f"the new commit does not import; rolled back to {old[:12]}")
    except Exception as exc:
        request_path.unlink(missing_ok=True)
        with db.tx(conn):
            conn.execute("UPDATE update_state SET phase = 'failed', error = ?, detail = ? "
                         "WHERE id = 1",
                         (str(exc)[:MAX_ERROR], "update failed; still on the previous commit"))
            _event(conn, "update.failed", {"error": str(exc)[:MAX_ERROR]}, level="error")
        raise

    request_path.unlink(missing_ok=True)
    with db.tx(conn):
        conn.execute(
            "UPDATE update_state SET phase = NULL, detail = ?, behind = 0, local_sha = ?, "
            "       remote_sha = ?, checked_at = ?, error = NULL, requested_at = NULL, "
            "       requested_by = NULL WHERE id = 1",
            (f"updated to {new[:12]}", new[:12], new[:12], int(time.time() * 1000)))
        _event(conn, "update.done", {"from": old[:12], "to": new[:12],
                                     "requeued": requeued, "deps": reinstalled})
    log.info("updated %s -> %s (%s file(s), %s job(s) requeued)",
             old[:12], new[:12], len(changed), requeued)
    return {"ok": True, "from": old[:12], "to": new[:12], "requeued": requeued,
            "deps": reinstalled, "files": len(changed)}


# ---------------------------------------------------------------- subprocesses
def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"     # no credential prompt inside a oneshot
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(argv: list[str], *, timeout: int = 120) -> str:
    proc = subprocess.run(argv, cwd=str(REPO), capture_output=True, text=True,
                          timeout=timeout, env=_env())
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"{' '.join(argv[:3])}: {message[:MAX_ERROR]}")
    return proc.stdout


def _git(*args: str, timeout: int = 90) -> str:
    return _run(["git", *args], timeout=timeout)


def _pip() -> None:
    _run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
          "-q", "-r", str(REPO / "requirements.txt")], timeout=900)


def _init(conn: sqlite3.Connection) -> None:
    argv = [sys.executable, "-m", "keikan"]
    dbfile = _db_file(conn)
    if dbfile:
        argv += ["--db", dbfile]
    argv.append("init")
    _run(argv, timeout=180)


def _verify() -> None:
    """Import the new code before declaring the update good (see apply)."""
    _run([sys.executable, "-c",
          "import keikan, keikan.web.app, keikan.worker.runner, keikan.recon.agent"],
         timeout=120)
