"""Background subagent manager and triage delegation (OpenCode-style task tool)."""
import json
import pathlib
import sys
import threading
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.agent import Tools  # noqa: E402
from keikan.agent.subagents import SubagentSpec, TaskManager  # noqa: E402
from keikan.llm import BudgetStop, LLMError, Reply, ToolCall  # noqa: E402
from keikan.worker import triage  # noqa: E402
from keikan.worker.finding_tools import register_finish  # noqa: E402

conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "review.enabled", False)


def wait_finished(manager, task_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = manager.get(task_id)
        if rec is not None and rec.status != "running":
            return rec
        time.sleep(0.01)
    raise AssertionError(f"task {task_id} did not finish: {manager.get(task_id)}")


def fake_tools(conn_, llm):
    tools = Tools()
    register_finish(tools)
    return tools


SPEC = SubagentSpec("fake", "fake worker", "You are a fake worker.", fake_tools)


class BlockingLLM:
    configured = True
    model = "fake"
    gate = threading.Event()

    def __init__(self, conn_, purpose="subagent"):
        self.conn = conn_
        self.purpose = purpose

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        BlockingLLM.gate.wait(5)
        return Reply(text="", tool_calls=[
            ToolCall(id="f", name="finish", arguments={"summary": "fake done"},
                     raw_arguments="")], finish_reason="tool_calls")


class BudgetLLM:
    configured = True
    model = "fake"

    def __init__(self, conn_, purpose="subagent"):
        pass

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        raise BudgetStop("5-hour spend limit reached ($0.50 of $0.50)")


print("T1 manager: concurrency cap, cancel, report, resume")
mgr = TaskManager(str(db.db_path()), job_id=1,
                  llm_factory=lambda c, p: BlockingLLM(c, p),
                  specs={"fake": SPEC}, max_concurrency=1,
                  max_steps=5, max_seconds=10)
first = mgr.spawn("first task", "do the first thing", "fake")
assert first["status"] == "running" and first["task_id"] == "task-1", first
second = mgr.spawn("second task", "do the second thing", "fake")
assert "error" in second and "max concurrent" in second["error"], second
assert mgr.cancel(first["task_id"])["cancelled"] is True
BlockingLLM.gate.set()
rec = wait_finished(mgr, first["task_id"])
assert rec.status == "cancelled", rec.status
messages = mgr.drain()
assert len(messages) == 1 and 'status="cancelled"' in messages[0]["content"], messages
assert not mgr.active()
third = mgr.spawn("continued task", "finish the follow-up", "fake", first["task_id"])
assert third["status"] == "running", third
rec = wait_finished(mgr, first["task_id"])
assert rec.status == "completed" and "fake done" in rec.summary, rec.brief()
mgr.close()

print("T2 budget stop becomes a fatal report")
mgr2 = TaskManager(str(db.db_path()), job_id=1,
                   llm_factory=lambda c, p: BudgetLLM(c, p),
                   specs={"fake": SPEC}, max_concurrency=1,
                   max_steps=5, max_seconds=10)
t = mgr2.spawn("expensive task", "do it", "fake")
rec = wait_finished(mgr2, t["task_id"])
assert rec.status == "budget" and "spend limit" in rec.error, rec.brief()
assert "spend limit" in mgr2.fatal, mgr2.fatal
mgr2.close()

print("T3 triage delegates a candidate to a background verifier")
fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position, language, size_kb) "
    "VALUES ('github.com','local','fixture-bg','https://github.com/local/fixture-bg',"
    "'active','user',0,'python',4) RETURNING id").fetchone()[0]
job_id = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, lease_owner, lease_expires_at, "
    "                  branch, token_budget) "
    "VALUES (?, ?, 'triaging', 'bg-worker', unixepoch()*1000 + 600000, 'main', 0) "
    "RETURNING id", (tid, "b" * 40)).fetchone()[0]
for fp, rule, sev, path, line in [
    ("fp-alpha", "py-eval", "critical", "app/danger.py", 10),
    ("fp-beta", "js-innerhtml", "medium", "app/web.js", 4),
]:
    conn.execute(
        "INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line, "
        "snippet, message, fingerprint) VALUES (?, 'ast-grep', ?, 'x', ?, ?, ?, 'x', 'm', ?)",
        (job_id, rule, sev, path, line, fp))
conn.commit()
job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
target = conn.execute("SELECT * FROM targets WHERE id = ?", (tid,)).fetchone()

gate = threading.Event()
seen = {"sub_messages": [], "main_steps": 0, "sub_steps": 0}
lock = threading.Lock()


