"""Findings ordering: severity and found-time, plus the route's validation."""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import db  # noqa: E402
from keikan.web import views  # noqa: E402

path = pathlib.Path(__file__).resolve().parents[1] / "var" / "tmp" / "sort.db"
if path.exists():
    path.unlink()
conn = db.connect(path)
db.migrate(conn)

tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position) "
    "VALUES ('github.com','o','r','https://github.com/o/r','active','user',0) RETURNING id"
).fetchone()[0]
jid = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, token_budget) "
    "VALUES (?, 'abc', 'done', 0) RETURNING id", (tid,)).fetchone()[0]

rows = [
    ("low", "low.py", 3000, "reachable"),
    ("critical", "crit.py", 1000, "reachable"),
    ("high", "high.py", 2000, "pending"),
    ("medium", "med.py", 4000, "unreachable"),
]
for i, (sev, p, ts, state) in enumerate(rows):
    conn.execute(
        "INSERT INTO findings (job_id, tool, rule_id, severity, path, fingerprint, "
        "triage_state, created_at) VALUES (?, 't', ?, ?, ?, ?, ?, ?)",
        (jid, f"r{i}", sev, p, f"fp{i}", state, ts))
conn.commit()

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def order(**kw):
    return [r["severity"] for r in views.findings_list(conn, triage="", **kw)]


check("by severity: critical first", order(sort="severity") == ["critical", "high", "medium", "low"],
      order(sort="severity"))
check("by found: newest first", order(sort="found") == ["medium", "low", "high", "critical"],
      order(sort="found"))
check("unknown sort falls back to severity",
      order(sort="'; drop table findings; --") == ["critical", "high", "medium", "low"])
check("filters still apply", order(sort="found", severity="high") == ["high"])
check("default is severity", order() == ["critical", "high", "medium", "low"])

print("multi-select")
check("two severities",
      order(sort="severity", severity=["critical", "low"]) == ["critical", "low"],
      order(sort="severity", severity=["critical", "low"]))
check("comma string works too",
      order(sort="severity", severity="critical,low") == ["critical", "low"])
check("triage list unions states",
      [r["triage_state"] for r in views.findings_list(
          conn, triage=["reachable", "unreachable"], sort="severity")]
      == ["reachable", "unreachable", "reachable"])
check("'open' expands to pending/uncertain/reachable (not unreachable)",
      [r["severity"] for r in views.findings_list(conn, triage=["open"], sort="found")]
      == ["low", "high", "critical"])
check("empty list means any",
      [r["severity"] for r in views.findings_list(conn, triage=[], severity=[], sort="found")]
      == ["medium", "low", "high", "critical"])
check("severity + triage compose",
      [r["path"] for r in views.findings_list(
          conn, triage=["reachable"], severity=["critical", "low"], sort="severity")]
      == ["crit.py", "low.py"])

paths = [r["path"] for r in views.findings_list(conn, triage="", sort="found")]
check("found sort carries paths", paths[0] == "med.py", paths)

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
