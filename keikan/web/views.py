"""Read queries and operator mutations for the dashboard.

The web process owns operator-visible state on `targets` and `config`.
Anything that needs the worker (a scan actually running) is written to
`commands` instead, so the dashboard never pretends work has happened.

Queue model (see migrations/002_queue_lanes.sql):
  state     active | ignored | archived      lifecycle only
  lane      user | agent                     which board
  position  explicit order inside a lane     operator can drag
  deferred_at                                NULL = scannable; set = paused, still a candidate
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.parse
from typing import Any, Iterable

from .. import config as cfg
from .. import config_docs, db, status, update

REPO_RE = re.compile(
    r"^(?:(?P<host>[a-z0-9.-]+\.[a-z]{2,})[/:])?(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)$", re.I
)
LANES = ("user", "agent")

# Jobs that have not finished; a config change that affects scheduling reaches these too.
UNFINISHED_JOB_STATES = ("queued", "claimed", "fetching", "scanning", "triaging", "reporting")

# Columns every queue row needs, so the template never does a count per row.
_TARGET_COLUMNS = """
  t.*,
  (SELECT COUNT(*) FROM jobs j WHERE j.target_id = t.id) AS job_count,
  (SELECT j.state FROM jobs j WHERE j.target_id = t.id ORDER BY j.id DESC LIMIT 1) AS last_state,
  (SELECT j.finished_at FROM jobs j WHERE j.target_id = t.id
     ORDER BY j.id DESC LIMIT 1) AS last_finished,
  (SELECT COUNT(*) FROM jobs j
     WHERE j.target_id = t.id AND j.state NOT IN ('done','failed','cancelled')) AS active_jobs,
  -- current run metadata: only a job that is still active (running or paused).
  -- A completed scan does not count — otherwise the chip stops meaning "this is
  -- the commit being worked on right now".
  (SELECT j.branch FROM jobs j
     WHERE j.target_id = t.id AND j.state NOT IN ('done','failed','cancelled')
       AND j.branch IS NOT NULL
     ORDER BY j.id DESC LIMIT 1) AS run_branch,
  (SELECT j.committed_at FROM jobs j
     WHERE j.target_id = t.id AND j.state NOT IN ('done','failed','cancelled')
       AND j.committed_at IS NOT NULL
     ORDER BY j.id DESC LIMIT 1) AS run_committed_at,
  (SELECT j.committed_at FROM jobs j
     WHERE j.target_id = t.id AND j.committed_at IS NOT NULL
     ORDER BY j.id DESC LIMIT 1) AS last_scan_at,
  -- the job the play/pause button refers to: latest non-terminal one
  (SELECT j.id FROM jobs j
     WHERE j.target_id = t.id AND j.state NOT IN ('done','failed','cancelled')
     ORDER BY j.id DESC LIMIT 1) AS active_job_id,
  (SELECT j.paused_at FROM jobs j
     WHERE j.target_id = t.id AND j.state NOT IN ('done','failed','cancelled')
       AND j.paused_at IS NOT NULL AND COALESCE(j.paused_by,'user') <> 'preempt'
     ORDER BY j.id DESC LIMIT 1) AS job_hold_at,
  (SELECT j.state FROM jobs j
     WHERE j.target_id = t.id AND j.state NOT IN ('done','failed','cancelled')
     ORDER BY j.id DESC LIMIT 1) AS job_state,
  (SELECT COUNT(*) FROM findings f JOIN jobs j ON f.job_id = j.id
     WHERE j.target_id = t.id AND f.triage_state = 'reachable') AS reachable,
  (SELECT COUNT(*) FROM findings f JOIN jobs j ON f.job_id = j.id
     WHERE j.target_id = t.id AND f.triage_state IN ('pending','uncertain')) AS pending
