"""save_finding validates evidence paths/lines against the job checkout."""
import json
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import db  # noqa: E402
from keikan.agent import Tools  # noqa: E402
from keikan.worker.finding_tools import (  # noqa: E402
    Counters,
    register_save_finding,
)

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
conn = db.connect()
tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
    "VALUES ('github.com','local','fixture-evidence','https://github.com/local/fixture-evidence',"
    "'active','user',0,'python') RETURNING id").fetchone()[0]
jid = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
    "                  branch, token_budget, repo_dir) "
    "VALUES (?, ?, 'triaging', 'ev-worker', unixepoch()*1000 + 600000, 'main', 0, ?) "
    "RETURNING id", (tid, "e" * 40, str(fixture))).fetchone()[0]
fid = conn.execute(
    "INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line, "
    "snippet, message, fingerprint) VALUES (?, 'ast-grep', 'py-eval', 'rce', 'high', "
    "'app/danger.py', 10, 'eval(x)', 'eval sink', 'fp-evidence') RETURNING id",
    (jid,)).fetchone()[0]
conn.commit()
job = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
target = conn.execute("SELECT * FROM targets WHERE id = ?", (tid,)).fetchone()

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


tools = Tools()
register_save_finding(tools, conn, job, target, "stub", 1, Counters(),
                      allow_new=True, assigned={fid})


def call(args):
    return json.loads(tools.call("save_finding", args))


base = {
    "fingerprint": "fp-evidence", "verdict": "false", "severity": "low",
    "confidence": 0.8, "reason": "checked and not reachable",
}

res = call({**base, "evidence": [{"path": "app/missing.py", "line": 1, "note": "x"}]})
check("missing evidence path rejected", "error" in res and "does not exist" in res["error"], res)
state = conn.execute("SELECT triage_state FROM findings WHERE id=?", (fid,)).fetchone()[0]
check("rejected save leaves finding pending", state == "pending", state)

res = call({**base, "evidence": [{"path": "app/danger.py", "line": 9999, "note": "x"}]})
check("line past EOF rejected", "error" in res and "past the end" in res["error"], res)

res = call({**base, "evidence": [{"path": "../etc/passwd", "line": 1, "note": "x"}]})
check("path escape rejected",
      "error" in res and ("invalid repo path" in res["error"]
                          or "escapes" in res["error"]), res)

res = call({**base, "evidence": [{"path": "repo/app/danger.py", "line": 1, "note": "x"}]})
check("valid evidence accepted and normalized", res.get("saved") == fid, res)
row = conn.execute("SELECT triage_state, evidence FROM findings WHERE id=?", (fid,)).fetchone()
check("false verdict saved", row["triage_state"] == "false", row["triage_state"])
check("evidence path normalized to repo-relative",
      json.loads(row["evidence"])[0]["path"] == "app/danger.py", row["evidence"])

res = call({"verdict": "uncertain", "severity": "medium", "confidence": 0.4,
            "title": "new lead", "path": "app/missing.py", "line": 1,
            "reason": "possible eval", "evidence": [{"path": "app/danger.py", "line": 1}]})
check("new finding with missing path rejected",
      "error" in res and "does not exist" in res["error"], res)
res = call({"verdict": "uncertain", "severity": "medium", "confidence": 0.4,
            "title": "new lead", "path": "app/danger.py", "line": 1,
            "reason": "possible eval", "evidence": [{"path": "app/danger.py", "line": 1}]})
check("new finding with real path accepted", res.get("new") is True and "saved" in res, res)
row = conn.execute("SELECT tool, triage_state FROM findings WHERE id=?",
                   (res.get("saved"),)).fetchone()
check("new finding stored as agent uncertain",
      row is not None and row["tool"] == "agent" and row["triage_state"] == "uncertain",
      dict(row) if row else None)

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
