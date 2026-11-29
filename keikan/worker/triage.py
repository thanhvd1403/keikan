"""Stage 1: the triage agent.

ast-grep finds sinks. Whether a sink is a vulnerability depends on something a regex
cannot see: is the argument attacker-controlled, is there a sanitiser between the
input and the sink, is this file even reachable from a route?

So the agent gets the repo and a shell. It does not get a list of conclusions, and it
cannot rewrite history: `repo/` is read-only, and what it uploads is a verdict with
citations that a human can check.

One session per job, not one per finding. The marginal cost of the second finding in
the same file is a few hundred tokens, while a fresh session pays for the system
prompt again. The budget gate in the LLM adapter is what keeps this bounded.
"""

from __future__ import annotations

import json
import logging
import sqlite3

from .. import config as cfg
from .. import sandbox
from ..agent import Tools, Workspace, register
from ..agent import loop as agent_loop
from ..llm import BudgetStop, LLM, LLMError

log = logging.getLogger("keikan.triage")

VERDICTS = {"reachable", "unreachable", "uncertain", "duplicate"}
_ALIASES = {
    "true": "reachable", "true-positive": "reachable", "confirmed": "reachable",
    "false": "unreachable", "false-positive": "unreachable", "not-reachable": "unreachable",
    "maybe": "uncertain", "unknown": "uncertain", "dup": "duplicate",
}

SYSTEM = """You are a security analyst triaging static-analysis candidates in a public \
repository. You have the repository at `repo/` (read-only) and a writable `work/` \
directory. A sandboxed shell is available for deeper checks.

Your job is to decide, for each candidate, whether an attacker can actually reach it:

- **reachable** — attacker-controlled input reaches the sink without an effective \
sanitizer, and the code is reachable from a request handler, job consumer, CLI entry \
point, or exported library API. You must be able to name the path from input to sink.
- **unreachable** — the sink is in dead code, a test/fixture/example, a build script \
that never runs in production, or every path to it is sanitised or parameterised.
- **uncertain** — you cannot establish either without guessing. This is a valid and \
common answer; a confident wrong verdict is worse than an honest one.
- **duplicate** — the same defect as a candidate you already reported.

Rules:
1. Trace data flow with `grep` and `read` before deciding. Cite `path:line` in the \
evidence for every verdict.
2. Test code, docs, fixtures and examples are not reachable unless they ship in the \
published artifact and are invoked in production.
3. A secret found by gitleaks is reachable only if it is a live credential, not a \
placeholder, test key, or a public value.
4. Severity is impact × reachability. Do not inflate: a reachable low-impact bug is \
`low`.
5. `repo/` is evidence. Never write to it. Use `work/` for scratch files and patches.
6. Upload each verdict with `save_finding` as soon as you are sure; do not batch them \
to the end, because the token budget can end the session at any step.
7. Finish with `finish` and a one-paragraph summary. Remaining candidates stay pending \
and will be triaged next run; that is fine.
8. **Never mark `reachable` to be safe.** This list is what a human acts on: a false \
report costs more than a miss. If you cannot point at the sink and show the steps that \
reach it, the verdict is `uncertain`. An `unreachable` you are sure about is also useful; \
silence is not.

Each `save_finding` is a small report that a human will read before trusting you:
- `reason` — one paragraph: what the bug is, where it lives, and why it matters.
- `detail` — markdown narrative: the attack path from input to sink, preconditions, \
impact, and the fix. Use `##` headings and fenced code when it helps.
- `repro` — **required for `reachable`**: ordered, concrete steps a person can follow \
(exact request or command, the payload, and the expected result). Not "exploit it".
- `evidence` — **required for `reachable`**: `[{path, line, note}]`, the lines you \
actually read. A verdict you cannot point at is rejected by the tool.
- `confidence` — 0..1. Below 0.5 means "I think so but could not prove it"; say so \
rather than rounding up.
- `severity` — your judged severity after reachability, not the scanner's.
"""


def default_model(conn: sqlite3.Connection) -> str:
    return str(cfg.get(conn, "triage.model") or cfg.get(conn, "triage.l1_model") or "")


