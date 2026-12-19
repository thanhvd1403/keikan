"""Stage 1: verify every static-analysis candidate, one verdict at a time.

ast-grep finds sinks. Whether a sink is a vulnerability depends on something a regex
cannot see: is the argument attacker-controlled, is there a sanitizer between the
input and the sink, is this file even reachable from a route?

The main verification agent receives candidates in batches and must save a verdict
for each assigned fingerprint (`true`, `false`, `uncertain`, `duplicate`) before
`finish` is accepted. It may do the work itself or delegate independent candidates
to background subagents with the `task` tool (OpenCode-inspired; see
`keikan/agent/subagents.py`). `finish` also rejects while any child is still running.

The outer loop keeps opening sessions for the next pending batch until none remain,
so a configured LLM plus `triage.enabled` means no candidate is silently left pending.
After every candidate has a verdict, stage 2 (`review.py`) runs a separate,
risk-prioritised source-review pass.
"""

from __future__ import annotations

import logging
import sqlite3

from .. import config as cfg
from .. import sandbox
from ..agent import Tools, Workspace, register
from ..agent import loop as agent_loop
from ..agent.session import SessionStore
from ..agent.subagents import SubagentSpec, TaskManager, register_task_tools
from ..events import log_event
from ..llm import BudgetStop, LLM, LLMError
from . import review
from .finding_tools import (
    VERDICTS,
    Counters,
    db_file,
    pending_rows,
    register_finish,
    register_save_finding,
)
from .lease import touch

log = logging.getLogger("keikan.triage")

SYSTEM = """You are keikan's verification agent for static-analysis candidates in a \
public repository. You have the repository at `repo/` (read-only), a writable `work/` \
directory, and a sandboxed shell when available.

For EVERY candidate in this batch you must decide a verdict and save it with \
`save_finding`:
- **true** — a real vulnerability: attacker-controlled input reaches the sink without \
an effective sanitizer, and the code is reachable from a request handler, job consumer, \
CLI entry point, or exported library API. You must be able to name the path from input \
to sink. `true` requires `evidence` and `repro`.
- **false** — not a vulnerability or unreachable: dead code, a test/fixture/example, a \
build script that never runs in production, every path to it sanitised or parameterised, \
a placeholder secret, etc. `false` requires `evidence`.
- **uncertain** — you cannot establish either without guessing. This is a valid and \
common answer; a confident wrong verdict is worse than an honest one. `uncertain` \
requires `evidence`.
- **duplicate** — the same defect as another candidate; name that candidate's \
fingerprint in `reason`.

How to work:
1. Read the candidate list, then verify candidates one by one. Save a preliminary \
verdict with `save_finding` as soon as you have read enough to judge; update it later \
if more evidence changes your mind. Do not wander through the repository for many steps \
before your first save_finding.
2. You may verify candidates yourself or delegate independent verification to \
background subagents with the `task` tool. Use `subagent_type: "verifier"` for a \
candidate (or a small set of candidates) and `"explorer"` for a focused data-flow \
question. A fresh subagent starts with no context: include the candidate fingerprint(s), \
path:line, rule, message, snippet and what you want checked. Launch independent tasks \
together when it helps; do not duplicate work you delegated. You will be notified \
automatically with a `<subagent ...>` message when a child finishes; keep working on \
non-overlapping candidates in the meantime.
3. Trace data flow with `grep` (ripgrep-backed regex), `ast_grep` (structural AST \
patterns such as `eval($X)`), `read` and `bash`: entry points, callers, sanitizers, \
configuration. Cite `path:line` in `evidence` for every verdict.
4. `finish` is rejected while any assigned candidate is still pending or any background \
task is still running. When every candidate in this batch has a saved verdict, call \
`finish` with a one-paragraph summary.
5. `repo/` is evidence: never write to it. Use `work/` for scratch files.
6. Never mark `true` to be safe. A false report costs more than a miss; if you cannot \
point at the sink and show the steps that reach it, use `uncertain`. A sure `false` is \
also useful; silence is not.
7. Test code, docs, fixtures and examples are not true unless they ship in the published \
artifact and are invoked in production. A secret found by gitleaks is true only if it is \
a live credential, not a placeholder, test key or public value. Severity is impact × \
reachability; do not inflate it.
8. No step or wall-clock limit is imposed by default. The global dollar spend windows \
still apply and stop the whole pipeline when reached.
"""

