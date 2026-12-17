"""Stage 0: deterministic candidates. No tokens, no network, no repo execution.

The output of this module is deliberately *noisy*. It finds sinks; the triage agent
decides whether a sink is reachable with attacker-controlled data. Everything here
must therefore be cheap, bounded and honest about failure: a missing binary skips a
scanner and says so, it never fails the job.

`scan_runs` records the raw stdout on disk, not in the database. A 4 MB JSON blob in
SQLite would be copied into every backup forever.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field

from .. import config as cfg
from .. import sandbox
from ..proc import which

log = logging.getLogger("keikan.scan")

SEVERITIES = ("critical", "high", "medium", "low", "info", "unknown")


class ScanIncomplete(RuntimeError):
    """A configured scanner did not finish: the job must retry/fail, not pretend done."""


# Generated/vendored snapshots and build output are not source under review. Skipping
# them here keeps ast-grep candidates meaningful without touching shipped code.
_GENERATED_PATH = re.compile(
    r"(^|/)(node_modules|vendor|dist|build|coverage|__pycache__|\.git)/"
    r"|(^|/)snapshot[s]?/.*/output/"
    r"|(^|/)__snapshots__/"
    r"|\.min\.(?:js|css)$", re.I)


# Extend gitleaks' default ruleset but skip generated/vendored trees that explode
# scanning time (e.g. Solidity deployment artifacts and dependency bundles).
GITLEAKS_CONFIG = """title = "keikan"

[extend]
useDefault = true

