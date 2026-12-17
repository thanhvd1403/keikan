"""Stage 2: a separate, risk-prioritised source-review pass.

Verification answers "is this scanner candidate real?". It cannot answer "what did
the rules miss?". After every candidate has a verdict, a fresh agent session maps
the repository's attack surface in risk order, reads the real code, and saves new
findings (``tool='agent'``) only as ``true`` (with evidence and repro) or
``uncertain`` (with evidence). It can delegate focused areas to background
``reviewer``/``explorer`` subagents using the same OpenCode-inspired task manager as
stage 1.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import time

from .. import config as cfg
from ..agent import Tools, Workspace, register
from ..agent import loop as agent_loop
from ..agent.session import SessionStore
from ..agent.subagents import SubagentSpec, TaskManager, register_task_tools
from ..events import log_event
from .finding_tools import (
    Counters,
    db_file,
    pending_rows,
    register_finish,
    register_save_finding,
)
from .lease import touch

log = logging.getLogger("keikan.review")

SYSTEM = """You are keikan's source-review agent. The verification pass has already \
judged every static-analysis candidate in this repository. Your job is to find real \
vulnerabilities the scanner rules missed, so a bug in the code is not left undiscovered. \
You have the repository at `repo/` (read-only), a writable `work/` directory, and a \
sandboxed shell when available.

Work in risk-priority order. Map the attack surface first, then read the real code and \
follow data flow across files; rules only see one file at a time.

1. Entry points and trust boundaries: HTTP/RPC/GraphQL handlers, CLI arguments, message \
or job consumers, file/archive/upload parsers, webhooks, exported library APIs, smart \
contract external functions.
2. Authentication, authorisation, sessions: missing checks, IDOR, privilege escalation, \
token/JWT/signature validation, password reset, CSRF, replay.
3. Injection and code execution: SQL/NoSQL, command, template/expression, LDAP/XPath, \
deserialisation, eval, path traversal, SSRF, open redirect, XSS/DOM sinks.
4. Secrets and cryptography: committed live credentials, weak randomness, broken crypto, \
key handling, signature checks.
5. Memory, concurrency and logic: races/TOCTOU, resource exhaustion, unsafe defaults, \
integer or rounding mistakes in financial/consensus code, state-machine bugs.
6. Cross-file gaps the rules cannot see: a sanitizer missing on one branch, confusion \
between trust zones, fallback paths, unsafe configuration defaults.

Method:
- Read only the checkout at `repo/` (plus `work/` scratch). Do not use the network, \
do not download upstream repositories or external code, do not extract text from \
local audit PDFs, and do not sleep or wait in the shell; spend your time reading \
repository source and tracing data flow.
- Inspect the repository layout and entry points first. Use `grep`, `read` and `bash`; \
follow callers, middleware, parsers and trust boundaries. Cite `path:line`.
- You may delegate independent areas or questions to background subagents with `task`. \
`subagent_type: "reviewer"` audits a focused area and can save its own findings; \
`"explorer"` answers a read-only data-flow question. Fresh subagents have no context: \
include paths, APIs, what to check and what you already found. Do not duplicate a \
delegated area; you will be notified automatically with a `<subagent ...>` message.
- Save a new finding with `save_finding` WITHOUT `fingerprint`: pass `path`, `line`, \
`title`, `rule_id` (or omit for `agent-review`), `capability`, `cwe`, `severity`, \
`confidence`, `reason`, `detail`, `repro` and `evidence`. Verdict must be `true` \
(confirmed vulnerability; evidence and repro required) or `uncertain` (evidence \
required). Do not save false leads; if something turns out not to be a bug, drop it \
and mention it in your summary. Full stage-1 verification results for every finding are \
in `work/triage-results.json`; read or grep only the entries for the areas you review \
and do not repeat that verification work. Do not duplicate an existing finding unless \
you have new evidence that changes its verdict.
- `finish` is rejected while background tasks are running. When the risk areas you \
chose are covered (or budget/limits force you to stop), call `finish` with a summary \
of what you reviewed, what you found, and what remains.
- Never modify `repo/`. Never fabricate a finding to look thorough: "no additional \
finding in these areas" is a valid, useful result.
- No step or wall-clock limit is imposed by default. Global dollar spend windows still \
apply and stop the whole pipeline when reached.
"""

STEERING = """
## Operator steering