VERIFIER_SYSTEM = """You are a verification subagent spawned by keikan's main \
verification agent. You have the repository at `repo/` (read-only), `work/` (writable \
scratch), file tools and a sandboxed shell when available.

Verify the candidate(s) described in your task by tracing source to sink with `grep`, \
`ast_grep`, `read` and `bash`. For each assigned candidate, call `save_finding` with its \
fingerprint \
and:
- verdict `true` (confirmed vulnerability, requires `evidence` and `repro`),
- `false` (not a vulnerability or unreachable, requires `evidence`),
- `uncertain` (requires `evidence`), or
- `duplicate` (name the other fingerprint in `reason`).

Save a verdict as soon as you have enough evidence; you may update it later. Do not \
report new findings and do not delegate; you cannot spawn subagents. Never modify \
`repo/`. End with `finish` and a concise summary of the verdicts and evidence. Never \
mark `true` to be safe.
"""

EXPLORER_SYSTEM = """You are an exploration subagent spawned by keikan's main agent. \
You have the repository at `repo/` (read-only), `work/` (writable scratch), file tools \
and a sandboxed shell when available.

Investigate the specific data-flow or reachability question in your task. Read real \
code, trace callers, sanitizers and entry points, and return a concise report with \
`path:line` references in your `finish` summary. Do not save verdicts, do not report \
new findings, do not delegate, and never modify `repo/`.
"""


def default_model(conn: sqlite3.Connection) -> str:
    return str(cfg.get(conn, "triage.model") or cfg.get(conn, "triage.l1_model") or "")


def pending_candidates(conn: sqlite3.Connection, job_id: int,
                       limit: int = 0) -> list[sqlite3.Row]:
    sql = """
        SELECT * FROM findings
        WHERE job_id = ? AND triage_state = 'pending'
        ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                               WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END,
                 CASE WHEN path LIKE 'test/%' OR path LIKE '%/test/%'
                           OR path LIKE 'tests/%' OR path LIKE '%/tests/%'
                           OR path LIKE '%/__tests__/%' OR path LIKE '%fixtures%'
                           OR path LIKE '%testdata%' OR path LIKE '%/snapshot/%'
                           OR path LIKE '%/snapshots/%' OR path LIKE '%.test.%'
                           OR path LIKE '%.spec.%' OR path LIKE '%/vendor/%'
                           OR path LIKE '%/node_modules/%' THEN 1 ELSE 0 END,
                 created_at, id
    """
    if limit and limit > 0:
        return conn.execute(sql + " LIMIT ?", (job_id, limit)).fetchall()
    return conn.execute(sql, (job_id,)).fetchall()


def _pending_count(conn: sqlite3.Connection, job_id: int) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM findings WHERE job_id = ? AND triage_state = 'pending'",
        (job_id,)).fetchone()[0] or 0)


def _verdict_counts(conn: sqlite3.Connection, job_id: int) -> dict[str, int]:
    rows = conn.execute(
        "SELECT triage_state, COUNT(*) AS n FROM findings WHERE job_id = ? "
        "GROUP BY triage_state", (job_id,)).fetchall()
    return {r["triage_state"]: int(r["n"]) for r in rows}


def _stop_factory(job_id: int, wid: str, holder: dict):
    """A per-connection stop/renew predicate shared by the main session and children."""

    def factory(conn: sqlite3.Connection):
        def check() -> str | None:
            manager = holder.get("manager")
            if manager is not None and manager.fatal:
                return manager.fatal
            reason = touch(conn, job_id, wid)
            if reason:
                if manager is not None:
                    manager.halt(reason)
                return reason
            return None

        return check

    return factory


