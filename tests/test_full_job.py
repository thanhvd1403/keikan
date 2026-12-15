"""Full worker iteration: adopt → fetch (stubbed to a local tree) → scan → triage → done."""
import json
import pathlib
import re
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.llm import Reply, ToolCall  # noqa: E402
from keikan.worker import fetch, runner, triage  # noqa: E402
from keikan.worker.fetch import Snapshot  # noqa: E402

conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "queue.max_attempts", "3")
# The pipeline refuses to start when triage cannot run; give this test a key and no
# dollar limit so the gate is clear (no real call is ever made — triage.LLM is stubbed).
import os  # noqa: E402
os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
SHA = f"{int(time.time() * 1000):040x}"[-40:]   # a fresh commit each run, so it re-scans
fetch.fetch = lambda c, t: Snapshot(  # type: ignore[assignment]
    sha=SHA, branch="main", committed_at=1795880000000, path=fixture,
    bytes=4096, cached=True)

tid = conn.execute(
    "SELECT id FROM targets WHERE repo = 'fixture'").fetchone()
if tid:
    tid = tid[0]
else:
    with db.tx(conn):
        tid = conn.execute(
            "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
            "VALUES ('github.com', 'local', 'fixture', "
            "'https://github.com/local/fixture', 'active', 'agent', 0, 'python') "
            "RETURNING id").fetchone()[0]
wid = runner.worker_id()
conn.execute("DELETE FROM jobs WHERE target_id = ? AND commit_sha = '' "
             "AND state IN ('done','failed','cancelled')", (tid,))
existing = conn.execute(
    "SELECT id FROM jobs WHERE target_id = ? AND commit_sha = '' "
    "AND state NOT IN ('done','failed','cancelled') ORDER BY id DESC LIMIT 1",
    (tid,)).fetchone()
if existing:
    job_id = existing[0]
    conn.execute(
        "UPDATE jobs SET state = 'claimed', lease_owner = ?, paused_at = NULL, "
        "  lease_expires_at = unixepoch()*1000 + 600000 WHERE id = ?", (wid, job_id))
else:
    with db.tx(conn):
        job_id = conn.execute(
            "INSERT INTO jobs (target_id, commit_sha, state, token_budget, lease_owner, "
            "                  lease_expires_at) "
            "VALUES (?, '', 'claimed', 0, ?, unixepoch()*1000 + 600000) RETURNING id",
            (tid, wid)).fetchone()[0]
conn.execute("UPDATE targets SET deferred_at = NULL WHERE id = ?", (tid,))
conn.execute("DELETE FROM findings WHERE job_id = ?", (job_id,))
conn.commit()

SCRIPT = [
    ToolCall(id="a", name="read", arguments={"path": "repo/app/danger.py"}, raw_arguments=""),
    ToolCall(id="b", name="grep", arguments={"pattern": "os\\.system|eval\\("}, raw_arguments=""),
]
calls = {"n": 0}


class StubLLM:
    configured = True
    session_id = "ses_full"
    conf = {}

    def __init__(self, conn_, purpose="triage", job_id=None, model=None):
        self.conn = conn_
        self.purpose = purpose
        self.job_id = job_id
        self.model = model or "stub-model"
        self.step = 0

    def why_unavailable(self):
        return ""

    def _remaining(self):
        return (0, 0)

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        self.step += 1
        calls["n"] += 1
        system = messages[0]["content"]
        self.conn.execute(
            "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out) "
            "VALUES (?, ?, ?, 1500, 100)",
            (self.job_id, self.purpose, self.model))
        self.conn.execute("UPDATE jobs SET tokens_used = tokens_used + 1600 WHERE id = ?",
                          (self.job_id,))
        if "source-review agent" in system:
            return Reply(text="", tool_calls=[
                ToolCall(id="rv", name="finish",
                         arguments={"summary": "reviewed the fixture; no extra findings"},
                         raw_arguments="")], finish_reason="tool_calls")
        if self.step == 1:
            return Reply(text="", tool_calls=[SCRIPT[0]], finish_reason="tool_calls")
        if self.step == 2:
            return Reply(text="", tool_calls=[SCRIPT[1]], finish_reason="tool_calls")
        if self.step == 3:
            text = messages[1]["content"]
            fps = re.findall(r"fp=([0-9a-f]{8,})", text)
            calls_list = [
                ToolCall(id=f"c{i}", name="save_finding", arguments={
                    "fingerprint": fp,
                    "verdict": "false", "severity": "low", "confidence": 0.7,
                    "reason": "fixture rule hit outside a production entry point",
                    "evidence": [{"path": "app/safe.py", "line": 1, "note": "fixture"}],
                }, raw_arguments="")
                for i, fp in enumerate(fps)
            ]
            return Reply(text="", tool_calls=calls_list, finish_reason="tool_calls")
        return Reply(text="", tool_calls=[
            ToolCall(id="d", name="finish",
                     arguments={"summary": "verified every fixture candidate"},
                     raw_arguments="")], finish_reason="tool_calls")


triage.LLM = StubLLM  # type: ignore[assignment]
runner.register(conn, wid)
result = runner.run_job(conn, wid, job_id)
print("result:", json.dumps(result, indent=1)[:500])

job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
print("job:", {k: job[k] for k in ("state", "commit_sha", "branch", "tokens_used", "last_error")})
print("summary:", (job["agent_summary"] or "")[:80])
rows = conn.execute("SELECT triage_state, severity FROM findings WHERE job_id = ?",
                    (job_id,)).fetchall()
print("findings:", len(rows), "states:", sorted({r[0] for r in rows}))
print("job dir removed:", not pathlib.Path(f"var/jobs/{job_id}").exists())
print("events:", [r[0] for r in conn.execute(
    "SELECT kind FROM events WHERE job_id = ? ORDER BY id DESC", (job_id,))])
print("notifications:", [dict(r) for r in conn.execute(
    "SELECT kind, state FROM notifications ORDER BY id DESC LIMIT 2")])

assert result["state"] == "done", result
assert job["state"] == "done" and job["commit_sha"] == SHA
assert job["tokens_used"] >= 6400
assert rows and all(r["triage_state"] != "pending" for r in rows), rows
assert conn.execute("SELECT COUNT(*) FROM triage_verdicts WHERE finding_id IN "
                    "(SELECT id FROM findings WHERE job_id = ?)", (job_id,)).fetchone()[0] == len(rows)
assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'review.done' "
                    "AND job_id = ?", (job_id,)).fetchone()[0] == 1
print("\nOK")
conn.close()