"""


# ---------------------------------------------------------------- helpers
def now_ms() -> int:
    return int(time.time() * 1000)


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


def log_event(conn: sqlite3.Connection, kind: str, actor: str, data: Any = None,
              level: str = "info", job_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO events (kind, actor, level, job_id, data) VALUES (?, ?, ?, ?, ?)",
        (kind, actor, level, job_id, json.dumps(data) if data is not None else None),
    )


def _get_target(conn: sqlite3.Connection, target_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone()
    if row is None:
        raise ValueError("no such target")
    return row


# ---------------------------------------------------------------- reads
def overview(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """
        SELECT
          (SELECT COUNT(*) FROM targets WHERE state = 'active')                    AS targets,
          (SELECT COUNT(*) FROM targets WHERE state = 'active'
             AND deferred_at IS NULL)                                              AS scannable,
          (SELECT COUNT(*) FROM targets WHERE state = 'active'
             AND deferred_at IS NOT NULL)                                          AS deferred,
          (SELECT COUNT(*) FROM targets WHERE state = 'ignored')                   AS removed,
          (SELECT COUNT(*) FROM targets WHERE state = 'active' AND lane = 'user'
             AND deferred_at IS NULL)                                              AS user_lane,
          (SELECT COUNT(*) FROM targets WHERE state = 'active' AND lane = 'agent'
             AND deferred_at IS NULL)                                              AS agent_lane,
          (SELECT COUNT(*) FROM jobs
             WHERE state NOT IN ('done','failed','cancelled'))                     AS jobs_open,
          (SELECT COUNT(*) FROM jobs WHERE state = 'done')                         AS jobs_done,
          (SELECT COUNT(*) FROM findings
             WHERE triage_state IN ('pending','uncertain','reachable'))            AS findings_open,
          (SELECT COUNT(*) FROM findings WHERE triage_state = 'reachable')         AS findings_reachable,
          (SELECT COALESCE(SUM(tokens_in + tokens_out), 0) FROM llm_calls
             WHERE created_at >= unixepoch('now','start of day') * 1000)           AS tokens_today,
          (SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls
             WHERE created_at >= unixepoch('now','start of day') * 1000)           AS cost_today
        """
    ).fetchone()
    return dict(row)


def board(conn: sqlite3.Connection, lane: str, limit: int = 300) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT {_TARGET_COLUMNS}
        FROM targets t
        WHERE t.state = 'active' AND t.lane = ? AND t.deferred_at IS NULL
        ORDER BY t.position, t.id
        LIMIT ?
        """,
        (lane, limit),
    ).fetchall()


def deferred_targets(conn: sqlite3.Connection, limit: int = 300) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT {_TARGET_COLUMNS}
        FROM targets t
        WHERE t.state = 'active' AND t.deferred_at IS NOT NULL
        ORDER BY t.deferred_at DESC, t.id
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def removed_targets(conn: sqlite3.Connection, limit: int = 300) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT {_TARGET_COLUMNS}
        FROM targets t
        WHERE t.state = 'ignored'
        ORDER BY t.last_seen DESC, t.id
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def boards(conn: sqlite3.Connection) -> dict:
    return {
        "user": board(conn, "user"),
        "agent": board(conn, "agent"),
        "deferred": deferred_targets(conn),
        "removed": removed_targets(conn),
        "positions": queue_positions(conn),
        "running": _running_target_id(conn),
        "blocked": blocked_reasons(conn),
    }


def _running_target_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT target_id FROM jobs WHERE paused_at IS NULL AND state IN "
        "('claimed','fetching','scanning','triaging','reporting') ORDER BY id LIMIT 1"
    ).fetchone()
    return row["target_id"] if row else None


def _queue_order(conn: sqlite3.Connection, exclude: int | None = None) -> list[int]:
    """Priority order of everything *waiting*: prioritized lane first, then position."""
    return [
        r["id"]
        for r in conn.execute(
            """
            SELECT id FROM targets
            WHERE state = 'active' AND deferred_at IS NULL
              AND (? IS NULL OR id <> ?)
            ORDER BY (lane = 'user') DESC, position, id
            """,
            (exclude, exclude),
        )
    ]


def queue_positions(conn: sqlite3.Connection) -> dict[int, int]:
    """Gapless queue number for every target except the runner.

    Every item in the lanes gets a position, including held and failed ones — gaps
    make the board look broken. Why an item is not the runner is shown as a tag instead.
    """
    runner = _running_target_id(conn)
    return {tid: i + 1 for i, tid in enumerate(_queue_order(conn, exclude=runner))}