def _verify_task(target, job, batch: list[sqlite3.Row], total_pending: int,
                 batch_limit: int, env: sandbox.Env) -> str:
    lines = [
        f"Repository: {target['owner']}/{target['repo']} @ {job['commit_sha'][:12]} "
        f"(branch {job['branch'] or 'unknown'})",
        f"Language: {target['language'] or 'unknown'} · size {target['size_kb'] or '?'} KB",
        f"This batch: {len(batch)} candidate(s); {total_pending} pending for this job "
        f"(batch size {batch_limit if batch_limit else 'unlimited'}).",
        "Token budget: unlimited for this job unless a global dollar window is reached.",
        f"Sandbox: backend={env.backend}, bash={'available' if env.bash else 'unavailable'}"
        f" ({'repo/ read-only, work/ writable' if env.bash else 'use read/grep only'}).",
        "",
        "Candidates (severity, rule, location, fingerprint):",
    ]
    for i, c in enumerate(batch, 1):
        lines.append(
            f"{i}. [{c['severity']}] {c['tool']}:{c['rule_id']} "
            f"{c['path']}:{c['line'] or '?'} fp={c['fingerprint']}")
        if c["message"]:
            lines.append(f"   {str(c['message'])[:200]}")
        if c["snippet"]:
            lines.append(f"   > {str(c['snippet'])[:240]}")
    lines += [
        "",
        "Verify each candidate above and call save_finding with every fingerprint. "
        "Delegate independent candidates or focused questions with task when useful. "
        "finish is accepted only after every candidate in this batch has a verdict "
        "and no background task is running.",
    ]
    return "\n".join(lines)


def _build_verify_tools(conn, job, target, repo, env, assigned: set[int],
                        counters: Counters, stage: int, *, allow_new: bool = False,
                        model: str) -> Tools:
    """File/shell + save_finding + finish (subagent surface; no task tool)."""
    tools = Tools()
    ws = Workspace(conn, job["id"], repo, env)
    register(ws, tools)
    register_save_finding(tools, conn, job, target, model, stage, counters,
                          allow_new=allow_new, assigned=assigned)
    register_finish(tools)
    return tools


def _verify_specs(job, target, repo, env, assigned: set[int], counters: Counters,
                  model: str) -> dict[str, SubagentSpec]:
    def verifier_tools(conn, llm):
        return _build_verify_tools(conn, job, target, repo, env, assigned, counters, 1,
                                   allow_new=False, model=getattr(llm, "model", model))

    def explorer_tools(conn, llm):
        tools = Tools()
        ws = Workspace(conn, job["id"], repo, env)
        register(ws, tools)
        register_finish(tools)
        return tools

    return {
        "verifier": SubagentSpec(
            name="verifier",
            description="Verify assigned finding(s) and save true/false/uncertain "
                        "verdicts with evidence (and repro for true).",
            system=VERIFIER_SYSTEM,
            build_tools=verifier_tools,
        ),
        "explorer": SubagentSpec(
            name="explorer",
            description="Read-only investigation of a specific data-flow or "
                        "reachability question; returns path:line findings.",
            system=EXPLORER_SYSTEM,
            build_tools=explorer_tools,
        ),
    }


