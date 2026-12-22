"""Stage 2: unit-based source review with a deterministic coverage ledger.

The workflow follows Cloudflare's ``security-audit-skill`` unit-review mode
(MIT; see ``THIRD_PARTY_NOTICES.md``): a deterministic planner splits the checkout
into non-overlapping units (small directory groups, or parts of large directories),
each unit gets its own independent reviewer session, and a coverage ledger records
which files were assigned, reviewed, or excluded with a reason. After every unit is
done, one cross-unit session resolves leads/open questions and looks for defects that
span unit boundaries, building on the unit summaries and ``work/triage-results.json``
instead of duplicating the unit reviews.

Reviewer sessions and the cross-unit session are persisted like every other agent
session. A budget stop keeps completed units done and resumes unfinished unit
sessions and the cross-unit session in place.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import config as cfg
from ..agent import Tools, Workspace, register
from ..agent import loop as agent_loop
from ..agent.session import SessionStore
from ..events import log_event
from . import review_plan as rp
from .finding_tools import (
    Counters,
    db_file,
    pending_rows,
    register_finish,
    register_save_finding,
)
from .lease import touch

log = logging.getLogger("keikan.review")

SYSTEM = """You are keikan's source-review agent leading the cross-unit pass of a \
unit-based security audit. The deterministic planner split this repository into \
non-overlapping units, and a separate reviewer agent read every file in each unit \
completely before this session started. Your job is not to repeat their work: build on \
their coverage ledger, summaries, notes and saved findings to find what one unit could \
not see.

You have the repository at `repo/` (read-only), a writable `work/` directory, `read`, \
`grep` (ripgrep-backed regex), `ast_grep` (structural AST patterns), and a sandboxed \
shell when available.

Read these first in `work/`:
- `review-coverage.md` and `review-coverage.json`: every unit, its status, summary \
and the list of excluded files/directories with reasons.
- `unit-notes/*.md`: each unit reviewer's covered files, findings, leads for other \
units and open questions.
- `triage-results.json` and `review-findings.json`: all saved findings and stage-1 \
verdicts so far; grep/read only the entries you need and do not repeat verification.

Cross-unit method:
1. Resolve every lead and open question in the unit notes. Check a lead in the file it \
points to (use `grep` or `ast_grep` to find related call sites) and save a finding only \
when the attack path is real and in scope.
2. Look for defects that need two units to see: a state one flow ends and another still \
accepts, a check one sibling path makes and another omits, a helper whose contract is \
misused across files, a cross-file data flow, a missing control on one branch, a \
root cause repeated in several files, or a dangerous default/configuration affecting \
another unit.
3. Group findings that share one root cause and avoid creating duplicate findings. \
Do not re-review a unit from scratch unless its notes mark a concrete gap, and never \
re-report an existing finding unless you have new evidence that changes its verdict.
4. Save a new finding with `save_finding` WITHOUT `fingerprint`: pass `path`, `line`, \
`title`, `rule_id` (or omit for `agent-review`), `capability`, `cwe`, `severity`, \
`confidence`, `reason`, `detail`, `repro` and `evidence`. Verdict must be `true` \
(confirmed vulnerability; evidence and repro required) or `uncertain` (evidence \
required). Do not save false leads; mention dropped candidates in your summary.

Rules:
- Read only the checkout at `repo/` (plus `work/` scratch). Do not use the network, \
do not download upstream repositories or external code, do not extract text from \
local audit PDFs, and do not sleep or wait in the shell; spend your time reading \
repository source and tracing data flow.
- `finish` is rejected while any finding is pending verification. Review the cross-unit \
leads and attack surface, then call `finish` with a summary of what you resolved, \
what you found, and what remains uncertain.
- Never modify `repo/`. Never fabricate a finding to look thorough: "no additional \
cross-unit finding" is a valid, useful result.
- No step or wall-clock limit is imposed by default. Global dollar spend windows \
still apply and stop the whole pipeline when reached.
"""

STEERING = """
## Operator steering

