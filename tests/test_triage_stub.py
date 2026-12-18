"""Triage orchestration with a scripted model: gate, verdicts, review pass, no network."""
import json
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.llm import Reply, ToolCall, Usage  # noqa: E402
from keikan.worker import triage  # noqa: E402

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "review.enabled", True)

tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position, language, size_kb) "
    "VALUES ('github.com','local','fixture-stub','https://github.com/local/fixture-stub',"
    "'active','user',0,'python',4) RETURNING id").fetchone()[0]
job_id = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
    "                  branch, token_budget) "
    "VALUES (?, ?, 'triaging', 'test-worker', unixepoch()*1000 + 600000, 'main', 0) "
    "RETURNING id", (tid, "a" * 40)).fetchone()[0]
rows = [
    ("fp-alpha", "py-eval", "critical", "rce", "app/danger.py", 10),
    ("fp-beta", "js-innerhtml", "medium", "xss", "app/web.js", 4),
]
for fp, rule, sev, cap, path, line in rows:
    conn.execute(
        "INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line, "
        "snippet, message, fingerprint) VALUES (?, 'ast-grep', ?, ?, ?, ?, ?, 'x', 'm', ?)",
        (job_id, rule, cap, sev, path, line, fp))
conn.commit()
job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
target = conn.execute("SELECT * FROM targets WHERE id = ?", (tid,)).fetchone()


class StubLLM:
    configured = True
    session_id = "ses_stub"
    conf = {}

    def __init__(self, conn_, purpose="triage", job_id=None, model=None):
        self.conn = conn_
        self.purpose = purpose
        self.job_id = job_id
        self.model = model or "stub-model"
        self.step = 0
        self.kind = None

    def why_unavailable(self):
        return ""

    def _remaining(self):
        return (0, 0)

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        system = messages[0]["content"]
        if "source-review agent" in system:
            kind = "review" if "cross-unit pass" in system else "unit"
        else:
            kind = "verify"
        if self.kind is None:
            self.kind = kind
        self.step += 1
        if self.kind == "review":
            call = ToolCall(id="r-cross", name="finish",
                            arguments={"summary": "cross-unit pass complete"},
                            raw_arguments="")
        elif self.kind == "unit":
            if self.step == 1:
                call = ToolCall(id="r1", name="save_finding", arguments={
                    "verdict": "true", "severity": "high", "capability": "rce",
                    "confidence": 0.8, "title": "Fixture dynamic eval",
                    "rule_id": "agent-review", "path": "app/danger.py", "line": 10,
                    "reason": "request input reaches eval in the fixture handler",
                    "detail": "## Path\nhandler -> eval",
                    "repro": ["import app.danger", "call handler with name"],
                    "evidence": [{"path": "app/danger.py", "line": 10, "note": "eval sink"}],
                }, raw_arguments="")
            else:
                call = ToolCall(id="r2", name="finish",
                                arguments={"summary": "review found one extra issue"},
                                raw_arguments="")
        else:
            if self.step == 1:
                # Early finish must be rejected while both candidates are pending.
                call = ToolCall(id="c0", name="finish",
                                arguments={"summary": "early"}, raw_arguments="")
            elif self.step == 2:
                call = ToolCall(id="c1", name="read",
                                arguments={"path": "repo/app/danger.py"}, raw_arguments="")
            elif self.step == 3:
                call = ToolCall(id="c2", name="save_finding", arguments={
                    "fingerprint": "fp-alpha", "verdict": "true", "severity": "critical",
                    "confidence": 0.9, "reason": "user input reaches eval",
                    "detail": "## Attack path\ninput -> eval",
                    "repro": ["call handler(name='1+1')", "eval executes the expression"],
                    "evidence": [{"path": "app/danger.py", "line": 10, "note": "eval sink"}],
                }, raw_arguments="")
            elif self.step == 4:
                call = ToolCall(id="c3", name="save_finding", arguments={
                    "fingerprint": "fp-beta", "verdict": "false", "severity": "low",
                    "confidence": 0.8, "reason": "innerHTML is only in a sample file",
                    "evidence": [{"path": "app/web.js", "line": 4, "note": "sample"}],
                }, raw_arguments="")
            else:
                call = ToolCall(id="c4", name="finish",
                                arguments={"summary": "verified all assigned candidates"},
                                raw_arguments="")
        usage = Usage(tokens_in=1200, tokens_out=200)
        self.conn.execute(
            "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out) "
            "VALUES (?, ?, 'stub-model', 1200, 200)", (self.job_id, self.purpose))
        self.conn.execute("UPDATE jobs SET tokens_used = tokens_used + 1400 WHERE id = ?",
                          (self.job_id,))
        return Reply(text="", tool_calls=[call], usage=usage, finish_reason="tool_calls")


triage.LLM = StubLLM  # type: ignore[assignment]
report = triage.triage(conn, job, target, fixture)
print("report:", json.dumps(report, indent=1)[:900])

print("\nfindings:")
for r in conn.execute("SELECT tool, fingerprint, triage_state, severity, confidence "
                      "FROM findings WHERE job_id = ? ORDER BY id", (job_id,)):
    print(" ", dict(r))
print("\nverdicts:", [(r["stage"], r["verdict"], r["model"]) for r in conn.execute(
    "SELECT tv.* FROM triage_verdicts tv JOIN findings f ON f.id = tv.finding_id "
    "WHERE f.job_id = ? ORDER BY tv.id", (job_id,))])
print("tokens_used:", conn.execute("SELECT tokens_used FROM jobs WHERE id=?",
                                   (job_id,)).fetchone()[0])
print("job dir removed:", not (pathlib.Path("var/jobs") / str(job_id)).exists())

assert report["saved"] == 2 and report["true"] == 1 and report["false"] == 1
assert report["stopped"] == "done" and report["pending_after"] == 0
assert report["batches"] == 1 and report["steps"] == 5, report
assert conn.execute("SELECT triage_state FROM findings WHERE job_id=? AND fingerprint='fp-alpha'",
                    (job_id,)).fetchone()[0] == "true"
assert conn.execute("SELECT triage_state FROM findings WHERE job_id=? AND fingerprint='fp-beta'",
                    (job_id,)).fetchone()[0] == "false"

rv = report["review"]
assert rv["stopped"] == "done" and rv["new"] == 1 and rv["true"] == 1, rv
agent_row = conn.execute("SELECT tool, triage_state, confidence FROM findings "
                         "WHERE job_id=? AND tool='agent'", (job_id,)).fetchone()
assert agent_row and agent_row["triage_state"] == "true", dict(agent_row)
stages = [r["stage"] for r in conn.execute(
    "SELECT tv.stage FROM triage_verdicts tv JOIN findings f ON f.id=tv.finding_id "
    "WHERE f.job_id=? ORDER BY tv.id", (job_id,))]
assert stages == [1, 1, 2], stages
assert not (pathlib.Path("var/jobs") / str(job_id)).exists()
print("\nOK")
conn.close()