class MainLLM:
    configured = True
    model = "stub-model"

    def __init__(self, conn_, purpose="triage", job_id=None, model=None):
        self.conn = conn_
        self.purpose = purpose
        self.job_id = job_id
        self.model = model or "stub-model"
        self.step = 0
        self.sub_step = 0

    def why_unavailable(self):
        return ""

    def _remaining(self):
        return (0, 0)

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        system = messages[0]["content"]
        self.conn.execute(
            "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out) "
            "VALUES (?, ?, ?, 1000, 100)", (self.job_id, self.purpose, self.model))
        if "verification subagent" in system:
            # The verifier child.
            gate.wait(5)
            self.sub_step += 1
            with lock:
                seen["sub_steps"] = max(seen["sub_steps"], self.sub_step)
            if self.sub_step == 1:
                return Reply(text="", tool_calls=[
                    ToolCall(id="s1", name="save_finding", arguments={
                        "fingerprint": "fp-alpha", "verdict": "true", "severity": "critical",
                        "confidence": 0.9, "reason": "request input reaches eval",
                        "detail": "handler -> eval",
                        "repro": ["call handler(name='1+1')", "eval runs the expression"],
                        "evidence": [{"path": "app/danger.py", "line": 10, "note": "eval"}],
                    }, raw_arguments="")], finish_reason="tool_calls")
            return Reply(text="", tool_calls=[
                ToolCall(id="s2", name="finish", arguments={"summary": "alpha verified true"},
                         raw_arguments="")], finish_reason="tool_calls")
        # Main verification agent.
        self.step += 1
        step = self.step
        with lock:
            seen["main_steps"] += 1
        if step == 1:
            return Reply(text="", tool_calls=[
                ToolCall(id="m1", name="task", arguments={
                    "description": "verify alpha",
                    "subagent_type": "verifier",
                    "prompt": "Verify fingerprint fp-alpha at app/danger.py:10. "
                              "Call save_finding with the verdict and finish.",
                }, raw_arguments="")], finish_reason="tool_calls")
        if step == 2:
            return Reply(text="", tool_calls=[
                ToolCall(id="m2", name="read", arguments={"path": "repo/app/safe.py"},
                         raw_arguments="")], finish_reason="tool_calls")
        if step == 3:
            gate.set()
            return Reply(text="waiting for the verifier", tool_calls=[],
                         finish_reason="stop")
        if step == 4:
            for m in messages:
                content = str(m.get("content") or "")
                if m.get("role") == "user" and "<subagent task_id=" in content:
                    with lock:
                        seen["sub_messages"].append(content)
            return Reply(text="", tool_calls=[
                ToolCall(id="m3", name="save_finding", arguments={
                    "fingerprint": "fp-beta", "verdict": "false", "severity": "low",
                    "confidence": 0.8, "reason": "sample file, not a production surface",
                    "evidence": [{"path": "app/web.js", "line": 4, "note": "sample"}],
                }, raw_arguments="")], finish_reason="tool_calls")
        return Reply(text="", tool_calls=[
            ToolCall(id="m4", name="finish", arguments={"summary": "verified both candidates"},
                     raw_arguments="")], finish_reason="tool_calls")


triage.LLM = MainLLM  # type: ignore[assignment]
report = triage.triage(conn, job, target, fixture)
print("report:", json.dumps(report, indent=1)[:700])
assert report["saved"] == 2 and report["true"] == 1 and report["false"] == 1, report
assert report["stopped"] == "done" and report["pending_after"] == 0, report
assert report["steps"] == 5, report
assert seen["sub_steps"] >= 2, seen
assert seen["sub_messages"] and 'status="completed"' in seen["sub_messages"][0], seen
states = {r["fingerprint"]: r["triage_state"] for r in conn.execute(
    "SELECT fingerprint, triage_state FROM findings WHERE job_id = ?", (job_id,))}
assert states == {"fp-alpha": "true", "fp-beta": "false"}, states
purposes = {r[0] for r in conn.execute(
    "SELECT DISTINCT purpose FROM llm_calls WHERE job_id = ?", (job_id,))}
assert "subagent" in purposes and "triage" in purposes, purposes

print("T4 failed helper is retried once automatically")
flaky = {"calls": 0}


class FlakyLLM:
    configured = True
    model = "fake"

    def __init__(self, conn_, purpose="subagent"):
        pass

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        flaky["calls"] += 1
        if flaky["calls"] == 1:
            raise LLMError("request failed: read timed out")
        return Reply(text="", tool_calls=[
            ToolCall(id="f", name="finish", arguments={"summary": "retry succeeded"},
                     raw_arguments="")], finish_reason="tool_calls")


mgr3 = TaskManager(str(db.db_path()), job_id=1,
                   llm_factory=lambda c, p: FlakyLLM(c, p),
                   specs={"fake": SPEC}, max_concurrency=1,
                   max_steps=5, max_seconds=10)
t = mgr3.spawn("flaky task", "try again", "fake")
rec = wait_finished(mgr3, t["task_id"])
assert rec.status == "completed" and "retry succeeded" in rec.summary, rec.brief()
assert rec.retries == 1 and flaky["calls"] == 2, (rec.brief(), flaky)
mgr3.close()

print("T5 empty no-finish error records finish_reason and retries once")
empty = {"calls": 0}


class EmptyLLM:
    configured = True
    model = "fake"

    def __init__(self, conn_, purpose="subagent"):
        pass

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        empty["calls"] += 1
        return Reply(text="", tool_calls=[], finish_reason="stop")


mgr4 = TaskManager(str(db.db_path()), job_id=1,
                   llm_factory=lambda c, p: EmptyLLM(c, p),
                   specs={"fake": SPEC}, max_concurrency=1,
                   max_steps=5, max_seconds=10)
t = mgr4.spawn("empty task", "say nothing", "fake")
rec = wait_finished(mgr4, t["task_id"])
assert rec.status == "error" and "finish_reason=stop" in rec.error, rec.brief()
assert rec.retries == 1 and empty["calls"] == 6, (rec.brief(), empty)
mgr4.close()
print("\nOK")
conn.close()