The operator wrote the following guidance for every review pass. It takes precedence
over the general guidance above where the two disagree; the hard rules (repo/ is
read-only, true needs evidence and repro, never fabricate) still apply.
"""

REVIEWER_SYSTEM = """You are keikan's unit source-review agent responsible for one \
unit of a repository audit. You have the repository at `repo/` (read-only), `work/` \
(writable scratch), file tools and a sandboxed shell when available.

The audit is divided into non-overlapping units. Review ONLY the files listed for your \
unit, and read every one of them completely. Read a file outside your unit only when a \
concrete contract or call site is needed to judge one of your files; do not audit other \
units or chase unrelated callers. Report a defect whose cause is outside your unit in \
your notes as a lead instead of reviewing that file. Your unit has not been reviewed by \
anyone else, and no other reviewer will read your files.

Scope and efficiency:
- Prefer `read`, `grep` and `ast_grep` over shell commands for reading and searching; \
use `bash` only when those tools cannot do the job. Do not re-read files or repeat the \
same search.
- Stop exploring once the two passes, required evidence and notes are complete. No step \
limit is imposed, but that is not a target to exhaust.

Method:
1. Read every file of your unit completely (use `read` with offset/limit for long \
files; for a file marked too large for one read, cover it in chunks to the end).
2. Pass 1 - code that is present: identify entry points and untrusted inputs (HTTP/RPC \
handlers, CLI arguments, files/archives/uploads, webhooks, messages, environment, \
stored data written by another principal), follow each input to dangerous operations \
(SQL/shell/template/expression/deserialisation, file paths, URLs, auth decisions, \
crypto, resource use), and check sanitisation, authorisation and reachability. Use \
`grep` (ripgrep-backed regex) and `ast_grep` (structural AST patterns such as \
`db.query($Q, $$$ARGS)`) to find call sites structurally; `read` the real lines before \
judging them.
3. Pass 2 - controls that should be present: for each entry point and sensitive \
operation ask what control must exist (authentication, per-object authorisation, \
tenant isolation, input validation, output encoding, CSRF, replay protection, limits, \
safe defaults, secret handling). A missing control is often invisible unless asked for.
4. Use `work/triage-results.json` (grep/read only entries for your files) to see the \
stage-1 verification verdicts. Do not repeat verification work; focus on what the \
scanner candidates and stage-1 verdicts may have missed. Also avoid duplicating the \
other findings saved for your files.
5. Save each new confirmed finding with `save_finding` WITHOUT a fingerprint: pass \
`path`, `line`, `title`, `severity`, `capability`, `cwe`, `confidence`, `reason`, \
`detail`, `repro` and `evidence`. Verdict must be `true` (evidence and repro required) \
or `uncertain` (evidence required). Do not save false leads; drop them and mention \
them only if useful.
6. Write `work/unit-notes/<unit>.md` (writable) with these short sections:
   - `## Covered files` - the unit files you actually read, and any file left unread;
   - `## Findings` - one line per finding saved (path:line, title, verdict);
   - `## Leads for other units` - `path:line` and what another unit should check;
   - `## Open questions` - anything you could not establish.
7. Call `finish` with a concise summary of the area, what you found, and what you \
checked clean.

Rules:
- Work only from `repo/`; do not use the network, download upstream repositories or \
external code, do not extract text from local audit PDFs, and do not sleep or wait in \
the shell.
- Do not save false leads, do not fabricate findings, and do not delegate (you cannot \
spawn subagents). Never modify `repo/`; write scratch only under `work/`.
- No step or wall-clock limit is imposed by default. Global dollar spend windows \
still apply and stop the whole pipeline when reached.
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


def unit_system_prompt(conf: dict) -> str:
    extra = str(conf.get("review.instructions") or "").strip()[:4000]
    return f"{REVIEWER_SYSTEM}{STEERING}\n\n{extra}" if extra else REVIEWER_SYSTEM


