"""One place that answers "is this thing actually working?".

The dashboard and `keikan doctor` both call this. It is deliberately not a health
check that returns 200: a scanner that is not installed, an LLM with no key and a
worker that stopped an hour ago are all *degraded*, and each has a different fix.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sqlite3
import time

from . import __version__, config as cfg, db, sandbox


def _llm(conn: sqlite3.Connection) -> dict:
    base = str(cfg.get(conn, "llm.base_url") or "")
    names = cfg.get(conn, "llm.api_key_env") or []
    if isinstance(names, str):
        names = [names]
    key_env = next((n for n in names if os.environ.get(str(n))), "")
    model = str(cfg.get(conn, "llm.model") or "")
    enabled = bool(cfg.get(conn, "llm.enabled", True))
    ok = bool(enabled and base and key_env and model)
    if ok:
        why = ""
    elif not enabled:
        why = "llm.enabled is false"
    elif not base:
        why = "llm.base_url is empty"
    elif not key_env:
        why = f"no API key in {', '.join(str(n) for n in names)}"
    else:
        why = "llm.model is empty"
    return {"ok": ok, "base_url": base, "model": model, "key_env": key_env, "why": why}


def _worker(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT * FROM workers ORDER BY last_seen DESC LIMIT 1").fetchone()
    if row is None:
        return {"ok": False, "why": "worker never started", "last_seen": None}
    age = int(time.time() - (row["last_seen"] or 0) / 1000)
    return {"ok": age < 90, "why": "" if age < 90 else f"last seen {age}s ago",
            "id": row["id"], "pid": row["pid"], "last_seen": row["last_seen"],
            "started_at": row["started_at"], "note": row["note"]}


def _scanners() -> dict:
    """Checked without importing worker code: the dashboard must stay a light process."""
    import pathlib
    import sys

    from .proc import which

    def find(name: str) -> str | None:
        found = which(name)
        if found:
            return found
        here = pathlib.Path(sys.executable).parent
        for candidate in (here / name, here / f"{name}.exe"):
            if candidate.exists():
                return str(candidate)
        return None

    tools = {"ast-grep": find("ast-grep") or find("sg"), "gitleaks": find("gitleaks")}
    return {"ok": bool(tools["ast-grep"]), "tools": tools,
            "why": "" if tools["ast-grep"] else "ast-grep not installed"}


def llm_block(conn: sqlite3.Connection) -> str:
    """Why no LLM work can run right now ("" = clear).

    Two causes: the endpoint/key is not configured, or a dollar window is spent. Both
    are checked here rather than in the adapter so the queue, the worker and the web
    process all see the same answer.
    """
    from .llm import LLM, BudgetStop

    llm = LLM(conn, "gate")
    try:
        if not llm.configured:
            return llm.why_unavailable() or "llm not configured"
        try:
            # Zero estimate: this asks "has a window already been reached", without
            # reserving room for a call we are not making.
            llm._check_budget(0)
        except BudgetStop as exc:
            return str(exc)
        return ""
    finally:
        llm.close()


def scan_block(conn: sqlite3.Connection) -> str:
    """Why scanning must not start ("" = clear).

    Triage is the only consumer of a checkout, so a deterministic scan that can never
    be triaged is wasted CPU and disk. A spent window or a missing key therefore stops
    the whole pipeline, not just the calls. `triage.enabled=false` is an explicit
    decision to run without an LLM, so it is not a block.
    """
    if not bool(cfg.get(conn, "triage.enabled", True)):
        return ""
    return llm_block(conn)


def runtime(conn: sqlite3.Connection) -> dict:
    counts = conn.execute(
        """
        SELECT (SELECT COUNT(*) FROM targets WHERE state='active' AND deferred_at IS NULL) AS queued,
               (SELECT COUNT(*) FROM jobs WHERE state IN
                  ('claimed','fetching','scanning','triaging','reporting')) AS running,
               (SELECT COUNT(*) FROM findings WHERE triage_state='pending') AS pending,
               (SELECT COUNT(*) FROM findings WHERE triage_state='reachable') AS reachable
        """
    ).fetchone()
    return {
        "version": __version__,
        "db": str(db.db_path().resolve()),
        "queue": dict(counts),
        "worker": _worker(conn),
        "llm": _llm(conn),
        "scanners": _scanners(),
        "sandbox": sandbox.describe(conn),
        "disk": sandbox.disk_usage(conn),
        "free_mb": shutil.disk_usage(".").free // (1024 * 1024),
    }


def _worker_unit_installed() -> bool:
    """The worker unit's MemoryMax is the cap when systemd-run --scope is unavailable."""
    return any(pathlib.Path(p).exists() for p in (
        "/etc/systemd/system/keikan-worker.service",
        "/usr/lib/systemd/system/keikan-worker.service",
        "/lib/systemd/system/keikan-worker.service",
    ))


def doctor(conn: sqlite3.Connection) -> list[tuple[str, bool, str]]:
    """(label, ok, detail) rows for the CLI."""
    rt = runtime(conn)
    caps = rt["sandbox"]["caps"]
    capped = caps != "none" or _worker_unit_installed()
    if caps != "none":
        cap_detail = f"systemd-run scope ({caps})"
    elif _worker_unit_installed():
        cap_detail = "covered by keikan-worker.service MemoryMax=300M"
    else:
        cap_detail = "no cap: no systemd-run scope and no worker unit"
    rows = [
        ("database", True, rt["db"]),
        ("worker", rt["worker"]["ok"], rt["worker"].get("why") or rt["worker"].get("id", "")),
        ("llm", rt["llm"]["ok"], rt["llm"]["why"] or f"{rt['llm']['model']} @ {rt['llm']['base_url']}"),
        ("ast-grep", rt["scanners"]["ok"],
         str(rt["scanners"]["tools"].get("ast-grep") or "not installed")),
        ("gitleaks", True,
         str(rt["scanners"]["tools"].get("gitleaks") or "not installed (optional)")),
        ("sandbox", rt["sandbox"]["backend"] not in ("none", "invalid"),
         f"{rt['sandbox']['backend']} - rootfs "
         f"{'ready' if rt['sandbox']['rootfs_ready'] else 'missing'}"
         + (f" - {rt['sandbox']['error']}" if rt["sandbox"]["error"] else "")),
        ("memory cap", capped, cap_detail),
        ("disk", rt["free_mb"] > 1000, f"{rt['free_mb']} MB free"),
    ]
    return rows
