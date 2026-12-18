"""Human-facing documentation for config keys.

Values and defaults live in `config.py`; this module only says what a key means and
which group it belongs to, so the config page can explain itself without the operator
reading source comments. Descriptions stay to one short sentence — the row has to
remain compact.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from .config import DEFAULTS

# id, label, one-line blurb, key prefixes
GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("queue", "Queue",
     "What runs, in what order, and when the scan slot refills.",
     ("queue",)),
    ("worker", "Worker",
     "The process that adopts a claimed job, renews its lease and writes results.",
     ("worker",)),
    ("updates", "Updates",
     "How keikan notices a newer commit on main and replaces itself with it.",
     ("update",)),
    ("recon", "Recon",
     "The periodic discovery pass that finds repositories and adds them to the queue.",
     ("recon",)),
    ("scan", "Scanning",
     "Deterministic scanners that run before a single token is spent.",
     ("scan",)),
    ("triage", "Triage",
     "The LLM agent that verifies scanner candidates and writes the report.",
     ("triage",)),
    ("review", "Review",
     "The second agent pass that looks for bugs the scanner rules missed.",
     ("review",)),
    ("llm", "LLM endpoint",
     "Which gateway and model to call, and how much money may be spent.",
     ("llm",)),
    ("sandbox", "Agent & sandbox",
     "The throwaway environment the triage agent may run code in.",
     ("agent", "sandbox")),
    ("scoring", "Scoring",
     "How signals become a target's priority number.",
     ("scoring",)),
    ("notify", "Notifications",
     "Outbound alerts when a job finishes or fails.",
     ("notify",)),
)

OTHER = ("other", "Other", "Keys added by hand, by a demo seed, or by an extension.")

KEYS: dict[str, str] = {
    # queue
    "queue.target_size": "Aim for this many runnable targets; recon adds more when the queue drains.",
    "queue.max_active_jobs": "Scans allowed to run at once. Keep at 1 on a 0.5–2 vCPU box.",
    "queue.max_attempts": "Attempts before a job is marked failed and its target deferred.",
    "queue.defer_days_after_failure": "How long a target stays archived after a failure.",
    "queue.rescan_after_days": "Rescan a finished target once its last run is this many days old.",
    "queue.pump_seconds": "How often the idle scan slot is refilled from the queue.",
    "queue.global_paused": "Top-bar switch. While on, nothing starts even when the queue has work.",
    "queue.retry_backoff_minutes": "Delay before the first retry; doubles with every later attempt.",

    # worker
    "worker.enabled": "Let the worker process adopt jobs. Off leaves everything queued.",
    "worker.tick_seconds": "How often the worker looks for a claimed job.",
    "worker.lease_minutes": "How long a claim on a job lasts before another worker may take over.",
    "worker.heartbeat_seconds": "How often the running worker renews its lease.",
    "worker.job_dir": "Per-job scratch and sandbox copy; relative paths sit beside the database.",

    # updates
    "update.enabled": "Fetch the remote branch periodically and offer newer commits.",
    "update.interval_minutes": "How often to look for a newer commit on the branch.",
    "update.branch": "Branch to follow; updates must fast-forward, never merge.",
    "update.remote": "Git remote to fetch from, normally origin.",
    "update.auto_apply": "Apply a detected update without asking; off waits for the button.",

    # llm
    "llm.base_url": "OpenAI-compatible endpoint; OpenCode Go is the default gateway.",
    "llm.api_key_env": "Environment variables checked in order for the key. Keys never go in the database.",
    "llm.model": "Default model for recon and triage; a provider/ prefix is stripped on the wire.",
    "llm.providers": "Prefixes removed from model names before they are sent.",
    "llm.timeout_s": "Abort a single completion after this many seconds (default 300).",
    "llm.max_output_tokens": "Output cap for one completion; 0 = no cap (max_tokens is omitted).",
    "llm.pricing": "Per-1M-token prices, used only when the provider reports no cost. '*' is the fallback.",
    "llm.limit_5h_usd": "5h spend cap; cycle starts at first call. At cap, scanning waits for cycle end. 0 = unlimited.",
    "llm.limit_daily_usd": "Daily spend cap; cycle starts at first call. At cap, scanning waits for cycle end. 0 = unlimited.",
    "llm.limit_weekly_usd": "Weekly spend cap; cycle starts at first call. At cap, scanning waits for cycle end. 0 = unlimited.",
    "agent.context_tokens": "Compaction threshold in estimated tokens; 0 = never compact.",
    "agent.compact_keep_tokens": "Newest conversation tokens kept verbatim beside a compaction summary.",

    # scoring
    "scoring.weights": "Points each signal contributes to a target's priority; higher sorts first.",

    # recon
    "recon.enabled": "Run the discovery agent on a timer to add new targets.",
    "recon.interval_minutes": "Minutes between discovery passes; 60 = every hour.",
    "recon.sources": "Intended source list: github search, advisories, osv.",
    "recon.min_stars": "Skip repositories below this star count unless the agent has a strong reason.",
    "recon.languages": "Only add these languages; empty accepts every ast-grep language.",
    "recon.max_per_run": "How many candidates one pass may look at.",
    "recon.github_token_env": "Env var holding a GitHub token; optional, raises the API limit 10 → 30/min.",
    "recon.exa_mcp_url": "Exa MCP endpoint for web search; the hosted server needs no key.",
    "recon.model": "Model for discovery. Empty reuses llm.model.",
    "recon.max_steps": "Steps allowed in one discovery pass; 0 = unlimited.",
    "recon.max_added": "Most targets one pass may add, so the queue cannot outgrow the scanner.",
    "recon.instructions": "Extra guidance appended to the recon system prompt. Plain text; empty = defaults only.",

    # scan
    "scan.tools": "Deterministic scanners run before triage, in this order.",
    "scan.rules_dir": "Extra ast-grep rules; empty uses the bundled pack in keikan/rules.",
    "scan.timeout_s": "Kill a scanner run after this many seconds.",
    "scan.gitleaks_max_file_mb": "Skip gitleaks files larger than this many MB (0 = no limit).",
    "scan.max_repo_mb": "Skip repositories bigger than this.",
    "scan.cache_dir": "Where fetched repository tarballs are cached; relative paths sit beside the database.",
    "scan.cache_cap_mb": "Evict old cached tarballs above this total size.",
    "scan.max_findings": "Stop collecting candidates after this many per scan.",
    "scan.min_available_mb": "Refuse to start a scan when free disk drops below this.",

    # triage
    "triage.enabled": "Run the LLM agent over scanner candidates. Off = deterministic scans, LLM or not.",
    "triage.l1_model": "Model for the verification agent.",
    "triage.budget_per_target": "Token budget for one job. 0 = unlimited.",
    "triage.batch_size": "Candidates per verification session; the job loops until none are pending. 0 = all.",
    "triage.model": "Override for the triage model; empty uses triage.l1_model.",

    # review
    "review.enabled": "Run the source-review pass after every scanner candidate has a verdict.",
    "review.model": "Model for the source-review pass; empty uses triage.model or triage.l1_model.",
    "review.instructions": "Extra guidance appended to the review system prompt. Plain text; empty = defaults only.",
    "review.unit_max_files": "Files per review unit; a partition size, not a cap on total review work.",
    "review.unit_max_bytes": "Bytes per review unit; large directories are split, never silently skipped.",

    # agent / sandbox
    "agent.max_steps": "Steps allowed in one main agent session; 0 = unlimited.",
    "agent.max_seconds": "Wall-clock limit for one agent session; 0 = unlimited.",
    "agent.max_subagents": "Concurrent subagents; 0 disables triage delegation and runs review units one at a time.",
    "agent.bash_timeout_s": "Kill a single bash command after this many seconds.",
    "agent.max_output_kb": "Trim shell output above this size before it reaches the model (default 50 KB).",
    "agent.bash_net": "Allow network inside bash; apt, npm and pip need it.",
    "sandbox.backend": "Isolation for bash: auto (bwrap when present), bwrap, local, or none.",
    "sandbox.allow_local": "Permit the local backend, which runs code unsandboxed on the host.",
    "sandbox.rootfs": "Base rootfs copied per job; build it with sudo ops/mkrootfs.sh.",
    "sandbox.mem_mb": "Memory cap for the sandbox, so the host stays under 500 MB.",
    "sandbox.cpu_percent": "CPU cap for the sandbox, as a percentage of one core.",
    "sandbox.min_free_mb": "Refuse to copy a rootfs when free disk is below this; 0 disables the check.",
    "sandbox.keep_env": "Keep the per-job rootfs after the scan, for debugging.",

    # notify
    "notify.channel": "Where alerts go: telegram, ntfy, or none.",
    "notify.telegram_chat_id": "Chat id to send Telegram alerts to.",
    "notify.telegram_thread_id": "Forum topic/thread id for Telegram alerts (empty or none = main thread).",
    "notify.telegram_token_env": "Env var holding the Telegram bot token.",
    "notify.ntfy_url": "ntfy server base URL.",
    "notify.ntfy_topic_env": "Env var holding the ntfy topic.",
    "notify.on": "Events that send a notification; notify.max_per_hour also applies.",
    "notify.max_per_hour": "Maximum notifications in any one hour.",
}

# Keys that hold free text rather than JSON. The config page renders these as a plain
# textarea (no quotes, no \n escaping) and the setter stores the text as a JSON string,
# so the database stays uniform while the editor stays readable.
TEXT_KEYS = frozenset({
    "recon.instructions",
    "review.instructions",
})

# Optional second line shown under the editor for keys where the obvious reading is
# wrong — e.g. a prompt cannot see what a hard filter already removed.
HINTS: dict[str, str] = {
    "recon.instructions":
        "Appended to the system prompt on every pass. GitHub search hides repos below "
        "recon.min_stars, so lower that floor too if you want small repositories.",
    "review.instructions":
        "Appended to the source-review system prompt on every job, after the built-in "
        "risk-priority guidance.",
}

# Keys that exist but are not read by the current pipeline. Shown with a tag so
# nobody tunes a value that does nothing.
UNUSED = frozenset({
    "queue.target_size",
    "queue.defer_days_after_failure",
    "recon.sources",
    "recon.max_per_run",
})


def _decode_text(raw: Any) -> str:
    """A stored JSON string, rendered as the text the operator typed."""
    if not isinstance(raw, str):
        return str(raw)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    return value if isinstance(value, str) else json.dumps(value)


def _is_default(key: str, raw: Any) -> bool:
    """Compare the stored JSON with the default, type-strictly.

    The config table is the source of truth for values, so `updated_by` cannot answer
    this: a default written by init and a value typed back by the operator look the
    same. Comparing bytes of canonical JSON also survives reformatting in the editor.
    """
    if key not in DEFAULTS:
        return False            # a key we never shipped is, by definition, not default
    try:
        stored = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return False
    try:
        return json.dumps(stored, sort_keys=True) == json.dumps(DEFAULTS[key], sort_keys=True)
    except (TypeError, ValueError):
        return False


def _group_for(key: str) -> tuple[str, str, str]:
    for group_id, label, blurb, prefixes in GROUPS:
        for prefix in prefixes:
            if key == prefix or key.startswith(prefix + "."):
                return group_id, label, blurb
    return OTHER


def sections(rows: Iterable[Any]) -> list[dict]:
    """Group config rows into ordered panels, each with its key descriptions.

    Rows are `sqlite3.Row`s (or anything keyed like them) already sorted by key, so
    order inside a group is alphabetical. Groups follow GROUPS, unknown keys last.
    """
    buckets: dict[str, dict] = {}
    for row in rows:
        key = row["key"]
        group_id, label, blurb = _group_for(key)
        bucket = buckets.setdefault(group_id, {
            "id": group_id, "label": label, "blurb": blurb, "rows": [],
        })
        raw = row["value"]
        is_text = key in TEXT_KEYS
        bucket["rows"].append({
            "key": key,
            "value": raw,
            "text": is_text,
            "text_value": _decode_text(raw) if is_text else "",
            "hint": HINTS.get(key, ""),
            "changed": not _is_default(key, raw),
            "desc": KEYS.get(key, ""),
            "unused": key in UNUSED,
        })
    ranked = {gid: i for i, (gid, *_rest) in enumerate(GROUPS)}
    return sorted(buckets.values(), key=lambda b: ranked.get(b["id"], len(GROUPS)))
