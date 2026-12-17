"""Review budget stops park the job at the review checkpoint and resume later."""
import os
import json
import pathlib
import re
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, sandbox  # noqa: E402
from keikan.llm import BudgetStop, Reply, ToolCall  # noqa: E402
from keikan.worker import job as jobmod, runner, scanners, triage  # noqa: E402
from keikan.worker.fetch import Snapshot  # noqa: E402

os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "review.enabled", True)
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


mode = {"value": "budget"}
captured = {"task": "", "json_file": False, "json_text": "", "review_calls": 0}


class ReviewStub:
    configured = True
    model = "stub-model"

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
        if self.purpose == "review":
            captured["review_calls"] += 1
            if mode["value"] == "budget":
                raise BudgetStop("5-hour spend limit reached ($0.50 of $0.50)")
            if mode["value"] == "no_finish":
                return Reply(text="", tool_calls=[], finish_reason="stop")
            captured["task"] = messages[1]["content"]
            results_file = (sandbox.job_dir(self.conn, self.job_id) / "work" /
                            "triage-results.json")
            captured["json_file"] = results_file.is_file()
            captured["json_text"] = (results_file.read_text(encoding="utf-8")
                                     if captured["json_file"] else "")
            return Reply(text="", tool_calls=[
                ToolCall(id="rf", name="finish",
                         arguments={"summary": "reviewed the remaining surface"},
                         raw_arguments="")], finish_reason="tool_calls")
        self.step += 1
        if mode["value"] == "triage_budget":
            raise BudgetStop("5-hour spend limit reached ($0.50 of $0.50)")
        if self.step == 1:
            task = messages[1]["content"]
            fp = re.search(r"fp=([A-Za-z0-9_-]+)", task).group(1)
            return Reply(text="", tool_calls=[
                ToolCall(id="s1", name="save_finding", arguments={
                    "fingerprint": fp, "verdict": "false", "severity": "low",
                    "confidence": 0.9,
                    "reason": "not reachable from production",
                    "evidence": [{"path": "app/danger.py", "line": 10, "note": "eval"}],
                }, raw_arguments="")], finish_reason="tool_calls")
        return Reply(text="", tool_calls=[
            ToolCall(id="f1", name="finish", arguments={"summary": "phase1 verified"},
                     raw_arguments="")], finish_reason="tool_calls")


triage.LLM = ReviewStub  # type: ignore[assignment]
counts = {"fetch": 0, "scan": 0}
jobmod.fetch.fetch = lambda c, t: (  # type: ignore[assignment]
    counts.__setitem__("fetch", counts["fetch"] + 1) or
    Snapshot(sha="1" * 40, branch="main", committed_at=1, path=fixture, bytes=1,
             cached=True))


def fake_scan(conn_, job_id, repo):
    counts["scan"] += 1
    cand = scanners.Candidate(tool="ast-grep", rule_id="py-eval", path="app/danger.py",
                              line=10, severity="high", snippet="eval(x)",
                              message="eval")
    scanners.store(conn_, job_id, [cand])
    return [cand]


jobmod.scanners.run = fake_scan  # type: ignore[assignment]
wid = runner.worker_id()
runner.register(conn, wid)


def make_job(slug, commit=""):
    with db.tx(conn):
        tid = conn.execute(
            "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
            "VALUES ('github.com', 'review-resume', ?, ?, 'active', 'agent', 0, 'python') "
            "RETURNING id",
            (slug, f"https://github.com/review-resume/{slug}")).fetchone()["id"]
        jid = conn.execute(
            "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
            "                  token_budget) "
            "VALUES (?, ?, 'claimed', ?, unixepoch()*1000 + 600000, 0) RETURNING id",
            (tid, commit, wid)).fetchone()["id"]
    return tid, jid


print("T1 budget stop during review parks at the review checkpoint")
_tid, job_id = make_job("budget-review")
result = runner.run_job(conn, wid, job_id)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
job_dir = sandbox.job_dir(conn, job_id)
review_rows = conn.execute(
    "SELECT * FROM sessions WHERE job_id = ? AND purpose = 'review' AND parent_id IS NULL",
    (job_id,)).fetchall()
captured["review_session"] = review_rows[0]["id"] if len(review_rows) == 1 else ""
check("first run parked", result.get("state") == "parked", result)
check("job queued", row["state"] == "queued", row["state"])
check("review checkpoint recorded", row["resume_stage"] == "reviewing",
      row["resume_stage"])
check("sandbox kept with triage results file",
      row["work_env"] == str(job_dir)
      and (job_dir / "work" / "triage-results.json").is_file(),
      (row["work_env"], str(job_dir), job_dir.exists()))
check("phase1 finding remained verified",
      conn.execute("SELECT triage_state FROM findings WHERE job_id=?",
                   (job_id,)).fetchone()[0] == "false")
check("fetch/scan ran once", counts == {"fetch": 1, "scan": 1}, counts)
check("review session persisted on disk before parking",
      len(review_rows) == 1 and captured["review_session"].startswith("ses_")
      and review_rows[0]["status"] == "budget"
      and conn.execute("SELECT COUNT(*) FROM session_messages WHERE session_id = ?",
                       (captured["review_session"],)).fetchone()[0] == 2,
      [dict(r) for r in review_rows])

print("T2 resume continues review with all stage-1 results and completes")
mode["value"] = "done"
with db.tx(conn):
    conn.execute(
        "UPDATE jobs SET state='claimed', lease_owner=?, paused_at=NULL, "
        "lease_expires_at=unixepoch()*1000 + 600000 WHERE id=?", (wid, job_id))