def _run_verify_session(conn, job, target, repo, env, batch: list[sqlite3.Row],
                        counters: Counters) -> dict:
    wid = str(job["lease_owner"] or "")
    model = default_model(conn)
    llm = LLM(conn, "triage", job_id=job["id"], model=model)
    if not llm.configured:
        reason = llm.why_unavailable()
        llm.close()
        return {"stopped": "error", "error": reason, "steps": 0, "tool_calls": 0}

    assigned = {int(r["id"]) for r in batch}
    max_sub = max(0, int(cfg.get(conn, "agent.max_subagents", 2) or 0))
    max_steps = int(cfg.get(conn, "agent.max_steps", 0) or 0) or None
    max_seconds = float(cfg.get(conn, "agent.max_seconds", 0) or 0) or None
    holder: dict = {"manager": None}
    stop_factory = _stop_factory(job["id"], wid, holder)
    manager: TaskManager | None = None
    try:
        store = SessionStore(conn)
        session = store.resumable(job_id=job["id"], purpose="triage",
                                  agent="triage", parent_id=None)
        task = _verify_task(target, job, batch, _pending_count(conn, job["id"]),
                            int(cfg.get(conn, "triage.batch_size", 15) or 0), env)
        if session is None:
            session = store.create(
                purpose="triage", agent="triage",
                title=(f"triage {target['owner']}/{target['repo']} job {job['id']} "
                       f"batch {len(batch)}"),
                job_id=job["id"], model=getattr(llm, "model", model),
                work_dir=str(getattr(env, "work", "") or ""),
                system=SYSTEM, task=task,
                metadata={"job_id": job["id"], "batch": len(batch)},
            )
        else:
            log.info("job %s resuming triage session %s", job["id"], session.id)
        try:
            llm.session_id = session.id
        except Exception:  # noqa: BLE001 - stub LLM
            pass
        tools = Tools()
        ws = Workspace(conn, job["id"], repo, env)
        register(ws, tools)
        register_save_finding(tools, conn, job, target, llm.model, 1, counters,
                              allow_new=False, assigned=assigned)
        if max_sub > 0 and db_file(conn):
            manager = TaskManager(
                db_file(conn), job_id=job["id"],
                llm_factory=lambda c, p: LLM(c, p, job_id=job["id"], model=model),
                specs=_verify_specs(job, target, repo, env, assigned, counters, model),
                max_concurrency=max_sub, max_steps=max_steps, max_seconds=max_seconds,
                stop_factory=stop_factory, parent_session_id=session.id,
            )
            holder["manager"] = manager
            register_task_tools(tools, manager)

        def finish_check() -> str | None:
            if manager is not None:
                running = manager.running()
                if running:
                    labels = ", ".join(f"{t.id} ({t.description})" for t in running)
                    return (f"{len(running)} background task(s) still running: {labels}. "
                            "Wait for their reports or call task_cancel before finishing.")
            pending = pending_rows(conn, job["id"], sorted(assigned))
            if pending:
                listed = "; ".join(
                    f"{r['fingerprint']} ({r['path']}:{r['line'] or '?'})"
                    for r in pending[:12]
                )
                more = " …" if len(pending) > 12 else ""
                return (f"{len(pending)} assigned candidate(s) still pending: {listed}{more}. "
                        "Call save_finding for each before finishing.")
            return None

        register_finish(
            tools, finish_check,
            description="End this verification session. Rejected while assigned "
                        "candidates are pending or background tasks are running. "
                        "Pass a one-paragraph summary.",
        )
        result = agent_loop.run(
            llm, tools, SYSTEM, task,
            max_steps=max_steps, max_seconds=max_seconds,
            finish_tool="finish",
            should_stop=stop_factory(conn),
            background=manager,
            session_store=store, session_id=session.id,
        )
        stopped = result.stopped
        # A child's budget stop halts the parent too (manager.fatal); the parent loop
        # sees it as a cancel reason, so normalise it back to a budget stop for job.py.
        if stopped == "cancelled" and ("spend limit" in result.error
                                       or "token budget" in result.error):
            stopped = "budget"
        return {
            "stopped": stopped,
            "error": result.error,
            "summary": result.summary,
            "steps": result.steps,
            "tool_calls": result.tool_calls,
            "session_id": session.id,
        }
    finally:
        if manager is not None:
            manager.close()
        try:
            llm.close()
        except Exception:  # noqa: BLE001
            pass