The operator wrote the following guidance for every review pass. It takes precedence
over the general guidance above where the two disagree; the hard rules (repo/ is
read-only, true needs evidence and repro, never fabricate) still apply.
"""

REVIEWER_SYSTEM = """You are a source-review subagent spawned by keikan's main review \
agent. You have the repository at `repo/` (read-only), `work/` (writable scratch), file \
tools and a sandboxed shell when available.

Audit the focused area described in your task for real vulnerabilities the scanner \
missed. Read the actual code, trace untrusted input to dangerous sinks, check \
sanitisation, authorisation and reachability. Work only from `repo/`; do not use the \
network, download external code, or sleep. Save each new confirmed finding with \
`save_finding` WITHOUT a fingerprint: pass path, line, title, severity, capability, \
confidence, reason, detail, evidence and repro, verdict `true` (evidence+repro required) \
or `uncertain` (evidence required). Do not save false leads. Do not duplicate the \
existing findings recorded in `work/triage-results.json` (read or grep the entries for \
your area when needed). Do not delegate; you cannot spawn subagents. \
Never modify `repo/`. End with `finish` and a concise summary of the area, what you \
found and what you checked clean.
"""

EXPLORER_SYSTEM = """You are a read-only exploration subagent spawned by keikan's \
review agent. You have the repository at `repo/` (read-only), `work/` (writable \
scratch), file tools and a sandboxed shell when available.

