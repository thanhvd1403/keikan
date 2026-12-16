"""Operator commands: the buttons, the drag, and the JSON API behind them.

Anything that changes the queue and must also run it goes through pump() here, so
the web and the worker never disagree about what "play" means.
"""

from __future__ import annotations

import json
import re
import sqlite3
import urllib.parse
from typing import Iterable

from .. import config as cfg, db, status
from ..events import log_event
from .model import LANES, get_target, running_target_id
from .scheduler import hold_runner_if_buried, pump, schedule_immediately

REPO_RE = re.compile(
    r"^(?:(?P<host>[a-z0-9.-]+\.[a-z]{2,})[/:])?(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)$", re.I
)


def parse_repo(text: str) -> tuple[str, str, str, str]:
    """Accept 'owner/repo', 'github.com/owner/repo' or a full https URL."""
    raw = text.strip()
    if "://" in raw:
        parts = urllib.parse.urlparse(raw)
        host = (parts.hostname or "github.com").lower()
        path = parts.path.strip("/")
    else:
        m = REPO_RE.match(raw)
        if not m:
            raise ValueError("expected owner/repo or a repository URL")
        host = (m.group("host") or "github.com").lower()
        path = f"{m.group('owner')}/{m.group('repo')}"

    # Canonical hostname, not a short code: 'github.com', never 'github'.
    # Otherwise the same repo arrives twice under two host values.
    host = host.removeprefix("www.").rstrip(".")
    path = path.removesuffix(".git").strip("/")
    bits = [b for b in path.split("/") if b]
    if len(bits) < 2:
        raise ValueError("expected owner/repo")
    owner, repo = bits[0], bits[1]
    return host, owner, repo, f"https://{host}/{owner}/{repo}"


def _ordered_ids(conn: sqlite3.Connection, lane: str) -> list[int]:
    rescan_ms = int(cfg.get(conn, "queue.rescan_after_days", 14) or 14) * 86_400_000
    return [
        r["id"]
        for r in conn.execute(
            """
            SELECT t.id FROM targets t
            WHERE t.state = 'active' AND t.lane = ? AND t.deferred_at IS NULL
              AND NOT (
                COALESCE((SELECT j.state FROM jobs j WHERE j.target_id = t.id
                          ORDER BY j.id DESC LIMIT 1), '') = 'done'
                AND COALESCE((SELECT j.finished_at FROM jobs j WHERE j.target_id = t.id
                              ORDER BY j.id DESC LIMIT 1), 0)
                    >= unixepoch()*1000 - ?
              )
            ORDER BY t.position, t.id
            """,
            (lane, rescan_ms),
        )
    ]


def _write_order(conn: sqlite3.Connection, ids: Iterable[int]) -> None:
    conn.executemany(
        "UPDATE targets SET position = ? WHERE id = ?",
        [(i, target_id) for i, target_id in enumerate(ids)],
    )


def reorder(conn: sqlite3.Connection, lane: str, ids: list[int], actor: str = "user") -> None:
    """Persist a full drag result. The id set must match the board exactly,
    so a stale browser tab cannot silently drop or duplicate rows."""
    if lane not in LANES:
        raise ValueError("unknown lane")
    current = _ordered_ids(conn, lane)
    if sorted(ids) != sorted(current):
        raise ValueError("board changed underneath you — reload and try again")
    with db.tx(conn):
        _write_order(conn, ids)
        hold_runner_if_buried(conn, actor)
        pump(conn)
        log_event(conn, "queue.reorder", actor, {"lane": lane, "count": len(ids)})


def move(conn: sqlite3.Connection, target_id: int, direction: str,
         actor: str = "user") -> str:
    """Single-step move; works without JavaScript and is the keyboard path."""
    target = get_target(conn, target_id)
    if target["deferred_at"] is not None:
        raise ValueError("deferred targets are not ordered")
    ids = _ordered_ids(conn, target["lane"])
    i = ids.index(target_id)
    j = i - 1 if direction == "up" else i + 1
    if j < 0 or j >= len(ids):
        return "already at the edge"
    ids[i], ids[j] = ids[j], ids[i]
    with db.tx(conn):
        _write_order(conn, ids)
        hold_runner_if_buried(conn, actor)
        pump(conn)
    return "moved"