result = runner.run_job(conn, wid, job_id)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
check("resumed review finishes done", result.get("state") == "done", result)
check("no second fetch or scan", counts == {"fetch": 1, "scan": 1}, counts)
check("review gets the triage results path, not the whole triage dump",
      "work/triage-results.json" in captured["task"]
      and "not reachable from production" not in captured["task"],
      captured["task"][:500])
check("full triage-results.json existed during review with the stored reason",
      captured["json_file"] and "not reachable from production" in captured["json_text"])
try:
    triage_rows = json.loads(captured["json_text"])
except ValueError:
    triage_rows = []
row0 = triage_rows[0] if triage_rows else {}
check("triage results include full verdict report and identifiers",
      len(triage_rows) == 1
      and bool(row0.get("fingerprint"))
      and row0.get("verdict") == "false"
      and row0.get("triage_state") == "false"
      and row0.get("verdict_stage") == 1
      and row0.get("reason") == "not reachable from production"
      and row0.get("verdict_count") == 1
      and bool(row0.get("path")) and row0.get("line") == 10
      and row0.get("evidence") is not None
      and "scan_severity" in row0,
      row0)
check("resume_stage and work_env cleared",
      row["resume_stage"] is None and row["work_env"] is None, dict(row))
check("job dir removed after completion", not job_dir.exists())
check("review findings/summary included",
      "reviewed the remaining surface" in (row["agent_summary"] or ""),
      row["agent_summary"])
review_rows2 = conn.execute(
    "SELECT * FROM sessions WHERE job_id = ? AND purpose = 'review' AND parent_id IS NULL",
    (job_id,)).fetchall()
check("resume reused the same review session (no new session)",
      len(review_rows2) == 1 and review_rows2[0]["id"] == captured["review_session"]
      and review_rows2[0]["status"] == "completed"
      and review_rows2[0]["resume_count"] == 1,
      [dict(r) for r in review_rows2])
check("review transcript kept the original task and appended the next turn",
      conn.execute("SELECT COUNT(*) FROM session_messages WHERE session_id = ?",
                   (captured["review_session"],)).fetchone()[0] >= 4
      and conn.execute(
          "SELECT data FROM session_messages WHERE session_id=? AND seq=2",
          (captured["review_session"],)).fetchone()[0].find(
              "work/triage-results.json") >= 0,
      captured["task"][:100])

print("T3 non-budget incomplete review retries the job instead of marking done")
mode["value"] = "no_finish"
_tid2, job_id2 = make_job("incomplete-review", commit="c" * 40)
with db.tx(conn):
    conn.execute(
        "UPDATE jobs SET repo_dir=?, resume_stage='reviewing' WHERE id=?",
        (str(fixture), job_id2))
result = runner.run_job(conn, wid, job_id2)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id2,)).fetchone()
check("incomplete review requeued for retry",
      result.get("state", "").startswith("retry") and row["state"] == "queued",
      (result, dict(row)))
check("review checkpoint preserved for retry", row["resume_stage"] == "reviewing",
      row["resume_stage"])
check("attempt counted", row["attempts"] == 1, row["attempts"])
check("error mentions review incomplete",
      "review incomplete" in (row["last_error"] or ""), row["last_error"])

print("T4 real triage budget park keeps the sandbox for the triage checkpoint")
mode["value"] = "triage_budget"
_tid3, job_id3 = make_job("triage-budget")
result = runner.run_job(conn, wid, job_id3)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id3,)).fetchone()
job_dir3 = sandbox.job_dir(conn, job_id3)
check("triage budget park queued at triaging",
      result.get("state") == "parked" and row["state"] == "queued"
      and row["resume_stage"] == "triaging", (result, dict(row)))
check("triage budget park kept work_env and job dir",
      row["work_env"] == str(job_dir3) and job_dir3.is_dir(),
      (row["work_env"], str(job_dir3)))
triage_rows = conn.execute(
    "SELECT * FROM sessions WHERE job_id = ? AND purpose = 'triage' AND parent_id IS NULL",
    (job_id3,)).fetchall()
check("triage session persisted on disk before parking",
      len(triage_rows) == 1 and triage_rows[0]["status"] == "budget"
      and conn.execute("SELECT COUNT(*) FROM session_messages WHERE session_id = ?",
                       (triage_rows[0]["id"],)).fetchone()[0] == 2,
      [dict(r) for r in triage_rows])
triage_session = triage_rows[0]["id"]

print("T5 triage resume continues the same session and completes")
mode["value"] = "done"
with db.tx(conn):
    conn.execute(
        "UPDATE jobs SET state='claimed', lease_owner=?, paused_at=NULL, "
        "lease_expires_at=unixepoch()*1000 + 600000 WHERE id=?", (wid, job_id3))
result = runner.run_job(conn, wid, job_id3)
row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id3,)).fetchone()
check("resumed triage job finishes done", result.get("state") == "done", result)
check("triage job dir removed after completion", not job_dir3.exists())
check("triage session resumed in place",
      conn.execute("SELECT COUNT(*) FROM sessions WHERE job_id = ? AND purpose = 'triage' "
                   "AND parent_id IS NULL", (job_id3,)).fetchone()[0] == 1
      and conn.execute("SELECT status FROM sessions WHERE id = ?",
                       (triage_session,)).fetchone()[0] == "completed"
      and conn.execute("SELECT resume_count FROM sessions WHERE id = ?",
                       (triage_session,)).fetchone()[0] == 1,
      conn.execute("SELECT status, resume_count FROM sessions WHERE id = ?",
                   (triage_session,)).fetchone()[:])
check("finding verified after resumed triage",
      conn.execute("SELECT triage_state FROM findings WHERE job_id = ?",
                   (job_id3,)).fetchone()[0] == "false")

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