def pending_candidates(conn: sqlite3.Connection, job_id: int, limit: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM findings
        WHERE job_id = ? AND triage_state = 'pending'
        ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                               WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END,
                 created_at, id
        LIMIT ?
        """,
        (job_id, limit),
    ).fetchall()


def triage(conn: sqlite3.Connection, job, target, repo) -> dict:
    """Run one triage session. Returns a report that goes onto the job."""
    enabled = bool(cfg.get(conn, "triage.enabled", True))
    max_findings = int(cfg.get(conn, "triage.max_findings_per_job") or 12)
    candidates = pending_candidates(conn, job["id"], max_findings)
    total_pending = conn.execute(
        "SELECT COUNT(*) AS n FROM findings WHERE job_id = ? AND triage_state = 'pending'",
        (job["id"],),
    ).fetchone()["n"]

    if not candidates:
        return {"skipped": "no candidates", "candidates": 0}
    if not enabled:
        return {"skipped": "triage.enabled is false", "candidates": len(candidates)}

    llm = LLM(conn, "triage", job_id=job["id"], model=default_model(conn))
    if not llm.configured:
        reason = llm.why_unavailable()
        log.warning("triage skipped: %s", reason)
        return {"skipped": reason, "candidates": len(candidates)}

    env = None
    try:
        env = sandbox.create_env(conn, job["id"], repo)
        ws = Workspace(conn, job["id"], repo, env)
        tools = Tools()
        register(ws, tools)
        stats = {"saved": 0, "reachable": 0}
        _add_finding_tools(conn, tools, job, target, llm, stats)

        budget, remaining = llm._remaining()
        task = _task(target, job, candidates, total_pending,
                     remaining if budget else None, env, repo)
        result = agent_loop.run(
            llm, tools, SYSTEM, task,
            max_steps=int(cfg.get(conn, "agent.max_steps") or 24),
            max_seconds=int(cfg.get(conn, "agent.max_seconds") or 600),
        )
        report = {
            "candidates": len(candidates),
            "pending_before": total_pending,
            "saved": stats["saved"],
            "reachable": stats["reachable"],
            "steps": result.steps,
            "stopped": result.stopped,
            "summary": result.summary,
            "error": result.error,
            "tokens": (llm.conn.execute(
                "SELECT tokens_used FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0]),
        }
        return report
    except (LLMError, BudgetStop) as exc:
        log.warning("triage aborted: %s", exc)
        return {"error": str(exc), "candidates": len(candidates)}
    except sandbox.SandboxError as exc:
        log.warning("triage could not open a sandbox: %s", exc)
        return {"error": f"sandbox: {exc}", "candidates": len(candidates)}
    finally:
        if env is not None:
            sandbox.destroy(conn, env)


def _add_finding_tools(conn: sqlite3.Connection, tools: Tools, job, target,
                       llm: LLM, stats: dict) -> None:
    def save(args: dict) -> str:
        verdict = str(args.get("verdict") or "").strip().lower()
        verdict = _ALIASES.get(verdict, verdict)
        if verdict not in VERDICTS:
            return json.dumps({"error": f"verdict must be one of {sorted(VERDICTS)}"})

        evidence = args.get("evidence")
        steps = args.get("repro")
        if isinstance(steps, str):
            steps = [s.strip(" -0123456789.") for s in steps.splitlines() if s.strip()]
        if not isinstance(steps, list):
            steps = []
        steps = [str(s).strip() for s in steps if str(s).strip()]
        refs = []
        if isinstance(evidence, list):
            refs = [e for e in evidence if isinstance(e, dict) and e.get("path")]

        # A "reachable" that cannot be reproduced is an opinion. Refuse it here, while
        # the model can still fix it, instead of storing a report nobody can check.
        if verdict == "reachable":
            if not refs:
                return json.dumps({"error": "reachable requires evidence: "
                                            "[{path, line, note}] with at least one path"})
            if not steps:
                return json.dumps({"error": "reachable requires repro: an ordered list of "
                                            "concrete steps a human can follow"})

        fp = str(args.get("fingerprint") or "").strip()
        row = None
        if fp:
            row = conn.execute("SELECT * FROM findings WHERE job_id = ? AND fingerprint = ?",
                               (job["id"], fp)).fetchone()
        severity = str(args.get("severity") or (row["severity"] if row else "unknown")).lower()
        if severity not in ("critical", "high", "medium", "low", "info", "unknown"):
            severity = row["severity"] if row else "unknown"
        capability = args.get("capability") or (row["capability"] if row else None)
        cwe = args.get("cwe") or (row["cwe"] if row else None)
        detail = str(args.get("detail") or "").strip() or None
        reason = str(args.get("reason") or "").strip() or None
        confidence = args.get("confidence")
        try:
            confidence = max(0.0, min(1.0, float(confidence))) if confidence is not None else None
        except (TypeError, ValueError):
            confidence = None
        evidence_json = json.dumps(refs, ensure_ascii=False) if refs else None
        repro_json = json.dumps(steps, ensure_ascii=False) if steps else None
        title = str(args.get("title") or "").strip() or None

        if row is None:
            import hashlib

            path = str(args.get("path") or "unknown").lstrip("/")
            body = " ".join(str(args.get("snippet") or title or reason or "").split())
            fp = hashlib.sha1(f"agent|{path}|{body}".encode()).hexdigest()[:32]
            cur = conn.execute(
                """
                INSERT INTO findings (job_id, tool, rule_id, capability, severity, path,
                                      line, snippet, message, fingerprint, triage_state,
                                      detail, repro, evidence, confidence, cwe, confirmed_at)
                VALUES (?, 'agent', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch()*1000)
                """,
                (job["id"], str(args.get("rule_id") or "agent-review"), capability, severity,
                 path, args.get("line"), args.get("snippet"), title, fp, verdict, detail,
                 repro_json, evidence_json, confidence, cwe),
            )
            finding_id = cur.lastrowid
            stats["saved"] += 1
        else:
            finding_id = row["id"]
            conn.execute(
                """
                UPDATE findings SET triage_state = ?, severity = ?, capability = ?,
                                    cwe = ?, detail = COALESCE(?, detail),
                                    repro = COALESCE(?, repro),
                                    evidence = COALESCE(?, evidence),
                                    confidence = COALESCE(?, confidence),
                                    message = COALESCE(?, message),
                                    confirmed_at = unixepoch()*1000
                WHERE id = ?
                """,
                (verdict, severity, capability, cwe, detail, repro_json, evidence_json,
                 confidence, title, finding_id),
            )
            stats["saved"] += 1
        if verdict == "reachable":
            stats["reachable"] += 1

        conn.execute(
            """
            INSERT INTO triage_verdicts (finding_id, stage, model, verdict, confidence,
                                         reason, evidence)
            VALUES (?, 1, ?, ?, ?, ?, ?)
            """,
            (finding_id, llm.model, verdict, confidence, reason, evidence_json),
        )
        conn.execute(
            "INSERT INTO events (kind, actor, job_id, data) VALUES ('finding.triage', 'agent', ?, ?)",
            (job["id"], json.dumps({"finding_id": finding_id, "verdict": verdict,
                                    "fingerprint": fp})),
        )
        return json.dumps({"saved": finding_id, "verdict": verdict,
                           "reachable_so_far": stats["reachable"]})

    def finish(args: dict) -> str:
        return json.dumps({"ok": True, "summary": str(args.get("summary") or "")[:2000]})

    tools.add(
        "save_finding",
        "Upload one triage verdict and its report. Call this per candidate, as soon as "
        "you are sure. Pass the candidate's `fingerprint` to update a static-analysis "
        "finding, or omit it to report a finding you discovered yourself. A `reachable` "
        "verdict without evidence and repro steps is rejected.",
        {
            "fingerprint": {"type": "string", "description": "from the candidate list"},
            "verdict": {"type": "string", "enum": sorted(VERDICTS)},
            "severity": {"type": "string",
                         "enum": ["critical", "high", "medium", "low", "info", "unknown"]},
            "capability": {"type": "string", "description": "rce, sqli, xss, ssrf, …"},
            "cwe": {"type": "string"},
            "confidence": {"type": "number",
                           "description": "0..1; below 0.5 means unproven"},
            "title": {"type": "string"},
            "reason": {"type": "string",
                       "description": "one paragraph: what, where, why it matters"},
            "detail": {"type": "string",
                       "description": "markdown: attack path, preconditions, impact, fix"},
            "repro": {"type": "array", "items": {"type": "string"},
                      "description": "ordered steps to verify: exact request/command, "
                                     "payload, expected result"},
            "evidence": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "line": {"type": "integer"},
                                   "note": {"type": "string"}},
                },
            },
            "path": {"type": "string", "description": "for a finding you discovered"},
            "line": {"type": "integer"},
            "snippet": {"type": "string"},
            "rule_id": {"type": "string"},
        },
        save, ["verdict"],
    )
    tools.add(
        "finish",
        "End the session with a short summary of what you concluded and what is left.",
        {"summary": {"type": "string"}},
        finish, ["summary"],
    )


def _task(target, job, candidates: list[sqlite3.Row], total_pending: int,
          budget_left: int | None, env: sandbox.Env, repo) -> str:
    if budget_left is None:
        spend = ("Token budget: unlimited for this job (the dollar limits still apply). "
                 "Work until the candidates are covered.")
    else:
        spend = (f"Token budget remaining for this job: ~{budget_left}. Work efficiently; "
                 "unsaved candidates stay pending for the next run.")
    lines = [
        f"Repository: {target['owner']}/{target['repo']} @ {job['commit_sha'][:12]} "
        f"(branch {job['branch'] or 'unknown'})",
        f"Language: {target['language'] or 'unknown'} · size {target['size_kb'] or '?'} KB",
        f"Candidates uploaded by stage 0: {len(candidates)} of {total_pending} pending.",
        spend,
        f"Sandbox: backend={env.backend}, bash={'available' if env.bash else 'unavailable'}"
        f" ({'repo/ read-only, work/ writable' if env.bash else 'use read/grep only'}).",
        "",
        "Candidates (severity, rule, location, fingerprint):",
    ]
    for i, c in enumerate(candidates, 1):
        lines.append(
            f"{i}. [{c['severity']}] {c['tool']}:{c['rule_id']} "
            f"{c['path']}:{c['line'] or '?'} fp={c['fingerprint']}")
        if c["message"]:
            lines.append(f"   {str(c['message'])[:200]}")
        if c["snippet"]:
            lines.append(f"   > {str(c['snippet'])[:240]}")
    lines += [
        "",
        "Start by looking at the top-level layout, then triage candidate 1. "
        "Upload each verdict with save_finding; finish with finish.",
    ]
    return "\n".join(lines)
