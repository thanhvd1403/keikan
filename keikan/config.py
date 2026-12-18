"""Configuration: defaults in code, overrides in the `config` table.

Every value is JSON so the dashboard can edit it generically and the types stay
honest. Defaults live here (not in SQL) so a fresh DB is fully functional.
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
from typing import Any

DEFAULTS: dict[str, Any] = {    # --- queue -------------------------------------------------------------
    "queue.target_size": 25,          # keep at least this many scannable targets
    "queue.max_active_jobs": 1,       # 0.5 vCPU: never more than one
    "queue.max_attempts": 3,
    "queue.defer_days_after_failure": 7,
    "queue.rescan_after_days": 14,
    "queue.pump_seconds": 5,          # idle fill: how often the slot is refilled
    "queue.global_paused": False,     # the top-bar switch; nothing starts while true
    "queue.retry_backoff_minutes": 2, # first retry; doubles per attempt

    # --- worker ------------------------------------------------------------
    "worker.enabled": True,
    "worker.tick_seconds": 5,
    "worker.lease_minutes": 30,       # a full scan + triage, not a stage
    "worker.heartbeat_seconds": 15,
    "worker.job_dir": "var/jobs",     # per-job scratch + sandbox root, deleted on finish

    # --- updates -----------------------------------------------------------
    "update.enabled": True,
    "update.interval_minutes": 60,    # hourly `git fetch`: cheap, and a prompt is not urgent
    "update.branch": "main",
    "update.remote": "origin",
    "update.auto_apply": False,       # False = banner + button, True = apply on detection

    # --- llm ---------------------------------------------------------------
    # OpenCode Go: OpenAI-compatible chat completions. The adapter sends a client
    # user agent and a stable per-conversation `x-opencode-session` header, which Go
    # requires for routing and prompt caching. A key from the OpenCode Console is the
    # only credential needed.
    "llm.base_url": "https://opencode.ai/zen/go/v1",
    "llm.api_key_env": ["OPENCODE_GO_API_KEY", "OPENCODE_API_KEY", "KEIKAN_LLM_KEY"],
    "llm.model": "deepseek-v4.1-flash",
    "llm.providers": ["opencode-go", "opencode"],  # stripped from the wire model name
    "llm.timeout_s": 300,
    "llm.max_output_tokens": 0,       # 0 = no cap (max_tokens omitted from the request)

    # Prices per 1M tokens, only used when the provider does not report a cost.
    # OpenCode Go reports `opencode.list_cost` on every response, so these can stay 0.
    "llm.pricing": [
        {"model": "*", "in": 0.0, "out": 0.0, "cache_read": 0.0, "cache_write": 0.0},
    ],

    # Dollar windows. 0 = no limit. Each window is a tumbling cycle anchored at its
    # first call: daily starts at its first call and ends 24h later, not calendar
    # midnight and not 24h from the moment the limit is hit.
    "llm.limit_5h_usd": 0.0,
    "llm.limit_daily_usd": 0.0,
    "llm.limit_weekly_usd": 0.0,

    # --- scoring -----------------------------------------------------------
    "scoring.weights": {
        "bounty": 100.0,
        "advisory": 40.0,
        "freshness": 25.0,
        "reach": 20.0,
        "language": 15.0,
        "cost": 30.0,
        "repeat": 50.0,
    },

    # --- recon -------------------------------------------------------------
    "recon.enabled": True,
    "recon.interval_minutes": 60,     # one agent pass every hour: enough to refill, cheap
    "recon.sources": ["github_search", "github_advisories", "osv"],
    "recon.min_stars": 50,
    "recon.languages": [],            # empty = every ast-grep language
    "recon.max_per_run": 50,
    "recon.github_token_env": "KEIKAN_GITHUB_TOKEN",   # optional: raises 10/min to 30/min
    "recon.exa_mcp_url": "https://mcp.exa.ai/mcp",     # free hosted MCP, no key
    "recon.model": "",                # empty = llm.model
    "recon.max_steps": 0,             # 0 = unlimited
    "recon.max_added": 8,             # a queue that grows 50/night never gets scanned
    # Free-text steering, appended to the recon system prompt. Empty = defaults only.
    "recon.instructions": "",

    # --- scanning ----------------------------------------------------------
    "scan.tools": ["ast-grep", "gitleaks"],
    "scan.rules_dir": "",             # empty = the bundled pack in keikan/rules
    "scan.timeout_s": 1800,
    "scan.gitleaks_max_file_mb": 5,   # skip huge generated/data files; 0 = no limit
    "scan.max_repo_mb": 200,
    "scan.cache_dir": "var/cache/repos",
    "scan.cache_cap_mb": 2048,
    "scan.max_findings": 400,
    "scan.min_available_mb": 220,     # refuse to start a scan below this

    # --- triage (the token gate) -------------------------------------------
    "triage.enabled": True,
    "triage.l1_model": "opencode-go/deepseek-v4.1-flash",
    "triage.budget_per_target": 0,      # tokens per job; 0 = unlimited ($ limits still apply)
    "triage.batch_size": 15,            # candidates per verification session; 0 = all
    "triage.model": "",                  # empty = triage.l1_model

    # --- source review (second pass, after every candidate has a verdict) ----
    "review.enabled": True,
    "review.model": "",                  # empty = triage.model or triage.l1_model
    "review.instructions": "",           # free-text steering appended to the review prompt
    "review.unit_max_files": 12,         # files per review unit (a partition size, not a work cap)
    "review.unit_max_bytes": 96000,      # bytes per review unit; large dirs are split, never skipped

    # --- agent / sandbox ---------------------------------------------------
    "agent.max_steps": 0,                # 0 = unlimited
    "agent.max_seconds": 0,              # 0 = unlimited
    "agent.context_tokens": 600000,      # compact before a call above this; 0 = never compact
    "agent.compact_keep_tokens": 15000,  # newest tokens kept verbatim beside the summary
    "agent.max_subagents": 2,            # concurrent background subagents; 0 = no delegation
    "agent.bash_timeout_s": 120,
    "agent.max_output_kb": 50,
    "agent.bash_net": True,              # apt / npm / pip need the network
    "sandbox.backend": "auto",           # auto | bwrap | local
    "sandbox.allow_local": False,        # local is a dev convenience, not a sandbox
    "sandbox.rootfs": "/var/lib/keikan/rootfs",   # base tree, copied per job
    "sandbox.mem_mb": 320,               # apt+npm under 500 MB total needs a hard cap
    "sandbox.cpu_percent": 90,
    "sandbox.min_free_mb": 1500,         # refuse to copy a rootfs below this
    "sandbox.keep_env": False,           # True keeps the per-job rootfs for debugging

    # --- notifications -----------------------------------------------------
    "notify.channel": "telegram",     # telegram | ntfy | none
    "notify.telegram_chat_id": "",
    "notify.telegram_thread_id": "",   # forum topic id; empty/"none" = main thread
    "notify.telegram_token_env": "KEIKAN_TELEGRAM_TOKEN",
    "notify.ntfy_url": "https://ntfy.sh",
    "notify.ntfy_topic_env": "KEIKAN_NTFY_TOPIC",
    "notify.on": ["job_failed", "job_done_true"],
    "notify.max_per_hour": 12,
}

# Dollar cycles, shared by the budget gate and the tokens page. Each cycle starts
# at its first call, not at calendar midnight or when the limit is hit.
COST_WINDOWS = (
    ("5-hour", 5 * 3600, "llm.limit_5h_usd"),
    ("daily", 24 * 3600, "llm.limit_daily_usd"),
    ("weekly", 7 * 86400, "llm.limit_weekly_usd"),
)


def load(conn: sqlite3.Connection) -> dict[str, Any]:
    """Defaults deep-merged with the `config` table."""
    merged = json.loads(json.dumps(DEFAULTS))
    for row in conn.execute("SELECT key, value FROM config"):
        try:
            merged[row["key"]] = json.loads(row["value"])
        except json.JSONDecodeError:
            continue
    return merged


def get(conn: sqlite3.Connection, key: str, fallback: Any = None) -> Any:
    row = conn.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
    if row is None:
        return DEFAULTS.get(key, fallback)
    try:
        return json.loads(row["value"])
    except json.JSONDecodeError:
        return DEFAULTS.get(key, fallback)


def path(conn: sqlite3.Connection, key: str) -> pathlib.Path:
    """A filesystem setting, with relative values anchored to the state directory.

    Defaults are relative ("var/jobs") so a dev checkout stays self-contained. On the
    VM the database is /var/lib/keikan/state.db, so the job dirs and the repo cache
    land beside it — the one tree the systemd units allow the worker to write.
    """
    value = str(get(conn, key) or "")
    p = pathlib.Path(value)
    if p.is_absolute():
        return p
    row = conn.execute("PRAGMA database_list").fetchone()  # (seq, name, file)
    file = (row[2] if row else "") or ""
    if not file:
        return p
    return pathlib.Path(file).resolve().parent / p


def set_value(conn: sqlite3.Connection, key: str, value: Any, actor: str = "user") -> None:
    """Raises ValueError for unparseable input so callers can show a message."""
    from . import db as dbmod

    payload = json.dumps(value)
    with dbmod.tx(conn):
        conn.execute(
            """
            INSERT INTO config (key, value, updated_at, updated_by)
            VALUES (?, ?, unixepoch()*1000, ?)
            ON CONFLICT(key) DO UPDATE
               SET value = excluded.value,
                   updated_at = excluded.updated_at,
                   updated_by = excluded.updated_by
            """,
            (key, payload, actor),
        )


def seed_defaults(conn: sqlite3.Connection) -> int:
    """Write every default into the table so the UI can show and edit them."""
    from . import db as dbmod

    existing = {row["key"] for row in conn.execute("SELECT key FROM config")}
    added = 0
    with dbmod.tx(conn):
        for key, value in DEFAULTS.items():
            if key in existing:
                continue
            conn.execute(
                "INSERT INTO config (key, value, updated_by) VALUES (?, ?, 'defaults')",
                (key, json.dumps(value)),
            )
            added += 1
    return added
