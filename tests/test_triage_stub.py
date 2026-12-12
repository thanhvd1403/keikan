"""Triage orchestration with a scripted model: no API key, no network, no tokens."""
import json
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.llm import Reply, ToolCall, Usage  # noqa: E402
from keikan.worker import triage  # noqa: E402

repo = (pathlib.Path(__file__).resolve().parents[1]
        / "var/cache/repos/github.com/expressjs/express/43fca52d28a422c8")
if not repo.is_dir():
    print("SKIP: cached express checkout missing (populate var/cache/repos first)")
    raise SystemExit(77)

conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)

job = conn.execute("SELECT * FROM jobs WHERE id = 2").fetchone()
target = conn.execute("SELECT * FROM targets WHERE id = ?", (job["target_id"],)).fetchone()

conn.execute("DELETE FROM findings WHERE job_id = 2")
conn.execute("DELETE FROM triage_verdicts")
conn.execute("UPDATE jobs SET tokens_used = 0, token_budget = 40000 WHERE id = 2")
rows = [
    ("fp-alpha", "py-eval", "critical", "rce", "lib/router/index.js", 10),
    ("fp-beta", "js-innerhtml", "medium", "xss", "lib/response.js", 42),
]
for fp, rule, sev, cap, path, line in rows:
    conn.execute(
        "INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line, "
        "snippet, message, fingerprint) VALUES (2, 'ast-grep', ?, ?, ?, ?, ?, 'x', 'm', ?)",
        (rule, cap, sev, path, line, fp))
conn.commit()

SCRIPT = [
    ToolCall(id="c1", name="read", arguments={"path": "repo/package.json", "limit": 4}, raw_arguments=""),
    ToolCall(id="c2", name="grep", arguments={"pattern": "eval\\(", "path": "repo/lib"},
             raw_arguments=""),
    ToolCall(id="c3", name="save_finding", arguments={
        "fingerprint": "fp-alpha", "verdict": "reachable", "severity": "critical",
        "confidence": 0.9, "reason": "user input reaches eval",
        "detail": "## Attack path\nGET /q -> eval(q)",
        "repro": ["send `GET /q?x=1+1`", "the response contains `2`"],
        "evidence": [{"path": "lib/router/index.js", "line": 10, "note": "sink"}]},
        raw_arguments=""),
    ToolCall(id="c4", name="save_finding", arguments={
        "fingerprint": "fp-beta", "verdict": "unreachable", "severity": "low",
        "confidence": 0.8, "reason": "value is escaped upstream",
        "evidence": [{"path": "lib/response.js", "line": 42, "note": "escape() first"}]},
        raw_arguments=""),
    ToolCall(id="c5", name="finish", arguments={"summary": "one real, one FP"}, raw_arguments=""),
]


class StubLLM:
    configured = True
    session_id = "ses_stub"
    model = "stub-model"
    conf = {}

    def __init__(self, *a, **k):
        self.conn = conn
        self.step = 0

    def why_unavailable(self):
        return ""

    def _remaining(self):
        return (40000, 40000)

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        call = SCRIPT[self.step]
        self.step += 1
        # the real adapter does the accounting; the stub has to do it too
        usage = Usage(tokens_in=1200, tokens_out=200)
        conn.execute("INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out) "
                     "VALUES (2, 'triage', 'stub-model', 1200, 200)")
        conn.execute("UPDATE jobs SET tokens_used = tokens_used + 1400 WHERE id = 2")
        return Reply(text="", tool_calls=[call], usage=usage, finish_reason="tool_calls")


triage.LLM = StubLLM  # type: ignore[assignment]
report = triage.triage(conn, job, target, repo)
print("report:", json.dumps(report, indent=1)[:600])

print("\nfindings:")
for r in conn.execute("SELECT fingerprint, triage_state, severity, confidence, detail, repro, "
                      "evidence FROM findings WHERE job_id = 2 ORDER BY id"):
    print(" ", dict(r))
print("\nverdicts:", [(r["verdict"], r["model"], r["confidence"]) for r in conn.execute(
    "SELECT * FROM triage_verdicts ORDER BY id")])
print("tokens_used:", conn.execute("SELECT tokens_used FROM jobs WHERE id=2").fetchone()[0])
print("job dir removed:", not (pathlib.Path("var/jobs/2")).exists())

assert report["saved"] == 2 and report["reachable"] == 1
assert conn.execute("SELECT triage_state FROM findings WHERE fingerprint='fp-alpha'"
                    ).fetchone()[0] == "reachable"
assert conn.execute("SELECT triage_state FROM findings WHERE fingerprint='fp-beta'"
                    ).fetchone()[0] == "unreachable"
steps = conn.execute("SELECT repro FROM findings WHERE fingerprint='fp-alpha'").fetchone()[0]
assert steps and "GET /q?x=1+1" in steps, steps
print("\nOK")
conn.close()