def blocked_reasons(conn: sqlite3.Connection) -> dict[int, str]:
    """Targets that are in the queue but cannot run right now, and why.

    Held (paused/archived) targets are skipped: they already carry a `paused` tag.
    A failed target should not reach here at all — failures park the target in
    Deferred — but the branch stays as a diagnostic if data drifts.
    """
    runner = _running_target_id(conn)
    eligible = {row["id"] for row in _eligible_targets(conn)}
    reasons: dict[int, str] = {}
    for row in conn.execute(
        """
        SELECT t.id,
               (SELECT j.state FROM jobs j WHERE j.target_id = t.id
                  ORDER BY j.id DESC LIMIT 1) AS last_state,
               EXISTS (SELECT 1 FROM jobs j WHERE j.target_id = t.id
                         AND j.paused_at IS NOT NULL
                         AND j.state NOT IN ('done','failed','cancelled')
                         AND COALESCE(j.paused_by,'user') <> 'preempt') AS held
        FROM targets t
        WHERE t.state = 'active' AND t.deferred_at IS NULL
        """
    ).fetchall():
        if row["id"] == runner or row["id"] in eligible or row["held"]:
            continue
        if row["last_state"] == "failed":
            reasons[row["id"]] = "failed"
        elif row["last_state"] == "done":
            reasons[row["id"]] = "scanned"
        elif row["last_state"] == "queued":
            # queued but not eligible can only mean a retry backoff
            reasons[row["id"]] = "retry"
    return reasons


def queue_number(conn: sqlite3.Connection, target: sqlite3.Row) -> int | None:
    if target["state"] != "active" or target["deferred_at"] is not None:
        return None
    return queue_positions(conn).get(target["id"])


def finding_detail(conn: sqlite3.Connection, finding_id: int) -> dict | None:
    """Everything a human needs to check the agent's verdict without trusting it."""
    finding = conn.execute(
        """
        SELECT f.*, j.commit_sha, j.branch, j.state AS job_state, j.finished_at AS job_at,
               j.id AS job_id, j.agent_summary,
               t.id AS target_id, t.owner, t.repo, t.host, t.url, t.language
        FROM findings f
        JOIN jobs j    ON f.job_id = j.id
        JOIN targets t ON j.target_id = t.id
        WHERE f.id = ?
        """,
        (finding_id,),
    ).fetchone()
    if finding is None:
        return None
    verdicts = conn.execute(
        "SELECT * FROM triage_verdicts WHERE finding_id = ? ORDER BY id DESC",
        (finding_id,),
    ).fetchall()
    evidence: list = []
    if finding["evidence"]:
        try:
            parsed = json.loads(finding["evidence"])
            evidence = parsed if isinstance(parsed, list) else [parsed]
        except (json.JSONDecodeError, TypeError):
            evidence = [{"note": str(finding["evidence"])}]
    evidence = [e if isinstance(e, dict) else {"note": str(e)} for e in evidence]
    steps: list[str] = []
    if finding["repro"]:
        try:
            parsed = json.loads(finding["repro"])
            if isinstance(parsed, list):
                steps = [str(s).strip() for s in parsed if str(s).strip()]
        except (json.JSONDecodeError, TypeError):
            steps = [ln.strip(" -0123456789.") for ln in
                     str(finding["repro"]).splitlines() if ln.strip()]
    summary = ""
    if verdicts:
        summary = (verdicts[0]["reason"] or "").strip()
    return {"finding": finding, "verdicts": verdicts, "evidence": evidence,
            "steps": steps, "summary": summary}


def target_detail(conn: sqlite3.Connection, target_id: int) -> dict | None:
    target = conn.execute(
        f"SELECT {_TARGET_COLUMNS} FROM targets t WHERE t.id = ?", (target_id,)
    ).fetchone()
    if target is None:
        return None
    jobs = conn.execute(
        """
        SELECT j.*,
          (SELECT COUNT(*) FROM findings f WHERE f.job_id = j.id) AS findings,
          (SELECT COUNT(*) FROM findings f WHERE f.job_id = j.id
             AND f.triage_state = 'reachable')                    AS reachable,
          (SELECT COUNT(*) FROM scan_runs s WHERE s.job_id = j.id) AS runs
        FROM jobs j WHERE j.target_id = ? ORDER BY j.id DESC
        """,
        (target_id,),
    ).fetchall()
    findings = conn.execute(
        """
        SELECT f.* FROM findings f JOIN jobs j ON f.job_id = j.id
        WHERE j.target_id = ?
        ORDER BY CASE f.triage_state WHEN 'reachable' THEN 0 WHEN 'uncertain' THEN 1
                                     WHEN 'pending' THEN 2 ELSE 3 END,
                 CASE f.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2
                                 WHEN 'low' THEN 3 ELSE 4 END
        LIMIT 200
        """,
        (target_id,),
    ).fetchall()
    return {"target": target, "jobs": jobs, "findings": findings,
            "queue_number": queue_number(conn, target)}