[allowlist]
description = "skip generated, build and vendored trees"
paths = [
  '''(^|/)\\.git/''',
  '''(^|/)node_modules/''',
  '''(^|/)vendor/''',
  '''(^|/)dist/''',
  '''(^|/)build/''',
  '''(^|/)coverage/''',
  '''(^|/)artifacts/''',
  '''(^|/)deployments/''',
  '''(^|/)solcInputs/''',
  '''(^|/)__pycache__/''',
  '''\\.min\\.(js|css)$''',
]
"""
_RANK = {s: i for i, s in enumerate(SEVERITIES)}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
BUNDLED_RULES = pathlib.Path(__file__).resolve().parent.parent / "rules"


@dataclass
class Candidate:
    tool: str
    rule_id: str
    path: str
    line: int | None = None
    col: int | None = None
    severity: str = "unknown"
    capability: str | None = None
    cwe: str | None = None
    snippet: str | None = None
    message: str | None = None
    fingerprint: str = ""
    raw: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.severity = self.severity if self.severity in SEVERITIES else "unknown"
        if not self.fingerprint:
            self.fingerprint = fingerprint(self.tool, self.rule_id, self.path, self.snippet)


def fingerprint(tool: str, rule_id: str, path: str, snippet: str | None) -> str:
    """Stable across line drift: tool + rule + path + whitespace-normalised code.

    Line numbers move on every commit; content identity does not. Without this, every
    rescan creates a new row and the dashboard fills with duplicates of the same bug.
    """
    body = " ".join((snippet or "").split())
    return hashlib.sha1(f"{tool}|{rule_id}|{path}|{body}".encode()).hexdigest()[:32]


# ---------------------------------------------------------------- discovery
def binary(name: str) -> str | None:
    found = which(name)
    if found:
        return found
    # A venv install is not on PATH when the worker was started by an absolute
    # interpreter path, which is exactly how systemd starts it.
    here = pathlib.Path(sys.executable).parent
    for candidate in (here / name, here / f"{name}.exe"):
        if candidate.exists():
            return str(candidate)
    return None


def inventory() -> dict[str, str | None]:
    return {"ast-grep": binary("ast-grep") or binary("sg"), "gitleaks": binary("gitleaks")}


def rules_dir(conn: sqlite3.Connection) -> pathlib.Path:
    configured = str(cfg.get(conn, "scan.rules_dir") or "")
    return pathlib.Path(configured) if configured else BUNDLED_RULES


# ---------------------------------------------------------------- entry
def run(conn: sqlite3.Connection, job_id: int, repo: pathlib.Path) -> list[Candidate]:
    """Run every configured scanner, record a scan_run each, return the union."""
    tools = [str(t) for t in (cfg.get(conn, "scan.tools") or [])]
    timeout_s = float(cfg.get(conn, "scan.timeout_s") or 900)
    limit = int(cfg.get(conn, "scan.max_findings") or 400)
    found: list[Candidate] = []
    incomplete: list[str] = []

    for tool in tools:
        started = time.time()
        run_id = conn.execute(
            "INSERT INTO scan_runs (job_id, tool, started_at) VALUES (?, ?, ?)",
            (job_id, tool, int(started * 1000)),
        ).lastrowid
        try:
            if tool == "ast-grep":
                candidates, version, argv, error = _astgrep(conn, repo, timeout_s)
            elif tool == "gitleaks":
                candidates, version, argv, error = _gitleaks(conn, job_id, repo, timeout_s)
            else:
                candidates, version, argv, error = [], None, [], f"unknown scanner {tool!r}"
        except Exception as exc:  # a scanner bug must not lose the whole job
            log.exception("scanner %s crashed", tool)
            candidates, version, argv, error = [], None, [], f"{type(exc).__name__}: {exc}"

        found.extend(candidates)
        conn.execute(
            """
            UPDATE scan_runs SET tool_version = ?, argv_json = ?, exit_code = ?,
                                 duration_ms = ?, finished_at = ?, error = ?
            WHERE id = ?
            """,
            (version, json.dumps(argv), 0 if candidates or not error else -1,
             int((time.time() - started) * 1000), int(time.time() * 1000), error, run_id),
        )
        if error:
            log.warning("%s: %s", tool, error)
            if "not installed" not in error:
                incomplete.append(f"{tool}: {error}")

    found.sort(key=lambda c: (_RANK.get(c.severity, 99), c.path, c.line or 0))
    if len(found) > limit:
        log.info("keeping %s of %s candidates (scan.max_findings)", limit, len(found))
        found = found[:limit]
    store(conn, job_id, found)
    if incomplete:
        raise ScanIncomplete("scanner did not finish: " + "; ".join(incomplete))
    return found


def store(conn: sqlite3.Connection, job_id: int, candidates: list[Candidate]) -> int:
    added = 0
    for c in candidates:
        cur = conn.execute(
            """
            INSERT INTO findings (job_id, tool, rule_id, capability, severity, scan_severity,
                                  path, line, col, snippet, message, fingerprint, cwe)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, fingerprint) DO NOTHING
            """,
            (job_id, c.tool, c.rule_id, c.capability, c.severity, c.severity, c.path, c.line,
             c.col, c.snippet, c.message, c.fingerprint, c.cwe),
        )
        added += cur.rowcount
    return added


# ---------------------------------------------------------------- ast-grep
def _astgrep(conn: sqlite3.Connection, repo: pathlib.Path,
             timeout_s: float) -> tuple[list[Candidate], str | None, list[str], str]:
    exe = binary("ast-grep") or binary("sg")
    if not exe:
        return [], None, [], "ast-grep not installed (pip install ast-grep-cli)"
    config = rules_dir(conn)
    if not (config / "sgconfig.yml").exists():
        return [], None, [], f"rule pack missing at {config}"

    kind, target = sandbox.sandboxed_repo(conn, repo)
    argv = [exe, "scan", "--config", str(config / "sgconfig.yml"),
            "--json=stream", "--include-metadata", target]
    version = _version([exe, "--version"])
    res = sandbox.run_scanner(conn, argv, repo, timeout_s=timeout_s, net=False,
                              extra_binds=(str(config.resolve()),))
    if res.timed_out:
        return [], version, argv, f"timed out after {timeout_s:.0f}s"
    if not res.stdout.strip():
        return [], version, argv, (res.summary() if not res.ok else "")
    parsed = parse_astgrep(res.stdout, repo)
    kept = [c for c in parsed if not _GENERATED_PATH.search(c.path)]
    if len(kept) != len(parsed):
        log.info("ast-grep: skipped %d generated/vendored candidate(s)",
                 len(parsed) - len(kept))
    return kept, version, argv, ""


def parse_astgrep(text: str, repo: pathlib.Path) -> list[Candidate]:
    out: list[Candidate] = []
    for item in _json_objects(text):
        rule = item.get("ruleId") or "unknown"
        meta = item.get("metadata") or {}
        start = (item.get("range") or {}).get("start") or {}
        rel = _rel(item.get("file") or "", repo)
        if not rel:
            continue
        line = start.get("line")
        col = start.get("column")
        out.append(Candidate(
            tool="ast-grep",
            rule_id=str(rule),
            path=rel,
            line=int(line) + 1 if line is not None else None,
            col=int(col) + 1 if col is not None else None,
            severity=str(meta.get("severity") or "unknown").lower(),
            capability=meta.get("capability"),
            cwe=meta.get("cwe"),
            snippet=(item.get("lines") or "").strip()[:400] or None,
            message=(item.get("message") or "").strip()[:400] or None,
            raw={"labels": item.get("labels")},
        ))
    return out


# ---------------------------------------------------------------- gitleaks
_GITLEAKS_SEVERITY = {
    "private-key": "critical",
    "aws-secret-access-key": "high",
    "github-pat": "high",
    "generic-api-key": "medium",
}


def _gitleaks(conn: sqlite3.Connection, job_id: int, repo: pathlib.Path,
              timeout_s: float) -> tuple[list[Candidate], str | None, list[str], str]:
    exe = binary("gitleaks")
    if not exe:
        return [], None, [], "gitleaks not installed"
    cache = cfg.path(conn, "scan.cache_dir")
    out_dir = (cache.parent / "scan").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    report_name = f"gitleaks-{job_id}.json"
    config_name = f"gitleaks-{job_id}.toml"
    kind, target = sandbox.sandboxed_repo(conn, repo)
    report_arg = f"/out/{report_name}" if kind == "bwrap" else str(out_dir / report_name)
    config_arg = f"/out/{config_name}" if kind == "bwrap" else str(out_dir / config_name)
    config_path = out_dir / config_name
    config_path.write_text(GITLEAKS_CONFIG, encoding="utf-8")
    max_mb = int(cfg.get(conn, "scan.gitleaks_max_file_mb", 5) or 0)
    argv = [exe, "detect", "--no-git", "--source", target, "--redact",
            "--report-format", "json", "--report-path", report_arg,
            "--exit-code", "0", "--no-banner", "--config", config_arg]
    if max_mb > 0:
        argv += ["--max-target-megabytes", str(max_mb)]
    version = _version([exe, "version"])
    report = out_dir / report_name
    try:
        res = sandbox.run_scanner(conn, argv, repo, timeout_s=timeout_s, net=False,
                                  rw_dirs=[out_dir])
        if res.timed_out:
            return [], version, argv, f"timed out after {timeout_s:.0f}s"
        try:
            text = report.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if not text.strip():
            return [], version, argv, (res.summary() if not res.ok else "no report produced")
        return parse_gitleaks(text, repo), version, argv, ""
    finally:
        report.unlink(missing_ok=True)
        config_path.unlink(missing_ok=True)


def parse_gitleaks(text: str, repo: pathlib.Path) -> list[Candidate]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out: list[Candidate] = []
    for item in data:
        rule = str(item.get("RuleID") or "secret")
        rel = _rel(item.get("File") or "", repo)
        if not rel:
            continue
        line = item.get("StartLine")
        out.append(Candidate(
            tool="gitleaks",
            rule_id=rule,
            path=rel,
            line=int(line) if line else None,
            severity=_GITLEAKS_SEVERITY.get(rule, "high"),
            capability="secret",
            cwe="CWE-798",
            snippet=(item.get("Match") or item.get("Secret") or "")[:200] or None,
            message=(item.get("Description") or "committed secret")[:300],
        ))
    return out


# ---------------------------------------------------------------- helpers
def _json_objects(text: str) -> list[dict]:
    """Accept `--json` (array or object) and `--json=stream` (one per line)."""
    text = _ANSI.sub("", text).strip()
    if not text:
        return []
    if text.startswith(("[", "{")):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)]
        if isinstance(data, dict):
            return [data]
    out = []
    for line in text.splitlines():
        line = line.strip().rstrip(",")
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _rel(path: str, repo: pathlib.Path) -> str:
    if not path:
        return ""
    norm = path.replace("\\", "/")
    # Inside bwrap the checkout is mounted at /repo; the host path does not exist there.
    for prefix in ("/repo/", "repo/", "/job/repo/"):
        if norm.startswith(prefix):
            return norm[len(prefix):]
    try:
        return pathlib.Path(norm).resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        return "" if os.path.isabs(norm) else norm.lstrip("./")


def _version(argv: list[str]) -> str | None:
    from ..proc import run

    res = run(argv, timeout_s=10, max_output_bytes=2048)
    text = (res.stdout or res.stderr or "").strip().splitlines()
    if not text:
        return None
    match = re.search(r"\d+\.\d+\.\d+\S*", text[0])
    return match.group(0) if match else text[0][:40]
