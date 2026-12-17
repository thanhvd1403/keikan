"""Write side of triage: one `save_finding` tool shared by main and subagents.

Every verdict is a small report a human can check:

  verdict   true | false | uncertain | duplicate
  evidence  [{path, line, note}] - required for true/false/uncertain
  repro     ordered steps, required for true
  reason    one paragraph, required for every verdict

The tool is bound to one job and one SQLite connection. A background subagent gets
its own connection through the task manager, so concurrent saves never share a
connection. Phase 1 only updates existing scanner candidates; the separate review
pass is the only place allowed to insert new `tool='agent'` findings, and only as
`true` or `uncertain` so false leads do not pollute the findings list.
"""

from __future__ import annotations

import hashlib
import json
import logging
import pathlib
import sqlite3
import threading

from ..events import log_event

log = logging.getLogger("keikan.triage")

VERDICTS = ("true", "false", "uncertain", "duplicate")
_ALIASES = {
    "true": "true", "true-positive": "true", "confirmed": "true",
    "confirmed-vulnerability": "true", "reachable": "true", "real": "true",
    "false": "false", "false-positive": "false", "not-reachable": "false",
    "not-a-vulnerability": "false", "unreachable": "false", "fp": "false",
    "uncertain": "uncertain", "maybe": "uncertain", "unknown": "uncertain",
    "duplicate": "duplicate", "dup": "duplicate",
}
_SEVERITIES = ("critical", "high", "medium", "low", "info", "unknown")