OPEN_STATES = ("pending", "uncertain", "reachable")

SORTS = {
    # order key -> ORDER BY. Whitelisted, never interpolated from user input.
    "severity": "sev_rank, f.created_at DESC, f.id DESC",
    "found": "f.created_at DESC, sev_rank, f.id DESC",
}


def _as_list(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """One filter value or many; comma lists are accepted for hand-written URLs."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.split(",") if "," in value else [value]
    else:
        parts = list(value)
    return [str(v).strip() for v in parts if str(v).strip()]


def findings_list(conn: sqlite3.Connection,
                  triage: str | list[str] = "open",
                  severity: str | list[str] = "",
                  capability: str | list[str] = "",
                  sort: str = "severity",
                  limit: int = 300) -> list[sqlite3.Row]:
    """Findings with multi-value filters. Any list empty means "no restriction"."""
    clauses, params = [], []

    states: list[str] = []
    for value in _as_list(triage):
        for state in (OPEN_STATES if value == "open" else (value,)):
            if state not in states:
                states.append(state)
    if states:
        clauses.append(f"f.triage_state IN ({','.join('?' * len(states))})")
        params.extend(states)

    severities = _as_list(severity)
    if severities:
        clauses.append(f"f.severity IN ({','.join('?' * len(severities))})")
        params.extend(severities)

    capabilities = _as_list(capability)
    if capabilities:
        clauses.append(f"f.capability IN ({','.join('?' * len(capabilities))})")
        params.extend(capabilities)

    where = " AND ".join(clauses) or "1 = 1"
    order = SORTS.get(sort, SORTS["severity"])
    params.append(limit)
    return conn.execute(
        f"""
        SELECT f.*, j.commit_sha, t.owner, t.repo, t.host, t.id AS target_id,
               CASE f.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                               WHEN 'medium' THEN 2 WHEN 'low' THEN 3
                               WHEN 'info' THEN 4 ELSE 5 END AS sev_rank
        FROM findings f
        JOIN jobs j    ON f.job_id = j.id
        JOIN targets t ON j.target_id = t.id
        WHERE {where}
        ORDER BY {order}
        LIMIT ?
        """,
        params,
    ).fetchall()


def token_report(conn: sqlite3.Connection) -> dict:
    days = conn.execute(
        "SELECT * FROM v_token_totals ORDER BY day DESC, cost_usd DESC LIMIT 120"
    ).fetchall()
    totals = conn.execute(
        """
        SELECT COALESCE(SUM(tokens_in), 0)            AS tokens_in,
               COALESCE(SUM(tokens_out), 0)           AS tokens_out,
               COALESCE(SUM(tokens_cached), 0)        AS tokens_cached,
               COALESCE(SUM(tokens_cached_write), 0)  AS tokens_cached_write,
               COALESCE(SUM(cost_usd), 0)             AS cost_usd,
               COUNT(*)                               AS calls
        FROM llm_calls
        """
    ).fetchone()
    today = conn.execute(
        """
        SELECT COALESCE(SUM(tokens_in + tokens_out + tokens_cached + tokens_cached_write), 0)
                 AS tokens,
               COALESCE(SUM(cost_usd), 0) AS cost
        FROM llm_calls WHERE created_at >= unixepoch('now','start of day') * 1000
        """
    ).fetchone()

    now = now_ms()
    windows = []
    for label, seconds, key in cfg.COST_WINDOWS:
        limit = float(cfg.get(conn, key) or 0)
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS spent, COUNT(*) AS calls "
            "FROM llm_calls WHERE created_at >= ?",
            (now - seconds * 1000,),
        ).fetchone()
        spent = float(row["spent"] or 0)
        windows.append({
            "label": label, "seconds": seconds, "limit": limit, "spent": spent,
            "calls": int(row["calls"] or 0),
            "pct": min(100.0, spent / limit * 100) if limit else 0.0,
            "over": bool(limit) and spent >= limit,
        })

    by_job = conn.execute(
        """
        SELECT j.id AS job_id, j.state, t.id AS target_id, t.owner, t.repo,
               j.tokens_used, j.token_budget, COUNT(c.id) AS calls,
               COALESCE(SUM(c.cost_usd), 0) AS cost
        FROM jobs j
        JOIN targets t ON j.target_id = t.id
        LEFT JOIN llm_calls c ON c.job_id = j.id
        WHERE j.tokens_used > 0 OR c.id IS NOT NULL
        GROUP BY j.id
        ORDER BY j.tokens_used DESC LIMIT 25
        """
    ).fetchall()
    return {"days": days, "totals": dict(totals), "today": dict(today),
            "windows": windows, "by_job": by_job}


def config_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM config ORDER BY key").fetchall()


def config_sections(conn: sqlite3.Connection) -> list[dict]:
    """Config rows grouped by area, each with its one-line description."""
    return config_docs.sections(config_rows(conn))


def extension_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM extensions ORDER BY kind, name").fetchall()


def recent_events(conn: sqlite3.Connection, limit: int = 25) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def logs_for_target(conn: sqlite3.Connection, target_id: int, limit: int = 150) -> list[dict]:
    """One timeline for a target: scanner runs, LLM calls, and agent tool use.

    Everything the system did *because of* this target, newest first. Shell entries
    only appear once the agent exists and records job_id on shell_audit.
    """
    rows: list[dict] = []

    for r in conn.execute(
        """
        SELECT s.tool AS name, s.tool_version AS version, s.exit_code, s.duration_ms,
               s.started_at AS at, s.peak_rss_kb AS rss
        FROM scan_runs s JOIN jobs j ON s.job_id = j.id
        WHERE j.target_id = ?
        """,
        (target_id,),
    ):
        detail = r["version"] or ""
        if r["rss"]:
            detail = f"{detail} · {r['rss'] // 1024} MB".strip(" ·")
        rows.append({
            "kind": "scan", "at": r["at"] or 0, "name": r["name"], "detail": detail,
            "duration_ms": r["duration_ms"],
            "result": "exit " + str(r["exit_code"]) if r["exit_code"] is not None else "—",
            "bad": bool(r["exit_code"]),
        })

    for r in conn.execute(
        """
        SELECT c.model AS name, c.purpose, c.tokens_in, c.tokens_out, c.cost_usd,
               c.latency_ms, c.created_at AS at, c.status
        FROM llm_calls c JOIN jobs j ON c.job_id = j.id
        WHERE j.target_id = ?
        """,
        (target_id,),
    ):
        tokens = (r["tokens_in"] or 0) + (r["tokens_out"] or 0)
        rows.append({
            "kind": "llm", "at": r["at"] or 0, "name": r["name"],
            "detail": f"{r['purpose']} · {tokens:,} tokens · ${(r['cost_usd'] or 0):.4f}",
            "duration_ms": r["latency_ms"], "result": r["status"], "bad": r["status"] != "ok",
        })

    for r in conn.execute(
        """
        SELECT a.argv AS name, a.net_policy, a.exit_code, a.duration_ms, a.ts AS at
        FROM shell_audit a JOIN jobs j ON a.job_id = j.id
        WHERE j.target_id = ?
        """,
        (target_id,),
    ):
        rows.append({
            "kind": "shell", "at": r["at"] or 0, "name": r["name"],
            "detail": f"net {r['net_policy']}", "duration_ms": r["duration_ms"],
            "result": "exit " + str(r["exit_code"]) if r["exit_code"] is not None else "—",
            "bad": bool(r["exit_code"]),
        })

    rows.sort(key=lambda row: row["at"], reverse=True)
    return rows[:limit]


# ---------------------------------------------------------------- ordering
def _ordered_ids(conn: sqlite3.Connection, lane: str) -> list[int]:
    return [
        r["id"]
        for r in conn.execute(
            """
            SELECT id FROM targets
            WHERE state = 'active' AND lane = ? AND deferred_at IS NULL
            ORDER BY position, id
            """,
            (lane,),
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
    target = _get_target(conn, target_id)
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


# ---------------------------------------------------------------- mutations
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
        _schedule_immediately(conn, row["id"], budget, unarchive=True)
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
    target = _get_target(conn, target_id)
    if target["lane"] == lane:
        return "already there"
    if target["deferred_at"] is not None:
        raise ValueError("un-archive the target before moving lanes")
    if lane == "agent" and _running_target_id(conn) == target_id:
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
    _get_target(conn, target_id)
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
    target = _get_target(conn, target_id)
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


RUNNING_STATES = ("claimed", "fetching", "scanning", "triaging", "reporting")
ACTIVE_JOB_STATES = ("queued",) + RUNNING_STATES


def _ensure_job(conn: sqlite3.Connection, target_id: int, budget: int) -> int:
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


def _schedule_immediately(conn: sqlite3.Connection, target_id: int, budget: int,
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
    job_id = _ensure_job(conn, target_id, budget)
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


# A job is eligible when it has no hold, or only a preemption mark. Preemption is not
# an operator hold: a parked job must become eligible again when the slot frees.
ELIGIBLE = "(j.paused_at IS NULL OR j.paused_by = 'preempt')"

PUMP_OWNER = "pump"
LEASE_MS = 300_000
RUNNING_SQL = "('claimed','fetching','scanning','triaging','reporting')"


def _rank(row) -> tuple:
    """Sort key shared by every scheduling decision: prioritized lane, then position."""
    return (0 if row["lane"] == "user" else 1, row["position"], row["id"])


def _eligible_targets(conn: sqlite3.Connection) -> list[sqlite3.Row]:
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


def _slot_holder(conn: sqlite3.Connection):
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


def _user_head(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT id FROM targets WHERE state = 'active' AND deferred_at IS NULL "
        "  AND lane = 'user' ORDER BY position, id LIMIT 1"
    ).fetchone()
    return int(row["id"]) if row else None


def hold_runner_if_buried(conn: sqlite3.Connection, actor: str = "user") -> bool:
    """Dragging the runner below another target is a request to stop it.

    Preemption and this are different promises. `play` parks the old runner with a
    `preempt` mark, which makes it eligible again the moment the slot frees — the
    operator asked for one thing to jump the line, not for the other to be cancelled.
    Moving the *running* row down is the opposite: the operator is done with it, so it
    is held (visible `paused`) and the new top runs. Without this, dragging the runner
    down looks like it did nothing until its turn came round again.
    """
    runner = _slot_holder(conn)
    if runner is None or runner["lane"] != "user":
        return False
    if _user_head(conn) == runner["target_id"]:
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
    runner = _slot_holder(conn)
    if runner is None:
        return 0
    eligible = _eligible_targets(conn)
    if not eligible:
        return 0
    if _rank(eligible[0]) < _rank(runner):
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

    if _slot_holder(conn) is not None:
        return None

    eligible = _eligible_targets(conn)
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
    job_id = _ensure_job(conn, head["id"], budget)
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


def is_globally_paused(conn: sqlite3.Connection) -> bool:
    return bool(cfg.get(conn, "queue.global_paused", False))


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
    return "recon running" if enabled else "recon stopped — scans are unaffected"


def play_target(conn: sqlite3.Connection, target_id: int, actor: str = "user") -> str:
    """Run this now: pause whatever else is running, un-archive, jump to the head."""
    _get_target(conn, target_id)
    budget = int(cfg.get(conn, "triage.budget_per_target", 0) or 0)
    block = status.scan_block(conn)
    with db.tx(conn):
        # With the LLM stopped, "run now" can only mean "next in line": preempting the
        # slot would pause a job that the pump will not replace.
        _, preempted = _schedule_immediately(conn, target_id, budget, unarchive=True,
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
    _get_target(conn, target_id)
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


def add_extension(conn: sqlite3.Connection, kind: str, name: str, spec: str,
                  actor: str = "user") -> None:
    if kind not in ("skill", "tool", "mcp"):
        raise ValueError("kind must be skill, tool or mcp")
    if not name.strip():
        raise ValueError("name is required")
    try:
        parsed = json.loads(spec)
    except json.JSONDecodeError as exc:
        raise ValueError(f"spec is not valid JSON: {exc.msg}") from exc
    with db.tx(conn):
        conn.execute(
            """
            INSERT INTO extensions (kind, name, spec) VALUES (?, ?, ?)
            ON CONFLICT(kind, name) DO UPDATE SET spec = excluded.spec
            """,
            (kind, name.strip(), json.dumps(parsed)),
        )
        log_event(conn, "extension.added", actor, {"kind": kind, "name": name})


def toggle_extension(conn: sqlite3.Connection, ext_id: int, actor: str = "user") -> None:
    with db.tx(conn):
        conn.execute("UPDATE extensions SET enabled = 1 - enabled WHERE id = ?", (ext_id,))
        log_event(conn, "extension.toggled", actor, {"id": ext_id})
