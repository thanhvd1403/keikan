"""Triage batches: all pending findings get a verdict; stalls stop with an error."""
import pathlib
import re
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
cfg.set_value(conn, "review.enabled", False)
cfg.set_value(conn, "triage.batch_size", 1)


def make_job(repo, fps):
    tid = conn.execute(
        "INSERT INTO targets (host, owner, repo, url, state, lane, position, language, size_kb) "
        "VALUES ('github.com','local',?, ?, 'active','user',0,'python',4) RETURNING id",
        (repo, f"https://github.com/local/{repo}")).fetchone()[0]
    jid = conn.execute(
        "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
        "                  branch, token_budget) "
        "VALUES (?, ?, 'triaging', 'batch-worker', unixepoch()*1000 + 600000, 'main', 0) "
        "RETURNING id", (tid, "c" * 40)).fetchone()[0]
    for i, fp in enumerate(fps):
        conn.execute(
            "INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line, "
            "snippet, message, fingerprint) VALUES (?, 'ast-grep', 'py-eval', 'rce', ?, "
            "'app/danger.py', ?, 'x', 'm', ?)",
            (jid, "critical" if i == 0 else "medium", 10 + i, fp))
    conn.commit()
    return jid, tid


class BatchLLM:
    configured = True
    model = "batch-stub"

    def __init__(self, conn_, purpose="triage", job_id=None, model=None):
        self.conn = conn_
        self.job_id = job_id
        self.purpose = purpose
        self.model = model or "batch-stub"
        self.step = 0

    def why_unavailable(self):
        return ""

    def _remaining(self):
        return (0, 0)

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        self.step += 1
        text = messages[1]["content"]
        fps = re.findall(r"fp=([a-z0-9-]+)", text)
        fp = fps[0]
        if self.step == 1:
            call = ToolCall(id="s1", name="save_finding", arguments={
                "fingerprint": fp, "verdict": "false", "severity": "low",
                "confidence": 0.8, "reason": "verified not reachable",
                "evidence": [{"path": "app/danger.py", "line": 10, "note": "test"}],
            }, raw_arguments="")
        elif self.step == 2:
            call = ToolCall(id="s2", name="finish",
                            arguments={"summary": f"done {fp}"}, raw_arguments="")
        else:
            call = ToolCall(id="s3", name="finish",
                            arguments={"summary": "extra finish"}, raw_arguments="")
        self.conn.execute(
            "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out) "
            "VALUES (?, ?, ?, 500, 50)", (self.job_id, self.purpose, self.model))
        return Reply(text="", tool_calls=[call], finish_reason="tool_calls")


class StubbornLLM(BatchLLM):
    """Never saves a verdict: returns noisy finish/text and makes no progress."""

    def chat(self, messages, tools=None, model=None):
        self.step += 1
        self.conn.execute(
            "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out) "
            "VALUES (?, ?, ?, 500, 50)", (self.job_id, self.purpose, self.model))
        if self.step == 1:
            call = ToolCall(id="x1", name="finish", arguments={"summary": "done"},
                            raw_arguments="")
            return Reply(text="", tool_calls=[call], finish_reason="tool_calls")
        return Reply(text="I am thinking about it.", tool_calls=[], finish_reason="stop")


print("T1 batch_size=1 loops until every candidate has a verdict")
jid, tid = make_job("fixture-batch", ["fp-a", "fp-b", "fp-c"])
job = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
target = conn.execute("SELECT * FROM targets WHERE id=?", (tid,)).fetchone()
triage.LLM = BatchLLM  # type: ignore[assignment]
report = triage.triage(conn, job, target, fixture)
print("  report:", {k: report[k] for k in ("candidates", "batches", "saved", "true",
                                            "false", "stopped", "pending_after")})
assert report["batches"] == 3 and report["saved"] == 3, report
assert report["pending_after"] == 0 and report["stopped"] == "done", report
states = [r[0] for r in conn.execute(
    "SELECT triage_state FROM findings WHERE job_id=? ORDER BY id", (jid,))]
assert states == ["false", "false", "false"], states

print("T2 a model that never saves stalls with an honest error, not done")
jid2, tid2 = make_job("fixture-stall", ["fp-stuck"])
job2 = conn.execute("SELECT * FROM jobs WHERE id=?", (jid2,)).fetchone()
target2 = conn.execute("SELECT * FROM targets WHERE id=?", (tid2,)).fetchone()
triage.LLM = StubbornLLM  # type: ignore[assignment]
report2 = triage.triage(conn, job2, target2, fixture)
print("  report:", {k: report2.get(k) for k in ("stopped", "pending_after", "error")})
assert report2["pending_after"] == 1, report2
assert report2["stopped"] == "stalled" and "no progress" in report2["error"], report2
print("\nOK")
conn.close()