Answer the specific layout/data-flow/reachability question in your task. Read real \
code, trace callers and trust boundaries, and return a concise report with `path:line` \
references in your `finish` summary. Work only from `repo/`; do not use the network, \
download external code, or sleep. Do not save findings, do not delegate, and never \
modify `repo/`.
"""


def default_model(conn: sqlite3.Connection) -> str:
    return str(cfg.get(conn, "review.model") or cfg.get(conn, "triage.model")
               or cfg.get(conn, "triage.l1_model") or cfg.get(conn, "llm.model") or "")


def system_prompt(conf: dict) -> str:
    extra = str(conf.get("review.instructions") or "").strip()[:4000]
    return f"{SYSTEM}{STEERING}\n\n{extra}" if extra else SYSTEM


def _stop_factory(job_id: int, wid: str, holder: dict):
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


def _review_task(conn: sqlite3.Connection, job, target, repo, env) -> str:
    lines = [
        f"Repository: {target['owner']}/{target['repo']} @ {job['commit_sha'][:12]} "
        f"(branch {job['branch'] or 'unknown'})",
        f"Language: {target['language'] or 'unknown'} · size {target['size_kb'] or '?'} KB",
        f"Sandbox: backend={env.backend}, bash={'available' if env.bash else 'unavailable'}"
        f" ({'repo/ read-only, work/ writable' if env.bash else 'use read/grep only'}).",
    ]
    try:
        top = sorted(p.name for p in repo.iterdir() if p.name != ".git")
        if top:
            lines.append("Top-level entries: " + ", ".join(top[:60]))
    except OSError:
        pass
    counts = conn.execute(
        "SELECT triage_state, COUNT(*) AS n FROM findings WHERE job_id = ? "
        "GROUP BY triage_state", (job["id"],)).fetchall()
    if counts:
        lines.append("Verified candidates so far: " + ", ".join(
            f"{r['triage_state']}={r['n']}" for r in counts))
    results = conn.execute(
        """
        SELECT f.id, f.fingerprint, f.tool, f.rule_id, f.severity, f.scan_severity,
               f.capability, f.cwe, f.path, f.line, f.col, f.snippet, f.message,
               f.triage_state, f.confidence, f.detail, f.repro, f.evidence,
               f.confirmed_at,
               v.verdict AS verdict, v.reason AS reason, v.stage AS verdict_stage,
               v.model AS verdict_model, v.created_at AS verdict_at,
               (SELECT COUNT(*) FROM triage_verdicts v2
                 WHERE v2.finding_id = f.id) AS verdict_count
        FROM findings f
        LEFT JOIN triage_verdicts v ON v.id = (
            SELECT MAX(v3.id) FROM triage_verdicts v3 WHERE v3.finding_id = f.id)
        WHERE f.job_id = ?
        ORDER BY CASE f.triage_state
                   WHEN 'true' THEN 0 WHEN 'uncertain' THEN 1
                   WHEN 'duplicate' THEN 2 ELSE 3 END,
                 f.path, f.line, f.id
        """,
        (job["id"],)).fetchall()
    results_file = ""
    try:
        env.work.mkdir(parents=True, exist_ok=True)
        target_file = env.work / "triage-results.json"
        target_file.write_text(
            json.dumps([dict(r) for r in results], ensure_ascii=False, indent=1),
            encoding="utf-8")
        results_file = "work/triage-results.json"
    except OSError as exc:
        log.warning("could not write triage-results.json: %s", exc)
    if results_file:
        lines.append("")
        lines.append(
            "Full stage-1 verification results for every finding (id, fingerprint, "
            "scanner/triaged severity, location, verdict, confidence, reason, detail, "
            "repro, evidence and verdict metadata) are in "
            f"`{results_file}`. Read or grep that file yourself for the areas you review "
            "instead of reading everything at once; the read tool supports offset/limit "
            "and caps each response at 50 KB. Build on those results and focus on "
            "vulnerabilities the scanner candidates missed.")
    elif results:
        lines.append("")
        lines.append("Full stage-1 results JSON could not be written; rely on the "
                     "repository and the verdict counts above.")
    saved_agent = conn.execute(
        "SELECT COUNT(*) AS n FROM findings WHERE job_id = ? AND tool = 'agent'",
        (job["id"],)).fetchone()["n"]
    if job["resume_stage"] == "reviewing" or saved_agent:
        lines += [
            "",
            "Resume note: a previous review session was interrupted by a budget window "
            f"({saved_agent} stage-2 agent finding(s) already saved). Continue covering "
            "the remaining high-risk attack surface and do not duplicate already-saved "
            "findings unless you have new evidence that changes a verdict.",
        ]
    lines += [
        "",
        "No step or wall-clock limit is imposed by default; the global dollar windows "
        "still stop everything when reached.",
        "Map the highest-risk attack surface first, delegate independent areas with "
        "`task` when useful, save new findings with `save_finding` (omit `fingerprint`; "
        "verdict true or uncertain only), then call `finish` with a summary of what you "
        "reviewed and what remains.",
    ]
    return "\n".join(lines)


def _review_specs(job, target, repo, env, counters: Counters, model: str):
    def reviewer_tools(conn, llm):
        tools = Tools()
        ws = Workspace(conn, job["id"], repo, env)
        register(ws, tools)
        register_save_finding(tools, conn, job, target, getattr(llm, "model", model), 2,
                              counters, allow_new=True, assigned=None)
        register_finish(tools)
        return tools

    def explorer_tools(conn, llm):
        tools = Tools()
        ws = Workspace(conn, job["id"], repo, env)
        register(ws, tools)
        register_finish(tools)
        return tools

    return {
        "reviewer": SubagentSpec(
            name="reviewer",
            description="Audit a focused area for missed vulnerabilities and save "
                        "true/uncertain findings with evidence (and repro for true).",
            system=REVIEWER_SYSTEM,
            build_tools=reviewer_tools,
        ),
        "explorer": SubagentSpec(
            name="explorer",
            description="Read-only investigation of a focused data-flow or "
                        "reachability question; returns path:line findings.",
            system=EXPLORER_SYSTEM,
            build_tools=explorer_tools,
        ),
    }


def run_review(conn: sqlite3.Connection, job, target, repo, env, *,
               llm_factory=None) -> dict:
    """Run one risk-prioritised review session. Returns a report for the job."""
    started = time.time()
    conf = cfg.load(conn)
    model = default_model(conn)
    if llm_factory is None:
        from ..llm import LLM

        llm_factory = lambda c, p: LLM(c, p, job_id=job["id"], model=model)  # noqa: E731
    llm = llm_factory(conn, "review")
    if not bool(getattr(llm, "configured", True)):
        reason = ""
        if hasattr(llm, "why_unavailable"):
            try:
                reason = str(llm.why_unavailable())
            except Exception:  # noqa: BLE001
                reason = ""
        try:
            llm.close()
        except Exception:  # noqa: BLE001
            pass
        log.warning("source review skipped: %s", reason)
        return {"skipped": reason or "llm not configured"}

    wid = str(job["lease_owner"] or "")
    counters = Counters()
    max_sub = max(0, int(conf.get("agent.max_subagents", 2) or 0))
    max_steps = int(conf.get("agent.max_steps", 0) or 0) or None
    max_seconds = float(conf.get("agent.max_seconds", 0) or 0) or None
    holder: dict = {"manager": None}
    stop_factory = _stop_factory(job["id"], wid, holder)
    manager: TaskManager | None = None
    session = None
    log_event(conn, "review.start", "agent",
              {"job_id": job["id"], "model": getattr(llm, "model", model)},
              job_id=job["id"])
    try:
        # Review is an offline source-reading pass: no network side quests (upstream
        # tarballs/provenance diffs), only the checkout and scratch workspace.
        review_env = dataclasses.replace(env, bash_net=False)
        store = SessionStore(conn)
        session = store.resumable(job_id=job["id"], purpose="review",
                                  agent="review", parent_id=None)
        system = system_prompt(conf)
        if session is None:
            task = _review_task(conn, job, target, repo, review_env)
            session = store.create(
                purpose="review", agent="review",
                title=f"review {target['owner']}/{target['repo']} job {job['id']}",
                job_id=job["id"], model=getattr(llm, "model", model),
                work_dir=str(getattr(review_env, "work", "") or ""),
                system=system, task=task, metadata={"job_id": job["id"]},
            )
            resumed = False
        else:
            # Rebuild the file the session was told to read, then continue the exact
            # persisted conversation; do not restart review from a fresh task. The
            # loop ignores this task text when the session already has messages.
            task = _review_task(conn, job, target, repo, review_env)
            resumed = True
            log.info("job %s resuming review session %s", job["id"], session.id)
        try:
            llm.session_id = session.id
        except Exception:  # noqa: BLE001 - stub LLM
            pass
        tools = Tools()
        ws = Workspace(conn, job["id"], repo, review_env)
        register(ws, tools)
        register_save_finding(tools, conn, job, target, getattr(llm, "model", model), 2,
                              counters, allow_new=True, assigned=None)
        if max_sub > 0 and db_file(conn):
            manager = TaskManager(
                db_file(conn), job_id=job["id"],
                llm_factory=lambda c, p: llm_factory(c, p),
                specs=_review_specs(job, target, repo, review_env, counters, model),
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
            pending = pending_rows(conn, job["id"], None)
            if pending:
                return (f"{len(pending)} finding(s) are still pending verification; "
                        "run the verification pass before finishing review.")
            return None

        register_finish(
            tools, finish_check,
            description="End the review pass. Rejected while background tasks are "
                        "running. Pass a summary of areas reviewed, findings saved, "
                        "and what remains.",
        )
        result = agent_loop.run(
            llm, tools, system, task,
            max_steps=max_steps, max_seconds=max_seconds,
            finish_tool="finish",
            should_stop=stop_factory(conn),
            background=manager,
            session_store=store, session_id=session.id,
        )
        stopped = result.stopped
        if stopped == "cancelled" and ("spend limit" in result.error
                                       or "token budget" in result.error):
            stopped = "budget"
        report = {
            "saved": counters.saved,
            "new": counters.created,
            "true": counters.by_verdict.get("true", 0),
            "uncertain": counters.by_verdict.get("uncertain", 0),
            "steps": result.steps,
            "tool_calls": result.tool_calls,
            "stopped": stopped,
            "summary": result.summary,
            "error": result.error,
            "session_id": session.id,
        }
        log_event(conn, "review.done", "agent", {
            "job_id": job["id"], "new": report["new"], "true": report["true"],
            "uncertain": report["uncertain"], "stopped": report["stopped"],
            "seconds": int(time.time() - started),
            "session_id": session.id, "resumed": resumed,
        }, job_id=job["id"])
        return report
    except Exception as exc:  # noqa: BLE001 - review failure must not lose verified results
        log.warning("source review failed: %s", exc)
        if session is not None:
            try:
                SessionStore(conn).set_status(session.id, "error", error=str(exc))
            except Exception:  # noqa: BLE001
                pass
        return {"error": str(exc), "saved": counters.saved, "new": counters.created,
                "stopped": "error"}
    finally:
        if manager is not None:
            manager.close()
        try:
            llm.close()
        except Exception:  # noqa: BLE001
            pass


__all__ = ["SYSTEM", "default_model", "system_prompt", "run_review"]