def add_target(conn: sqlite3.Connection, text: str, actor: str = "user") -> int:
    """Manual adds join the prioritised queue and start immediately: the operator
    asked for this repo, and the prioritised queue owns the scan slot."""
    host, owner, repo, url = parse_repo(text)
    budget = int(cfg.get(conn, "triage.budget_per_target", 0) or 0)
    with db.tx(conn):
        pos = conn.execute(
            "SELECT COALESCE(MIN(position), 1) - 1 AS p FROM targets "
            "WHERE lane = 'user' AND state = 'active'"
        ).fetchone()["p"]
        conn.execute(
            """
            INSERT INTO targets (host, owner, repo, url, state, lane, position, score)
            VALUES (?, ?, ?, ?, 'active', 'user', ?, 0)
            ON CONFLICT(host, owner, repo) DO UPDATE
              SET state = 'active',
                  lane = 'user',
                  deferred_at = NULL,
                  last_seen = unixepoch()*1000
            """,
            (host, owner, repo, url, pos),
        )
        row = conn.execute(
            "SELECT id FROM targets WHERE host = ? AND owner = ? AND repo = ?",
            (host, owner, repo),
        ).fetchone()
        schedule_immediately(conn, row["id"], budget, unarchive=True)
        pump(conn)
        log_event(conn, "target.added", actor, {"target_id": row["id"], "repo": f"{owner}/{repo}"})
    return int(row["id"])


def set_lane(conn: sqlite3.Connection, target_id: int, lane: str, actor: str = "user") -> str:
    """pin: bottom of the prioritized queue, without starting it.

    Deliberately does not touch jobs, holds or the running slot: prioritising is not
    the same request as running. unpin: bottom of the agent queue, refused while the
    target holds the slot (the runner always lives in the prioritized lane).
    """
    if lane not in LANES:
        raise ValueError("unknown lane")
    target = get_target(conn, target_id)
    if target["lane"] == lane:
        return "already there"
    if target["deferred_at"] is not None:
        raise ValueError("un-archive the target before moving lanes")
    if lane == "agent" and running_target_id(conn) == target_id:
        raise ValueError("pause the running target before moving it to the agent queue")

    with db.tx(conn):
        position = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM targets "
            "WHERE lane = ? AND state = 'active'",
            (lane,),
        ).fetchone()["p"]
        conn.execute(
            "UPDATE targets SET lane = ?, position = ? WHERE id = ?",
            (lane, position, target_id),
        )
        pump(conn)
        log_event(conn, "target.lane", actor, {"target_id": target_id, "lane": lane})
    return "prioritized — queued at the bottom" if lane == "user" else "moved to the agent queue"


def set_deferred(conn: sqlite3.Connection, target_id: int, deferred: bool,
                 actor: str = "user") -> str:
    """Archive is not a timer: the row keeps its lane and its position.

    Archiving also holds its jobs, so a target cannot keep scanning from the folded
    section; un-archiving releases the hold and lets the scheduler place it.
    """
    get_target(conn, target_id)
    with db.tx(conn):
        conn.execute(
            "UPDATE targets SET deferred_at = CASE WHEN ? THEN unixepoch()*1000 ELSE NULL END "
            "WHERE id = ?",
            (1 if deferred else 0, target_id),
        )
        if deferred:
            conn.execute(
                "UPDATE jobs SET paused_at = unixepoch()*1000, paused_by = 'archive' "
                "WHERE target_id = ? AND paused_at IS NULL "
                "  AND state IN ('queued','claimed','fetching','scanning','triaging','reporting')",
                (target_id,),
            )
        else:
            # release only the archive hold; a deliberate per-item hold must survive
            conn.execute(
                "UPDATE jobs SET paused_at = NULL, paused_by = NULL "
                "WHERE target_id = ? AND paused_by = 'archive' "
                "  AND state NOT IN ('done','failed','cancelled')",
                (target_id,),
            )
        pump(conn)
        log_event(conn, "target.defer" if deferred else "target.undefer", actor,
                  {"target_id": target_id})
    return "archived" if deferred else "back in the queue"


def set_ignored(conn: sqlite3.Connection, target_id: int, ignored: bool,
                actor: str = "user") -> str:
    target = get_target(conn, target_id)
    if ignored and target["deferred_at"] is None:
        raise ValueError("defer the target before deleting it")
    with db.tx(conn):
        if ignored:
            conn.execute("UPDATE targets SET state = 'ignored' WHERE id = ?", (target_id,))
        else:
            conn.execute("UPDATE targets SET state = 'active' WHERE id = ?", (target_id,))
        pump(conn)
        log_event(conn, "target.ignore" if ignored else "target.restore", actor,
                  {"target_id": target_id})
    return "removed" if ignored else "restored"


def set_global_paused(conn: sqlite3.Connection, paused: bool, actor: str = "user") -> str:
    """Top-bar switch. Stopping holds everything; starting releases only its own holds,
    so a per-item hold survives a global round-trip."""
    with db.tx(conn):
        conn.execute(
            """
            INSERT INTO config (key, value, updated_at, updated_by)
            VALUES ('queue.global_paused', ?, unixepoch()*1000, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                           updated_at = excluded.updated_at,
                                           updated_by = excluded.updated_by
            """,
            (json.dumps(bool(paused)), actor),
        )
        if paused:
            conn.execute(
                "UPDATE jobs SET paused_at = unixepoch()*1000, paused_by = 'global' "
                "WHERE paused_at IS NULL "
                "  AND state IN ('claimed','fetching','scanning','triaging','reporting')"
            )
        else:
            conn.execute(
                "UPDATE jobs SET paused_at = NULL, paused_by = NULL "
                "WHERE paused_by = 'global' AND state NOT IN ('done','failed','cancelled')"
            )
            pump(conn)
        log_event(conn, "queue.global", actor, {"paused": bool(paused)})
    if paused:
        return "paused"
    # The switch can be released while the LLM is still stopped; do not claim it started.
    block = status.scan_block(conn)
    return f"waiting — {block}" if block else "running"


