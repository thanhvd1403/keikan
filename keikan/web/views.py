"""Read queries and settings for the dashboard.

The queue lives in `keikan.queue`: `scheduler.py` owns the scan slot and
`commands.py` owns play/pause/reorder. The worker imports that package, so it must
not depend on this one. What stays here is the read models the templates need, the
settings and extensions editors, and a re-export of the queue's public names so
`web.app` keeps a single import.

The dashboard never fakes work: anything requiring the worker is written to
`commands`, and the worker updates `jobs` as it goes.

Queue model (see migrations/002_queue_lanes.sql):
  state     active | ignored | archived      lifecycle only
  lane      user | agent                     which board
  position  explicit order inside a lane     operator can drag
  deferred_at                                NULL = scannable; set = paused, still a candidate
"""

from __future__ import annotations

import json
import sqlite3
import time

from .. import config as cfg
from .. import config_docs, db
from ..events import log_event
from ..queue import (
    add_target,
    enqueue_job,
    is_globally_paused,
    move,
    pause_target,
    play_target,
    pump,
    reorder,
    set_deferred,
    set_global_paused,
    set_ignored,
    set_lane,
    set_recon_enabled,
)
from ..queue.model import UNFINISHED_JOB_STATES, eligible_targets, running_target_id

# The queue moved out of this module; web.app and the suites still import these names
# through `views`, so list them as intentional re-exports.
__all__ = [
    "add_target", "enqueue_job", "is_globally_paused", "move",
    "pause_target", "play_target", "pump", "reorder", "set_deferred",
    "set_global_paused", "set_ignored", "set_lane", "set_recon_enabled",
]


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
        "running": running_target_id(conn),
        "blocked": blocked_reasons(conn),
    }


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
    runner = running_target_id(conn)
    return {tid: i + 1 for i, tid in enumerate(_queue_order(conn, exclude=runner))}


def blocked_reasons(conn: sqlite3.Connection) -> dict[int, str]:
    """Targets that are in the queue but cannot run right now, and why.

    Held (paused/archived) targets are skipped: they already carry a `paused` tag.
    A failed target should not reach here at all — failures park the target in
    Deferred — but the branch stays as a diagnostic if data drifts.
    """
    runner = running_target_id(conn)
    eligible = {row["id"] for row in eligible_targets(conn)}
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


# ---------------------------------------------------------------- settings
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