class Counters:
    """Thread-safe per-job counters shared by the parent and its children."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.saved = 0
        self.created = 0
        self.by_verdict = {v: 0 for v in VERDICTS}

    def add(self, verdict: str, created: bool = False) -> None:
        with self._lock:
            self.saved += 1
            self.created += 1 if created else 0
            self.by_verdict[verdict] = self.by_verdict.get(verdict, 0) + 1

    def snapshot(self) -> dict:
        with self._lock:
            return {"saved": self.saved, "created": self.created,
                    **{f"{k}": v for k, v in self.by_verdict.items()}}


def _parse_steps(value) -> list[str]:
    if isinstance(value, str):
        value = [s.strip(" -0123456789.") for s in value.splitlines() if s.strip()]
    if not isinstance(value, list):
        return []
    return [str(s).strip() for s in value if str(s).strip()]


def _parse_refs(value) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [e for e in value if isinstance(e, dict) and str(e.get("path") or "").strip()]


def _repo_root(job) -> pathlib.Path | None:
    """The checkout root when the job has one (direct unit calls may omit it)."""
    try:
        raw = job["repo_dir"]
    except (KeyError, IndexError):
        raw = None
    if not raw:
        return None
    path = pathlib.Path(str(raw))
    return path.resolve() if path.is_dir() else None


def _line_count(path: pathlib.Path) -> int:
    try:
        with path.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return -1


def _check_ref(root: pathlib.Path, raw_path: str, line, label: str) -> tuple[str, str | None]:
    """Validate one repo-relative path/line and return (normalised_path, error)."""
    norm = str(raw_path or "").strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    for prefix in ("/repo/", "repo/", "job/repo/"):
        if norm.startswith(prefix):
            norm = norm[len(prefix):]
    norm = norm.lstrip("/")
    if not norm or ".." in pathlib.PurePosixPath(norm).parts:
        return norm, f"{label}: invalid repo path {raw_path!r}"
    target = (root / norm).resolve()
    if target != root and root not in target.parents:
        return norm, f"{label}: {raw_path!r} escapes the repository"
    if not target.is_file():
        return norm, f"{label}: {raw_path!r} does not exist in the repository"
    if line is not None and line != "":
        try:
            number = int(line)
        except (TypeError, ValueError):
            return norm, f"{label}: line {line!r} is not an integer"
        if number < 1:
            return norm, f"{label}: line {number} must be >= 1"
        count = _line_count(target)
        if count >= 0 and number > count:
            return norm, (f"{label}: line {number} is past the end of {raw_path!r} "
                          f"({count} lines)")
    return norm, None


def pending_rows(conn: sqlite3.Connection, job_id: int,
                 ids: list[int] | None = None) -> list[sqlite3.Row]:
    if ids:
        placeholders = ",".join("?" * len(ids))
        return conn.execute(
            f"SELECT * FROM findings WHERE job_id = ? AND triage_state = 'pending' "
            f"AND id IN ({placeholders}) ORDER BY id",
            (job_id, *ids),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM findings WHERE job_id = ? AND triage_state = 'pending' ORDER BY id",
        (job_id,),
    ).fetchall()


def register_save_finding(tools, conn: sqlite3.Connection, job, target, model: str,
                          stage: int, counters: Counters, *,
                          allow_new: bool = False,
                          assigned: set[int] | None = None) -> None:
    """Attach `save_finding` to one agent's Tools object."""

    def save(args: dict) -> str:
        raw = str(args.get("verdict") or "").strip().lower()
        verdict = _ALIASES.get(raw, raw)
        if verdict not in VERDICTS:
            return json.dumps({"error": f"verdict must be one of {list(VERDICTS)}"})

        root = _repo_root(job)
        evidence = _parse_refs(args.get("evidence"))
        for i, ref in enumerate(evidence, 1):
            if root is None:
                break
            clean, problem = _check_ref(root, str(ref.get("path") or ""),
                                        ref.get("line"), f"evidence[{i}]")
            if problem:
                return json.dumps({"error": problem + "; cite only real repo files and "
                                            "line numbers you actually read"})
            ref["path"] = clean
        steps = _parse_steps(args.get("repro"))
        reason = str(args.get("reason") or "").strip()
        if not reason:
            return json.dumps({"error": "reason is required: one paragraph on what, "
                                        "where and why"})
        if verdict == "true":
            if not evidence:
                return json.dumps({"error": "verdict true requires evidence: "
                                            "[{path, line, note}] with at least one path"})
            if not steps:
                return json.dumps({"error": "verdict true requires repro: an ordered list "
                                            "of concrete steps a human can follow"})
        elif verdict in ("false", "uncertain") and not evidence:
            return json.dumps({"error": f"verdict {verdict} requires evidence: "
                                        "[{path, line, note}] with at least one path"})

        fp = str(args.get("fingerprint") or "").strip()
        row = None
        if fp:
            row = conn.execute("SELECT * FROM findings WHERE job_id = ? AND fingerprint = ?",
                               (job["id"], fp)).fetchone()
            if row is None:
                return json.dumps({"error": f"unknown fingerprint {fp!r}; pass one from "
                                            "the candidate list, or omit fingerprint to "
                                            "report a new finding"})
        else:
            if not allow_new:
                return json.dumps({"error": "new findings are not accepted in this pass; "
                                            "pass the candidate's fingerprint"})
            if verdict not in ("true", "uncertain"):
                return json.dumps({"error": "a new finding must be saved as true or "
                                            "uncertain; do not store false leads"})
            path = str(args.get("path") or "").strip().lstrip("/")
            if not path:
                return json.dumps({"error": "path is required for a new finding"})
            new_line = args.get("line")
            if root is not None:
                clean, problem = _check_ref(root, path, new_line, "finding")
                if problem:
                    return json.dumps({"error": problem + "; cite a real repo file and "
                                                "line number"})
                path = clean
            title = str(args.get("title") or args.get("message") or "").strip() or None
            snippet = str(args.get("snippet") or "").strip() or None
            body = " ".join(str(snippet or title or reason).split())
            fp = hashlib.sha1(f"agent|{path}|{body}".encode()).hexdigest()[:32]
            row = conn.execute("SELECT * FROM findings WHERE job_id = ? AND fingerprint = ?",
                               (job["id"], fp)).fetchone()

        severity = str(args.get("severity") or (row["severity"] if row else "unknown")).lower()
        if severity not in _SEVERITIES:
            severity = row["severity"] if row else "unknown"
        capability = args.get("capability") or (row["capability"] if row else None)
        cwe = args.get("cwe") or (row["cwe"] if row else None)
        detail = str(args.get("detail") or "").strip() or None
        confidence = args.get("confidence")
        try:
            confidence = max(0.0, min(1.0, float(confidence))) if confidence is not None else None
        except (TypeError, ValueError):
            confidence = None
        evidence_json = json.dumps(evidence, ensure_ascii=False) if evidence else None
        repro_json = json.dumps(steps, ensure_ascii=False) if steps else None
        title = str(args.get("title") or "").strip() or None

        created = False
        if row is None:
            path = str(args.get("path") or "unknown").strip().lstrip("/")
            snippet = str(args.get("snippet") or "").strip() or None
            message = title or str(args.get("message") or "").strip() or (
                reason[:200] if reason else None)
            cur = conn.execute(
                """
                INSERT INTO findings (job_id, tool, rule_id, capability, severity, path,
                                      line, snippet, message, fingerprint, triage_state,
                                      detail, repro, evidence, confidence, cwe, confirmed_at)
                VALUES (?, 'agent', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch()*1000)
                """,
                (job["id"], str(args.get("rule_id") or "agent-review"), capability, severity,
                 path, args.get("line"), snippet, message, fp, verdict, detail,
                 repro_json, evidence_json, confidence, cwe),
            )
            finding_id = cur.lastrowid
            created = True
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
        conn.execute(
            """
            INSERT INTO triage_verdicts (finding_id, stage, model, verdict, confidence,
                                         reason, evidence)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (finding_id, stage, model, verdict, confidence, reason, evidence_json),
        )
        counters.add(verdict, created)
        log_event(conn, "finding.triage", "agent",
                  {"finding_id": finding_id, "verdict": verdict, "fingerprint": fp,
                   "stage": stage, "new": created},
                  job_id=job["id"])
        remaining = pending_rows(conn, job["id"], sorted(assigned) if assigned else None)
        return json.dumps({
            "saved": finding_id,
            "verdict": verdict,
            "new": created,
            "pending_assigned": len(remaining),
            "pending_fingerprints": [r["fingerprint"] for r in remaining[:20]],
        })

    tools.add(
        "save_finding",
        "Save one verdict and report. Pass the candidate's `fingerprint` to update a "
        "static-analysis finding. Verdict is `true` (confirmed vulnerability reachable "
        "from attacker-controlled input; requires evidence and repro), `false` (not a "
        "vulnerability or unreachable; requires evidence), `uncertain` (cannot decide; "
        "requires evidence), or `duplicate` (same defect as another candidate)."
        + (" Omit `fingerprint` to report a new finding you discovered (type true or "
           "uncertain)." if allow_new else ""),
        {
            "fingerprint": {"type": "string", "description": "from the candidate list"},
            "verdict": {"type": "string", "enum": list(VERDICTS)},
            "severity": {"type": "string", "enum": list(_SEVERITIES)},
            "capability": {"type": "string", "description": "rce, sqli, xss, ssrf, …"},
            "cwe": {"type": "string"},
            "confidence": {"type": "number", "description": "0..1; below 0.5 means unproven"},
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
            "path": {"type": "string", "description": "for a new finding you discovered"},
            "line": {"type": "integer"},
            "snippet": {"type": "string"},
            "rule_id": {"type": "string"},
        },
        save, ["verdict", "reason"],
    )


def register_finish(tools, check=None, *,
                    description: str = "End the session with a short summary of what you "
                                       "concluded and what is left.") -> None:
    """Attach `finish`; `check` may return an error string to reject an early finish."""

    def finish(args: dict) -> str:
        if check is not None:
            problem = check()
            if problem:
                return json.dumps({"error": problem})
        return json.dumps({"ok": True, "summary": str(args.get("summary") or "")[:4000]})

    tools.add("finish", description, {"summary": {"type": "string"}}, finish, ["summary"])


def db_file(conn: sqlite3.Connection) -> str:
    """The on-disk path of this connection, for opening per-thread connections."""
    row = conn.execute("PRAGMA database_list").fetchone()
    return str(row[2]) if row and len(row) > 2 and row[2] else ""


__all__ = ["VERDICTS", "Counters", "pending_rows", "register_save_finding",
           "register_finish", "db_file"]