class _ReviewControl:
    """Shared stop predicate for the unit and cross-unit sessions of one run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.fatal = ""

    def halt(self, reason: str) -> None:
        with self._lock:
            if not self.fatal:
                self.fatal = str(reason or "review interrupted")

    def check(self, conn: sqlite3.Connection, job_id: int, wid: str) -> str | None:
        with self._lock:
            if self.fatal:
                return self.fatal
        reason = touch(conn, job_id, wid)
        if reason:
            self.halt(reason)
            return reason
        return None


def _findings_rows(conn: sqlite3.Connection, job_id: int) -> list[dict]:
    rows = conn.execute(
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
        (job_id,)).fetchall()
    return [dict(r) for r in rows]


def _write_findings_json(conn: sqlite3.Connection, job_id: int, env, filename: str) -> str:
    try:
        env.work.mkdir(parents=True, exist_ok=True)
        target_file = env.work / filename
        target_file.write_text(
            json.dumps(_findings_rows(conn, job_id), ensure_ascii=False, indent=1),
            encoding="utf-8")
        return f"work/{filename}"
    except OSError as exc:
        log.warning("could not write %s: %s", filename, exc)
        return ""


def _scope_map(plan: dict, unit_id: str) -> list[str]:
    """A compact map of which unit owns each file, for one unit prompt."""
    files_meta = plan.get("files", {})
    total = len(files_meta)
    out: list[str] = []
    if total <= 300:
        for unit in plan.get("units", []):
            for path in unit.get("files", []):
                meta = files_meta.get(path) or {}
                label = "this unit" if unit["id"] == unit_id else unit["id"]
                out.append(f"- `repo/{path}` ({meta.get('lines', '?')} lines, {label})")
        return out
    own_dirs = set()
    for unit in plan.get("units", []):
        if unit["id"] == unit_id:
            for path in unit.get("files", []):
                own_dirs.add(str(path.rsplit("/", 1)[0] if "/" in path else "."))
    dirs: dict[str, dict] = {}
    for unit in plan.get("units", []):
        for path in unit.get("files", []):
            directory = str(path.rsplit("/", 1)[0] if "/" in path else ".")
            if directory in own_dirs:
                meta = files_meta.get(path) or {}
                label = "this unit" if unit["id"] == unit_id else unit["id"]
                out.append(f"- `repo/{path}` ({meta.get('lines', '?')} lines, {label})")
                continue
            row = dirs.setdefault(directory, {"files": 0, "units": []})
            row["files"] += 1
            if unit["id"] not in row["units"]:
                row["units"].append(unit["id"])
    for directory in sorted(dirs):
        row = dirs[directory]
        ids = ", ".join(row["units"][:3])
        if len(row["units"]) > 3:
            ids += f" … (+{len(row['units']) - 3} units)"
        out.append(f"- `repo/{directory}/` ({row['files']} files, units {ids})")
    return out


def _unit_task(plan: dict, unit: dict, target, job, env) -> str:
    files = rp.unit_files(plan, unit)
    total_units = len(plan.get("units", []))
    lines = [
        f"Repository: {target['owner']}/{target['repo']} @ {job['commit_sha'][:12]} "
        f"(branch {job['branch'] or 'unknown'})",
        f"Language: {target['language'] or 'unknown'} · size {target['size_kb'] or '?'} KB",
        f"Review unit {unit['id']} of {total_units}: {len(files)} file(s), "
        f"{unit.get('lines', 0)} lines, {unit.get('bytes', 0)} bytes.",
        f"Sandbox: backend={env.backend}, bash={'available' if env.bash else 'unavailable'} "
        f" ({'repo/ read-only, work/ writable' if env.bash else 'use read/grep only'}).",
        "",
        "Files of this unit (read every one completely):",
    ]
    for meta in files:
        note = " — large: read it in chunks with offset/limit until the end" if int(
            meta.get("bytes") or 0) > 160_000 else ""
        lines.append(f"- `repo/{meta['path']}` ({meta.get('lines', '?')} lines, "
                     f"{meta.get('bytes', '?')} bytes){note}")
    lines.append("")
    lines.append("Audit scope map (every file belongs to exactly one unit; a file of "
                 "another unit may be read for context, but its defects belong to that "
                 "unit and go in your notes as a lead):")
    lines.extend(_scope_map(plan, unit["id"]))
    lines.append("")
    lines.append("Stage-1 verification results for every scanner candidate are in "
                 "`work/triage-results.json`; read or grep only the entries for your "
                 "files and do not repeat that verification.")
    lines.append("Work efficiently: stay within this unit (read outside it only for a "
                 "concrete contract or call site you must judge), prefer "
                 "`read`/`grep`/`ast_grep` over shell commands, and record other-unit "
                 "observations as leads for the cross-unit pass.")
    lines.append("Write your notes to `work/unit-notes/" + unit["id"] + ".md` "
                 "(`## Covered files`, `## Findings`, `## Leads for other units`, "
                 "`## Open questions`), then call `finish` with a concise summary.")
    lines.append("No step or wall-clock limit is imposed by default; the global dollar "
                 "windows still stop everything when reached.")
    return "\n".join(lines)


def _review_task(conn: sqlite3.Connection, job, target, repo, env, plan: dict,
                 coverage: dict) -> str:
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
    results_file = _write_findings_json(conn, job["id"], env, "triage-results.json")
    if results_file:
        lines += [
            "",
            "Full stage-1 verification results for every finding (id, fingerprint, "
            "scanner/triaged severity, location, verdict, confidence, reason, detail, "
            "repro, evidence and verdict metadata) are in "
            f"`{results_file}`. Read or grep that file yourself for the areas you review "
            "instead of reading everything at once; the read tool supports offset/limit "
            "and caps each response at 50 KB. Build on those results and focus on "
            "vulnerabilities the scanner candidates missed.",
        ]
    totals = rp.coverage_totals(plan, coverage)
    lines += [
        "",
        "The deterministic unit-review planner split this checkout into "
        f"{totals['units']} non-overlapping unit(s) covering "
        f"{totals.get('reviewed_files', 0)} file(s) "
        f"({totals.get('reviewed_lines', 0)} lines); "
        f"{totals.get('skipped', 0)} file/directory entries were excluded with reasons. "
        "The plan is `work/review-plan.json`; the live coverage ledger is "
        "`work/review-coverage.json` and `work/review-coverage.md`. Dedicated unit "
        "reviewer agents read every file of every unit completely before this cross-unit "
        "session starts; each unit's summary is in the coverage ledger and its notes "
        "are in `work/unit-notes/<unit>.md`.",
        "",
        "Stage-1 review results are in `work/triage-results.json`; the snapshot of all "
        "saved findings after the unit pass is in `work/review-findings.json`.",
        "",
        "Your role is the cross-unit pass: resolve the unit notes' leads and open "
        "questions, group root causes, and check cross-file vulnerabilities that no "
        "single unit could see. Do not re-review every unit from scratch; read specific "
        "files only when a lead, data flow or cross-unit question requires it.",
    ]
    saved_agent = conn.execute(
        "SELECT COUNT(*) AS n FROM findings WHERE job_id = ? AND tool = 'agent'",
        (job["id"],)).fetchone()["n"]
    if job["resume_stage"] == "reviewing" or saved_agent:
        lines += [
            "",
            "Resume note: a previous review session was interrupted by a budget window "
            f"({saved_agent} stage-2 agent finding(s) already saved). Continue the "
            "cross-unit pass from the persisted coverage ledger and notes; do not "
            "duplicate already-saved findings or completed units.",
        ]
    lines += [
        "",
        "No step or wall-clock limit is imposed by default; the global dollar windows "
        "still stop everything when reached.",
        "Resolve the cross-unit leads, check the remaining cross-file attack surface, "
        "save new findings with `save_finding` (omit `fingerprint`; verdict true or "
        "uncertain only), then call `finish` with a summary of what you reviewed and "
        "what remains.",
    ]
    return "\n".join(lines)


def _unit_reviewer_tools(conn: sqlite3.Connection, job, target, repo, env,
                         counters: Counters, model: str) -> Tools:
    tools = Tools()
    ws = Workspace(conn, job["id"], repo, env)
    register(ws, tools)
    register_save_finding(tools, conn, job, target, model, 2, counters,
                          allow_new=True, assigned=None)
    register_finish(tools)
    return tools


def _run_unit(*, unit: dict, plan: dict, coverage: dict, cov_lock: threading.Lock,
              work, repo, job, target, env, main_session_id: str, db_path: str,
              counters: Counters, llm_factory, model: str, unit_system: str,
              max_steps, max_seconds, control: _ReviewControl) -> dict:
    """Review one unit in its own persisted child session."""
    from .. import db

    uid = unit["id"]
    with control._lock:
        fatal = control.fatal
    if fatal:
        return {"unit_id": uid,
                "stopped": "budget" if ("spend limit" in fatal or "token budget" in fatal)
                else "cancelled",
                "error": fatal}
    u_conn = None
    llm = None
    try:
        u_conn = db.connect(db_path)
        store = SessionStore(u_conn)
        with cov_lock:
            state = dict(coverage["units"].get(uid) or {})
        session = None
        sid = str(state.get("session_id") or "")
        if sid:
            existing = store.get(sid)
            if existing is not None and existing.status in (
                    "running", "budget", "interrupted", "error"):
                session = existing
            elif existing is not None and existing.status == "completed":
                with cov_lock:
                    coverage["units"][uid].update({
                        "status": "done", "finished_at": coverage["units"][uid].get(
                            "finished_at") or int(time.time() * 1000),
                        "summary": state.get("summary") or existing.metadata.get(
                            "last_summary") or "completed in an earlier run",
                    })
                    rp.save_coverage(work, plan, coverage)
                return {"unit_id": uid, "stopped": "done", "resumed": False}
        task = _unit_task(plan, unit, target, job, env)
        if session is None:
            session = store.create(
                purpose="review-unit", agent="reviewer",
                title=f"review unit {uid} {target['owner']}/{target['repo']} job {job['id']}",
                job_id=job["id"], parent_id=main_session_id,
                model=model, work_dir=str(getattr(env, "work", "") or ""),
                system=unit_system, task=task,
                metadata={"job_id": job["id"], "unit_id": uid,
                          "review_plan": "work/review-plan.json"},
            )
            attempts = int(state.get("attempts") or 0) + 1
            with cov_lock:
                coverage["units"][uid].update({
                    "status": "running", "session_id": session.id,
                    "attempts": attempts, "started_at": int(time.time() * 1000),
                    "finished_at": None, "error": "",
                })
                rp.save_coverage(work, plan, coverage)
        else:
            log.info("job %s resuming unit %s session %s", job["id"], uid, session.id)
            with cov_lock:
                coverage["units"][uid].update({"status": "running", "error": ""})
                rp.save_coverage(work, plan, coverage)
        llm = llm_factory(u_conn, "review")
        try:
            llm.session_id = session.id
        except Exception:  # noqa: BLE001 - stub LLM
            pass
        tools = _unit_reviewer_tools(u_conn, job, target, repo, env, counters, model)

        def should_stop() -> str | None:
            return control.check(u_conn, job["id"], str(job["lease_owner"] or ""))

        result = agent_loop.run(
            llm, tools, unit_system, task,
            max_steps=max_steps, max_seconds=max_seconds,
            finish_tool="finish",
            should_stop=should_stop,
            session_store=store, session_id=session.id,
        )
        stopped = result.stopped
        error = result.error or ""
        if stopped == "cancelled" and ("spend limit" in error or "token budget" in error):
            stopped = "budget"
        if stopped == "done":
            with cov_lock:
                coverage["units"][uid].update({
                    "status": "done",
                    "finished_at": int(time.time() * 1000),
                    "summary": (result.summary or "")[:4000],
                    "steps": result.steps, "tool_calls": result.tool_calls,
                    "error": "",
                })
                rp.save_coverage(work, plan, coverage)
            log_event(u_conn, "review.unit.done", "agent", {
                "job_id": job["id"], "unit": uid, "files": len(unit.get("files", [])),
                "steps": result.steps, "tool_calls": result.tool_calls,
                "session_id": session.id,
            }, job_id=job["id"])
            return {"unit_id": uid, "stopped": "done", "resumed": bool(sid),
                    "steps": result.steps, "tool_calls": result.tool_calls,
                    "session_id": session.id, "summary": result.summary}
        if stopped == "budget":
            control.halt(error or "spend limit reached")
            with cov_lock:
                coverage["units"][uid].update({
                    "status": "running", "error": (error or "budget stop")[:500],
                })
                rp.save_coverage(work, plan, coverage)
            return {"unit_id": uid, "stopped": "budget", "error": error,
                    "session_id": session.id}
        if stopped == "cancelled":
            control.halt(error or "review interrupted")
            with cov_lock:
                coverage["units"][uid].update({
                    "status": "running", "error": (error or "cancelled")[:500],
                })
                rp.save_coverage(work, plan, coverage)
            return {"unit_id": uid, "stopped": "cancelled", "error": error,
                    "session_id": session.id}
        # error / no_finish / max_steps / timeout: keep the persisted session resumable
        # and leave the unit pending so a retry can continue the same conversation.
        detail = error or stopped
        with cov_lock:
            coverage["units"][uid].update({
                "status": "pending", "session_id": session.id,
                "finished_at": None, "error": detail[:500],
                "steps": result.steps, "tool_calls": result.tool_calls,
            })
            rp.save_coverage(work, plan, coverage)
        return {"unit_id": uid, "stopped": stopped, "error": detail,
                "session_id": session.id}
    except Exception as exc:  # noqa: BLE001 - one unit failure must not lose the others
        log.exception("review unit %s failed", uid)
        detail = f"{type(exc).__name__}: {exc}"
        try:
            with cov_lock:
                coverage["units"][uid].update({"status": "pending", "error": detail[:500]})
                rp.save_coverage(work, plan, coverage)
        except Exception:  # noqa: BLE001
            pass
        return {"unit_id": uid, "stopped": "error", "error": detail}
    finally:
        try:
            if llm is not None:
                llm.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if u_conn is not None:
                u_conn.close()
        except Exception:  # noqa: BLE001
            pass


def _run_units(*, plan: dict, coverage: dict, cov_lock: threading.Lock, work, repo,
               job, target, env, main_session_id: str, db_path: str,
               counters: Counters, llm_factory, model: str, unit_system: str,
               max_workers: int, max_steps, max_seconds,
               control: _ReviewControl) -> list[dict]:
    todo = []
    with cov_lock:
        for unit in plan.get("units", []):
            state = coverage["units"].get(unit["id"]) or {}
            if state.get("status") != "done":
                todo.append(unit)
    if not todo:
        return []
    workers = max(1, min(int(max_workers or 1), len(todo)))
    results: list[dict] = []
    if workers == 1:
        for unit in todo:
            results.append(_run_unit(
                unit=unit, plan=plan, coverage=coverage, cov_lock=cov_lock, work=work,
                repo=repo, job=job, target=target, env=env,
                main_session_id=main_session_id, db_path=db_path,
                counters=counters, llm_factory=llm_factory, model=model,
                unit_system=unit_system, max_steps=max_steps,
                max_seconds=max_seconds, control=control))
            if control.fatal:
                break
        return results
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="review-unit") as pool:
        futures = [pool.submit(
            _run_unit, unit=unit, plan=plan, coverage=coverage, cov_lock=cov_lock,
            work=work, repo=repo, job=job, target=target, env=env,
            main_session_id=main_session_id, db_path=db_path, counters=counters,
            llm_factory=llm_factory, model=model, unit_system=unit_system,
            max_steps=max_steps, max_seconds=max_seconds, control=control)
            for unit in todo]
        for future in futures:
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001
                results.append({"stopped": "error", "error": str(exc)})
    return results


def run_review(conn: sqlite3.Connection, job, target, repo, env, *,
               llm_factory=None) -> dict:
    """Run the unit-based review pass and cross-unit pass. Returns a report."""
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
    control = _ReviewControl()
    session = None
    store = SessionStore(conn)
    cov_lock = threading.Lock()
    plan: dict = {}
    coverage: dict = {}
    log_event(conn, "review.start", "agent",
              {"job_id": job["id"], "model": getattr(llm, "model", model)},
              job_id=job["id"])
    try:
        # Review is an offline source-reading pass: no network side quests (upstream
        # tarballs/provenance diffs), only the checkout and scratch workspace.
        review_env = dataclasses.replace(env, bash_net=False)
        max_files = int(conf.get("review.unit_max_files", rp.DEFAULT_MAX_FILES)
                        or rp.DEFAULT_MAX_FILES)
        max_bytes = int(conf.get("review.unit_max_bytes", rp.DEFAULT_MAX_BYTES)
                        or rp.DEFAULT_MAX_BYTES)
        plan, plan_built = rp.ensure_plan(
            review_env.work, repo, commit=str(job["commit_sha"] or ""),
            max_files=max_files, max_bytes=max_bytes)
        coverage = rp.load_coverage(review_env.work, plan)
        with cov_lock:
            rp.save_coverage(review_env.work, plan, coverage)
        if plan_built:
            log_event(conn, "review.plan", "agent", {
                "job_id": job["id"], "units": len(plan.get("units", [])),
                "files": plan.get("totals", {}).get("reviewed_files", 0),
                "skipped": plan.get("totals", {}).get("skipped", 0),
            }, job_id=job["id"])

        main_system = system_prompt(conf)
        session = store.resumable(job_id=job["id"], purpose="review",
                                  agent="review", parent_id=None)
        task = _review_task(conn, job, target, repo, review_env, plan, coverage)
        if session is None:
            session = store.create(
                purpose="review", agent="review",
                title=f"review {target['owner']}/{target['repo']} job {job['id']}",
                job_id=job["id"], model=getattr(llm, "model", model),
                work_dir=str(getattr(review_env, "work", "") or ""),
                system=main_system, task=task,
                metadata={"job_id": job["id"], "framework": "unit-review-v1"},
            )
            resumed = False
        else:
            resumed = True
            log.info("job %s resuming review session %s", job["id"], session.id)
        try:
            llm.session_id = session.id
        except Exception:  # noqa: BLE001 - stub LLM
            pass

        # Phase A: one independent reviewer session per unit, in parallel up to the
        # configured subagent concurrency. The caller's LLM client is closed after
        # this phase and reopened for the cross-unit session to keep connections small.
        unit_system = unit_system_prompt(conf)
        unit_results = _run_units(
            plan=plan, coverage=coverage, cov_lock=cov_lock, work=review_env.work,
            repo=repo, job=job, target=target, env=review_env,
            main_session_id=session.id, db_path=db_file(conn), counters=counters,
            llm_factory=llm_factory, model=getattr(llm, "model", model),
            unit_system=unit_system, max_workers=max(1, max_sub),
            max_steps=max_steps, max_seconds=max_seconds, control=control)
        unit_stopped = "done"
        unit_error = ""
        for res in unit_results:
            st = str(res.get("stopped") or "error")
            if st == "budget":
                unit_stopped, unit_error = "budget", str(res.get("error") or "spend limit")
                break
            if st == "cancelled":
                unit_stopped, unit_error = "cancelled", str(res.get("error") or "cancelled")
                break
            if st != "done":
                unit_stopped = "error"
                unit_error = unit_error or (
                    f"unit {res.get('unit_id', '?')}: {res.get('error') or st}")
        with cov_lock:
            totals = rp.coverage_totals(plan, coverage)
        if unit_stopped == "done":
            with cov_lock:
                left = [uid for uid, st in coverage.get("units", {}).items()
                        if st.get("status") != "done"]
            if left:
                unit_stopped = "error"
                unit_error = f"{len(left)} unit(s) still not reviewed: {', '.join(left[:10])}"

        if unit_stopped != "done":
            if unit_stopped == "budget":
                store.set_status(session.id, "budget", error=unit_error)
            elif unit_stopped == "cancelled":
                store.set_status(session.id, "interrupted", error=unit_error)
            else:
                store.set_status(session.id, "error", error=unit_error)
            report = {
                "saved": counters.saved, "new": counters.created,
                "true": counters.by_verdict.get("true", 0),
                "uncertain": counters.by_verdict.get("uncertain", 0),
                "steps": 0, "tool_calls": 0,
                "stopped": unit_stopped,
                "summary": "",
                "error": unit_error,
                "session_id": session.id,
                "units_total": totals.get("units", len(plan.get("units", []))),
                "units_done": totals.get("done", 0),
                "files_reviewed": totals.get("done_files", 0),
                "files_excluded": plan.get("totals", {}).get("skipped", 0),
            }
            log_event(conn, "review.done", "agent", {
                "job_id": job["id"], "new": report["new"], "true": report["true"],
                "uncertain": report["uncertain"], "stopped": report["stopped"],
                "seconds": int(time.time() - started), "session_id": session.id,
                "resumed": resumed, "units_done": report["units_done"],
                "units_total": report["units_total"],
            }, job_id=job["id"])
            return report

        # Phase B: cross-unit pass with all unit summaries/notes/findings available.
        _write_findings_json(conn, job["id"], review_env, "review-findings.json")
        try:
            llm2 = llm_factory(conn, "review")
        except Exception:
            llm2 = llm
        if llm2 is not llm:
            try:
                llm.close()
            except Exception:  # noqa: BLE001
                pass
            llm = llm2
        try:
            llm.session_id = session.id
        except Exception:  # noqa: BLE001 - stub LLM
            pass

        tools = Tools()
        ws = Workspace(conn, job["id"], repo, review_env)
        register(ws, tools)
        register_save_finding(tools, conn, job, target, getattr(llm, "model", model), 2,
                              counters, allow_new=True, assigned=None)

        def finish_check() -> str | None:
            with cov_lock:
                left = [uid for uid, st in coverage.get("units", {}).items()
                        if st.get("status") != "done"]
            if left:
                return (f"{len(left)} unit(s) are still not reviewed: "
                        f"{', '.join(left[:12])}. Wait for their reviewers or retry "
                        "the failed units before finishing.")
            pending = pending_rows(conn, job["id"], None)
            if pending:
                return (f"{len(pending)} finding(s) are still pending verification; "
                        "run the verification pass before finishing review.")
            return None

        register_finish(
            tools, finish_check,
            description="End the review pass. Rejected while units are unfinished "
                        "or findings are pending verification. Pass a summary of what "
                        "you reviewed, findings saved, and what remains.",
        )
        result = agent_loop.run(
            llm, tools, main_system, task,
            max_steps=max_steps, max_seconds=max_seconds,
            finish_tool="finish",
            should_stop=lambda: control.check(conn, job["id"], wid),
            session_store=store, session_id=session.id,
        )
        stopped = result.stopped
        if stopped == "cancelled" and ("spend limit" in result.error
                                       or "token budget" in result.error):
            stopped = "budget"
        totals = rp.coverage_totals(plan, coverage)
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
            "units_total": totals.get("units", 0),
            "units_done": totals.get("done", 0),
            "files_reviewed": totals.get("done_files", 0),
            "files_excluded": totals.get("skipped", 0),
            "resumed": resumed,
        }
        log_event(conn, "review.done", "agent", {
            "job_id": job["id"], "new": report["new"], "true": report["true"],
            "uncertain": report["uncertain"], "stopped": report["stopped"],
            "seconds": int(time.time() - started),
            "session_id": session.id, "resumed": resumed,
            "units_done": report["units_done"], "units_total": report["units_total"],
            "files_reviewed": report["files_reviewed"],
            "files_excluded": report["files_excluded"],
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
        try:
            llm.close()
        except Exception:  # noqa: BLE001
            pass


__all__ = ["SYSTEM", "default_model", "system_prompt", "run_review"]