def triage(conn: sqlite3.Connection, job, target, repo, *,
           keep_env: bool = False) -> dict:
    """Run verification (and the separate review pass). Returns a report for the job.

    `keep_env=True` leaves sandbox cleanup to the caller (job.py), so a job parked
    at a triage/review checkpoint keeps its copied rootfs and work directory.
    """
    enabled = bool(cfg.get(conn, "triage.enabled", True))
    review_on = bool(cfg.get(conn, "review.enabled", True))
    initial_pending = _pending_count(conn, job["id"])

    if not enabled:
        return {"skipped": "triage.enabled is false", "candidates": initial_pending,
                "pending_before": initial_pending, "saved": 0, "true": 0,
                "stopped": "skipped"}
    if initial_pending == 0 and not review_on:
        return {"skipped": "no candidates", "candidates": 0, "pending_before": 0,
                "saved": 0, "true": 0, "stopped": "skipped"}

    model = default_model(conn)
    probe = LLM(conn, "triage", job_id=job["id"], model=model)
    if not probe.configured:
        reason = probe.why_unavailable()
        probe.close()
        log.warning("triage skipped: %s", reason)
        return {"skipped": reason, "candidates": initial_pending, "saved": 0,
                "true": 0, "stopped": "skipped"}
    probe.close()

    env = None
    try:
        env = sandbox.create_env(conn, job["id"], repo)
        Workspace(conn, job["id"], repo, env)   # create the repo link once

        counters = Counters()
        totals = {"steps": 0, "tool_calls": 0}
        summaries: list[str] = []
        batches = 0
        stopped = "done"
        error = ""
        stalls = 0
        batch_limit = int(cfg.get(conn, "triage.batch_size", 15) or 0)

        while initial_pending > 0:
            batch = pending_candidates(conn, job["id"], batch_limit)
            if not batch:
                break
            before_total = _pending_count(conn, job["id"])
            session = _run_verify_session(conn, job, target, repo, env, batch, counters)
            batches += 1
            totals["steps"] += int(session.get("steps") or 0)
            totals["tool_calls"] += int(session.get("tool_calls") or 0)
            if session.get("summary"):
                summaries.append(str(session["summary"]))
            stopped = str(session.get("stopped") or "error")
            if session.get("error"):
                error = str(session["error"])
            after_total = _pending_count(conn, job["id"])
            if after_total == 0:
                break
            if stopped in ("cancelled", "error", "budget"):
                break
            if after_total < before_total:
                stalls = 0
            else:
                stalls += 1
            if stalls >= 2:
                error = error or (f"triage made no progress over {stalls} sessions; "
                                  f"{after_total} candidate(s) still pending")
                stopped = "stalled"
                break

        counts = _verdict_counts(conn, job["id"])
        final_pending = _pending_count(conn, job["id"])
        total_findings = conn.execute(
            "SELECT COUNT(*) AS n FROM findings WHERE job_id = ?", (job["id"],)
        ).fetchone()["n"]
        if not initial_pending:
            prior_summary = ("No static-analysis candidates to verify."
                             if not total_findings else
                             "Verification was completed in an earlier session.")
        else:
            prior_summary = ""
        phase1 = {
            "candidates": initial_pending,
            "pending_before": initial_pending,
            "saved": counters.saved,
            "true": counts.get("true", 0),
            "false": counts.get("false", 0),
            "uncertain": counts.get("uncertain", 0),
            "duplicate": counts.get("duplicate", 0),
            "steps": totals["steps"],
            "tool_calls": totals["tool_calls"],
            "batches": batches,
            "stopped": stopped if initial_pending else "skipped",
            "summary": "\n\n".join(s for s in summaries if s)[:8000] or prior_summary,
            "error": error,
            "pending_after": final_pending,
        }
        report = dict(phase1)
        fatal = bool(error) or stopped in ("cancelled", "error", "budget", "stalled")
        if review_on and not fatal and final_pending == 0:
            # From here on a budget park resumes review rather than marking the job
            # done with an incomplete stage-2 pass.
            conn.execute("UPDATE jobs SET resume_stage = 'reviewing' WHERE id = ?",
                         (job["id"],))
            review_model = review.default_model(conn)
            rv = review.run_review(
                conn, job, target, repo, env,
                llm_factory=lambda c, p: LLM(c, p, job_id=job["id"], model=review_model),
            )
            report["review"] = rv
            parts = [phase1["summary"]]
            if rv.get("summary"):
                parts.append(str(rv["summary"]))
            if rv.get("error"):
                parts.append(f"source review stopped: {rv['error']}")
            report["summary"] = "\n\n".join(p for p in parts if p)[:8000]
        report["tokens"] = conn.execute(
            "SELECT tokens_used FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0]
        log_event(conn, "triage.done", "agent", {
            "job_id": job["id"], "candidates": initial_pending, "batches": batches,
            "true": phase1["true"], "false": phase1["false"],
            "uncertain": phase1["uncertain"], "pending_after": final_pending,
            "stopped": phase1["stopped"],
        }, job_id=job["id"])
        return report
    except (LLMError, BudgetStop) as exc:
        log.warning("triage aborted: %s", exc)
        return {"error": str(exc), "candidates": initial_pending,
                "pending_before": initial_pending, "saved": 0, "true": 0,
                "stopped": "budget" if isinstance(exc, BudgetStop) else "error"}
    except sandbox.SandboxError as exc:
        log.warning("triage could not open a sandbox: %s", exc)
        return {"error": f"sandbox: {exc}", "candidates": initial_pending}
    finally:
        if env is not None and not keep_env:
            sandbox.destroy(conn, env)


__all__ = ["VERDICTS", "SYSTEM", "default_model", "pending_candidates", "triage"]
