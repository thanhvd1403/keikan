"""Scanner timeouts/incomplete scans retry the job; gitleaks gets path/size limits."""
import os
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.proc import ProcResult  # noqa: E402
from keikan.worker import job as jobmod, runner, scanners  # noqa: E402

os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
conn = db.connect()
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
    "VALUES ('github.com','local','fixture-scan-guard',"
    "'https://github.com/local/fixture-scan-guard','active','user',0,'python') "
    "RETURNING id").fetchone()[0]
jid = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, token_budget) "
    "VALUES (?, 'old-commit', 'scanning', 0) RETURNING id", (tid,)).fetchone()[0]
conn.commit()

orig_ast, orig_git = scanners._astgrep, scanners._gitleaks
orig_binary, orig_version = scanners.binary, scanners._version
orig_sandboxed = scanners.sandbox.sandboxed_repo
orig_run_scanner = scanners.sandbox.run_scanner

try:
    print("T1 a scanner timeout raises ScanIncomplete instead of silently finishing")
    cfg.set_value(conn, "scan.tools", ["ast-grep", "gitleaks"])
    conn.execute("UPDATE jobs SET state='scanning' WHERE id=?", (jid,))
    conn.commit()
    scanners._astgrep = lambda *a, **k: ([], "0.51", ["ast-grep"], "timed out after 1800s")
    scanners._gitleaks = lambda *a, **k: ([], "8", ["gitleaks"], "not installed")
    try:
        scanners.run(conn, jid, fixture)
        check("ScanIncomplete raised", False)
    except scanners.ScanIncomplete as exc:
        check("ScanIncomplete raised", "ast-grep" in str(exc) and "timed out" in str(exc),
              str(exc))
    row = conn.execute(
        "SELECT error FROM scan_runs WHERE job_id=? AND tool='ast-grep' ORDER BY id DESC LIMIT 1",
        (jid,)).fetchone()
    check("timeout recorded on the scan_run", "timed out" in (row["error"] or ""),
          row["error"])

    print("T2 a missing optional binary is still a graceful skip")
    scanners._astgrep = lambda *a, **k: ([], "0.51", ["ast-grep"], "")
    scanners._gitleaks = lambda *a, **k: ([], None, ["gitleaks"], "gitleaks not installed")
    found = scanners.run(conn, jid, fixture)
    check("not-installed gitleaks does not fail the scan", found == [], found)

    print("T3 gitleaks runs with an allowlist config and file-size cap")
    scanners._astgrep, scanners._gitleaks = orig_ast, orig_git
    captured = {}

    def fake_run_scanner(conn_, argv, repo, **kw):
        captured["argv"] = argv
        cfg_idx = argv.index("--config")
        cfg_path = pathlib.Path(argv[cfg_idx + 1])
        captured["config_text"] = cfg_path.read_text(encoding="utf-8")
        captured["config_exists"] = cfg_path.is_file()
        rep_idx = argv.index("--report-path")
        pathlib.Path(argv[rep_idx + 1]).write_text("[]", encoding="utf-8")
        return ProcResult(argv=argv, exit_code=0)

    scanners.binary = lambda name: "gitleaks" if name == "gitleaks" else None
    scanners._version = lambda argv: "8.0.0"
    scanners.sandbox.sandboxed_repo = lambda c, r: ("local", str(r))
    scanners.sandbox.run_scanner = fake_run_scanner
    cfg.set_value(conn, "scan.gitleaks_max_file_mb", 5)
    found = scanners._gitleaks(conn, jid, fixture, 1800)
    argv = captured.get("argv") or []
    check("config passed to gitleaks", "--config" in argv and captured.get("config_exists"))
    check("allowlist excludes generated/vendor trees",
          "deployments/" in captured.get("config_text", "")
          and "node_modules/" in captured.get("config_text", ""))
    check("max-target-megabytes passed", "--max-target-megabytes" in argv
          and argv[argv.index("--max-target-megabytes") + 1] == "5", argv)
    check("config file cleaned up after scan", not pathlib.Path(
        argv[argv.index("--config") + 1]).exists())
    check("empty report parses to no candidates", found[0] == [], found)

    print("T4 a timed-out gitleaks call reports timed out")
    scanners.sandbox.run_scanner = lambda conn_, argv, repo, **kw: ProcResult(
        argv=argv, exit_code=-9, timed_out=True)
    found = scanners._gitleaks(conn, jid, fixture, 1800)
    check("gitleaks timeout is explicit", "timed out" in found[3], found[3])

    print("T5 job.py retries a job whose scanner did not finish")
    from keikan.worker.fetch import Snapshot

    orig_fetch = jobmod.fetch.fetch
    jobmod.fetch.fetch = lambda c, t: Snapshot(
        sha="f" * 40, branch="main", committed_at=1, path=fixture, bytes=1, cached=True)
    jobmod.scanners.run = lambda *a, **k: (_ for _ in ()).throw(
        scanners.ScanIncomplete("gitleaks: timed out after 1800s"))
    wid = runner.worker_id()
    runner.register(conn, wid)
    jid2 = conn.execute(
        "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
        "                  token_budget) VALUES (?, '', 'claimed', ?, "
        "unixepoch()*1000 + 600000, 0) RETURNING id", (tid, wid)).fetchone()[0]
    conn.commit()
    result = runner.run_job(conn, wid, jid2)
    row = conn.execute("SELECT state, attempts, next_attempt_at, last_error FROM jobs "
                       "WHERE id=?", (jid2,)).fetchone()
    check("incomplete scan requeues with retry backoff",
          result.get("state", "").startswith("retry") and row["state"] == "queued",
          (result, dict(row)))
    check("attempt counted and error recorded",
          row["attempts"] == 1 and "ScanIncomplete" in (row["last_error"] or ""),
          dict(row))
    check("next attempt scheduled", row["next_attempt_at"] is not None)
    jobmod.fetch.fetch = orig_fetch
finally:
    scanners._astgrep, scanners._gitleaks = orig_ast, orig_git
    scanners.binary, scanners._version = orig_binary, orig_version
    scanners.sandbox.sandboxed_repo = orig_sandboxed
    scanners.sandbox.run_scanner = orig_run_scanner

print("T6 new defaults")
check("recon interval is hourly", cfg.DEFAULTS["recon.interval_minutes"] == 60)
check("LLM timeout is 300s", cfg.DEFAULTS["llm.timeout_s"] == 300)
check("scan timeout is 1800s", cfg.DEFAULTS["scan.timeout_s"] == 1800)
check("gitleaks max file size default set",
      cfg.DEFAULTS["scan.gitleaks_max_file_mb"] == 5)
print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
