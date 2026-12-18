"""Review pass still runs when the scanner found no candidates."""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.llm import Reply, ToolCall  # noqa: E402
from keikan.worker import triage  # noqa: E402

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "review.enabled", True)

tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position, language, size_kb) "
    "VALUES ('github.com','local','fixture-empty','https://github.com/local/fixture-empty',"
    "'active','user',0,'python',4) RETURNING id").fetchone()[0]
job_id = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
    "                  branch, token_budget) "
    "VALUES (?, ?, 'triaging', 'empty-worker', unixepoch()*1000 + 600000, 'main', 0) "
    "RETURNING id", (tid, "d" * 40)).fetchone()[0]
conn.commit()
job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
target = conn.execute("SELECT * FROM targets WHERE id=?", (tid,)).fetchone()


class ReviewOnlyLLM:
    configured = True
    model = "empty-stub"

    def __init__(self, conn_, purpose="triage", job_id=None, model=None):
        self.conn = conn_
        self.job_id = job_id
        self.step = 0

    def why_unavailable(self):
        return ""

    def _remaining(self):
        return (0, 0)

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        system = messages[0]["content"]
        assert "source-review agent" in system, system[:100]
        self.step += 1
        self.conn.execute(
            "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out) "
            "VALUES (?, 'review', 'empty-stub', 500, 50)", (self.job_id,))
        if "cross-unit pass" in system:
            return Reply(text="", tool_calls=[
                ToolCall(id="e3", name="finish",
                         arguments={"summary": "cross-unit pass complete"},
                         raw_arguments="")], finish_reason="tool_calls")
        if self.step == 1:
            return Reply(text="", tool_calls=[
                ToolCall(id="e1", name="save_finding", arguments={
                    "verdict": "uncertain", "severity": "medium", "capability": "rce",
                    "confidence": 0.4, "title": "Fixture review candidate",
                    "path": "app/danger.py", "line": 10,
                    "reason": "eval of request input needs a reachable caller to confirm",
                    "evidence": [{"path": "app/danger.py", "line": 10, "note": "eval"}],
                }, raw_arguments="")], finish_reason="tool_calls")
        return Reply(text="", tool_calls=[
            ToolCall(id="e2", name="finish", arguments={"summary": "reviewed fixture"},
                     raw_arguments="")], finish_reason="tool_calls")


triage.LLM = ReviewOnlyLLM  # type: ignore[assignment]
report = triage.triage(conn, job, target, fixture)
print("report:", report)
assert report["candidates"] == 0 and report["stopped"] == "skipped", report
assert "No static-analysis candidates" in report["summary"], report
rv = report["review"]
assert rv["stopped"] == "done" and rv["new"] == 1 and rv["uncertain"] == 1, rv
row = conn.execute("SELECT tool, triage_state FROM findings WHERE job_id=?", (job_id,)).fetchone()
assert row["tool"] == "agent" and row["triage_state"] == "uncertain", dict(row)
print("\nOK")
conn.close()