def set_recon_enabled(conn: sqlite3.Connection, enabled: bool, actor: str = "user") -> str:
    """Recon-only switch. Deliberately separate from the global pause: discovery can be
    noisy or expensive while the queue is still worth draining."""
    cfg.set_value(conn, "recon.enabled", bool(enabled), actor)
    with db.tx(conn):
        log_event(conn, "recon.toggle", actor, {"enabled": bool(enabled)})
    return "recon running" if enabled else "recon stopped - scans are unaffected"


def request_recon_now(conn: sqlite3.Connection, actor: str = "user") -> str:
    """Ask the worker to run one recon pass now and reset the 4-hour timer.

    The dashboard never runs the LLM itself: the request lands in `commands` and the
    worker picks it up before the next scan. This is an explicit operator request, so
    it runs even while the automatic recon switch (`recon.enabled`) is off; only a
    missing/spent LLM blocks it. The actual run writes recon_runs.started_at, which is
    the timer recon_due() reads, so the next automatic pass is 4 hours later.
    """
    block = status.llm_block(conn)
    if block:
        raise ValueError(block)
    with db.tx(conn):
        row = conn.execute(
            "SELECT id FROM commands WHERE kind = 'recon_now' "
            "AND state IN ('new', 'taken') ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            return "recon already requested - waiting for the worker"
        cur = conn.execute(
            "INSERT INTO commands (kind, payload, created_by) VALUES ('recon_now', '{}', ?)",
            (actor,),
        )
        log_event(conn, "recon.request", actor, {"command_id": cur.lastrowid})
    return "recon requested - it starts as soon as the worker is free, then the 4h timer resets"


def play_target(conn: sqlite3.Connection, target_id: int, actor: str = "user") -> str:
    """Run this now: pause whatever else is running, un-archive, jump to the head."""
    get_target(conn, target_id)
    budget = int(cfg.get(conn, "triage.budget_per_target", 0) or 0)
    block = status.scan_block(conn)
    with db.tx(conn):
        # With the LLM stopped, "run now" can only mean "next in line": preempting the
        # slot would pause a job that the pump will not replace.
        _, preempted = schedule_immediately(conn, target_id, budget, unarchive=True,
                                             preempt=not block)
        pump(conn)
        log_event(conn, "target.play", actor, {"target_id": target_id,
                                               "preempted": preempted,
                                               "blocked": bool(block)})
    if block:
        return f"queued at the top — {block}"
    if preempted:
        return f"running now — paused {preempted} other job{'s' if preempted != 1 else ''}"
    return "running now"


def pause_target(conn: sqlite3.Connection, target_id: int, actor: str = "user") -> str:
    """Hold the running job and let the next target take the slot.

    The paused item is *not* moved: the pump lifts the next eligible target above it,
    which makes the paused item #1 by construction.
    """
    get_target(conn, target_id)
    with db.tx(conn):
        n = conn.execute(
            """
            UPDATE jobs SET paused_at = unixepoch()*1000, paused_by = 'user'
            WHERE target_id = ? AND paused_at IS NULL
              AND state IN ('queued','claimed','fetching','scanning','triaging','reporting')
            """,
            (target_id,),
        ).rowcount
        pump(conn)
        log_event(conn, "target.pause", actor, {"target_id": target_id, "jobs": n})
    return "paused" if n else "nothing to pause"


def enqueue_job(conn: sqlite3.Connection, target_id: int, actor: str = "user") -> bool:
    """Create a queued job. commit_sha='' is resolved by the fetcher.

    Returns False when a job for this target is already pending (UNIQUE violation),
    which is the intended duplicate guard.
    """
    target = conn.execute("SELECT id, score FROM targets WHERE id = ?", (target_id,)).fetchone()
    if target is None:
        raise ValueError("no such target")
    budget = int(cfg.get(conn, "triage.budget_per_target", 0) or 0)
    try:
        with db.tx(conn):
            conn.execute(
                """
                INSERT INTO jobs (target_id, commit_sha, state, priority, token_budget)
                VALUES (?, '', 'queued', ?, ?)
                """,
                (target_id, target["score"], budget),
            )
            pump(conn)
            log_event(conn, "job.enqueued", actor, {"target_id": target_id})
        return True
    except sqlite3.IntegrityError:
        return False
