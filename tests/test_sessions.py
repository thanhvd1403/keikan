"""Durable agent sessions: messages persisted, resume the same conversation, logs."""
import copy
import json
import os
import pathlib
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from keikan import db  # noqa: E402
from keikan.agent import Tools  # noqa: E402
from keikan.agent import loop as agent_loop  # noqa: E402
from keikan.agent.session import SessionStore  # noqa: E402
from keikan.agent.subagents import SubagentSpec, TaskManager  # noqa: E402
from keikan.llm import BudgetStop, Reply, ToolCall  # noqa: E402
from keikan.worker.finding_tools import register_finish  # noqa: E402

conn = db.connect()
store = SessionStore(conn)
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def make_tools():
    tools = Tools()
    tools.add("noop", "no-op", {"x": {"type": "string"}}, lambda a: "ok", ["x"])
    tools.add("big", "big output", {}, lambda a: "z" * 8000)
    tools.add("finish", "finish", {"summary": {"type": "string"}},
              lambda a: '{"ok": true}', ["summary"])
    return tools


class SeqLLM:
    configured = True
    model = "seq-model"
    conf = {}
    session_id = None

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []
        self.session_id = None

    def chat(self, messages, tools=None, model=None):
        self.seen.append(copy.deepcopy(messages))
        action = self.replies.pop(0)
        if isinstance(action, Exception):
            raise action
        return action


print("T1 session store persists messages, compaction checkpoint and full log")
s = store.create(purpose="review", agent="review", title="T1", model="fake",
                 system="sys", task="task")
check("session id has OpenCode shape", s.id.startswith("ses_") and len(s.id) == 30, s.id)
check("initial system+task messages stored",
      store.messages(s.id) == [{"role": "system", "content": "sys"},
                               {"role": "user", "content": "task"}],
      store.messages(s.id))
store.append_message(s.id, {"role": "assistant", "content": "hi", "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "noop", "arguments": "{}"}}]},
    {"finish_reason": "tool_calls"})
store.append_message(s.id, {"role": "tool", "tool_call_id": "c1", "content": "ok"})
store.append_message(s.id, {"role": "system", "content": "extra system"}, None)
store.append_message(s.id, {"role": "assistant", "content": "old answer"})
store.append_message(s.id, {"role": "user", "content": "<conversation-checkpoint>c</conversation-checkpoint>"},
                     {"compaction": True, "summary_chars": 1})
store.append_message(s.id, {"role": "assistant", "content": "after checkpoint"})
active = store.messages(s.id)
check("active context is system + checkpoint + later messages",
      [m["role"] for m in active] == ["system", "system", "user", "assistant"]
      and active[2]["content"].startswith("<conversation-checkpoint>")
      and active[-1]["content"] == "after checkpoint", active)
full = store.log(s.id)
check("full log keeps compacted history", len(full) == 8 and any(
    e["data"].get("content") == "old answer" for e in full), len(full))
check("message meta records compaction", any(
    (e["meta"] or {}).get("compaction") for e in full))

print("T2 budget stop parks the session; the next run resumes the same messages")
tools = make_tools()
sess = store.create(purpose="review", agent="review", title="T2", job_id=None,
                    model="seq-model", system="sys", task="task")
llm1 = SeqLLM([
    Reply(text="", tool_calls=[ToolCall(id="c1", name="noop", arguments={"x": "1"},
                                        raw_arguments='{"x":"1"}')],
          finish_reason="tool_calls"),
    BudgetStop("5-hour spend limit reached ($1.00 of $1.00)"),
])
r1 = agent_loop.run(llm1, tools, "sys", "task", finish_tool="finish",
                    session_store=store, session_id=sess.id)
check("first run stopped on budget", r1.stopped == "budget", r1.stopped)
check("session parked as budget", store.get(sess.id).status == "budget",
      store.get(sess.id).status)
check("tool call and result were persisted before the model call",
      [m["role"] for m in store.messages(sess.id)] == ["system", "user", "assistant", "tool"]
      and store.messages(sess.id)[3]["content"] == "ok", store.messages(sess.id))
check("loop uses persisted session id for provider headers",
      llm1.session_id == sess.id, llm1.session_id)
expected = store.messages(sess.id)
llm2 = SeqLLM([
    Reply(text="", tool_calls=[ToolCall(id="c2", name="finish",
                                        arguments={"summary": "done"},
                                        raw_arguments='{"summary":"done"}')],
          finish_reason="tool_calls"),
])
r2 = agent_loop.run(llm2, tools, "sys", "task", finish_tool="finish",
                    session_store=store, session_id=sess.id)
check("resumed run finishes done", r2.stopped == "done" and r2.finished, r2.stopped)
check("next run sends exactly the persisted history", llm2.seen[0] == expected,
      (len(llm2.seen[0]), len(expected)))
check("same session resumed, not replaced",
      store.get(sess.id).status == "completed"
      and store.get(sess.id).resume_count == 1
      and len([r for r in store.list(limit=100) if r["title"] == "T2"]) == 1,
      (store.get(sess.id).status, store.get(sess.id).resume_count))
check("resumed provider session id is stable", llm2.session_id == sess.id, llm2.session_id)

print("T3 interrupted tool call is settled before resuming")
s3 = store.create(purpose="review", agent="review", system="sys", task="task")
store.append_message(s3.id, {"role": "assistant", "content": "", "tool_calls": [
    {"id": "lost", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
    {"finish_reason": "tool_calls"})
llm3 = SeqLLM([
    Reply(text="", tool_calls=[ToolCall(id="f", name="finish",
                                        arguments={"summary": "recovered"},
                                        raw_arguments='{"summary":"recovered"}')],
          finish_reason="tool_calls"),
])
r3 = agent_loop.run(llm3, tools, "sys", "task", finish_tool="finish",
                    session_store=store, session_id=s3.id)
first = llm3.seen[0]
check("missing tool result replaced with interrupted error",
      first[-1]["role"] == "tool" and first[-1]["tool_call_id"] == "lost"
      and "Tool execution interrupted" in first[-1]["content"], first[-1])
check("recovered session finishes", r3.stopped == "done", r3.stopped)
check("interrupted repair logged", any(
    (e["meta"] or {}).get("interrupted") for e in store.log(s3.id)))

print("T4 compaction checkpoint is durable and resumed context stays compact")
SUMMARY = "## Objective\n- verify\n\n## Next Move\n1. finish"


class CompactLLM:
    configured = True
    model = "compact-model"
    conf = {"agent.context_tokens": 1200, "agent.compact_keep_tokens": 100}
    session_id = None

    def __init__(self, phase):
        self.phase = phase
        self.seen = []

    def chat(self, messages, tools=None, model=None):
        self.seen.append((tools, copy.deepcopy(messages)))
        if tools is None:
            return Reply(text=SUMMARY, tool_calls=[], finish_reason="stop")
        if self.phase == "first":
            if len([x for x in self.seen if x[0] is not None]) == 1:
                return Reply(text="", tool_calls=[ToolCall(
                    id="big", name="big", arguments={}, raw_arguments="{}")],
                    finish_reason="tool_calls")
            raise BudgetStop("5-hour spend limit reached ($1.00 of $1.00)")
        return Reply(text="", tool_calls=[ToolCall(
            id="fin", name="finish", arguments={"summary": "done"},
            raw_arguments='{"summary":"done"}')], finish_reason="tool_calls")


s4 = store.create(purpose="review", agent="review", model="compact-model",
                  system="sys", task="task")
c1 = CompactLLM("first")
r4 = agent_loop.run(c1, tools, "sys", "task", finish_tool="finish",
                    session_store=store, session_id=s4.id)
check("compaction happened before budget stop",
      r4.compactions == 1 and r4.stopped == "budget", (r4.compactions, r4.stopped))
check("checkpoint persisted and active context compact",
      len(store.messages(s4.id)) == 2
      and store.messages(s4.id)[1]["content"].startswith("<conversation-checkpoint>"),
      [m["role"] for m in store.messages(s4.id)])
check("full log still has the original tool exchange",
      any(e["role"] == "tool" for e in store.log(s4.id)))
c2 = CompactLLM("second")
r4b = agent_loop.run(c2, tools, "sys", "task", finish_tool="finish",
                     session_store=store, session_id=s4.id)
check("resumed compacted session finishes",
      r4b.stopped == "done" and store.get(s4.id).status == "completed", r4b.stopped)
check("resumed model request starts at the checkpoint",
      c2.seen[0][0] is not None
      and c2.seen[0][1][1]["content"].startswith("<conversation-checkpoint>"),
      c2.seen[0][1][1]["content"][:40])


print("T5 child subagent session resumes after budget stop and reports once")


def fake_tools(conn_, llm):
    t = Tools()
    register_finish(t)
    return t


SPEC = SubagentSpec("fake", "fake worker", "You are a fake worker.", fake_tools)


class BudgetChild:
    configured = True
    model = "fake"

    def __init__(self, conn_, purpose="subagent"):
        pass

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        raise BudgetStop("5-hour spend limit reached ($0.50 of $0.50)")


class OkChild:
    configured = True
    model = "fake"

    def __init__(self, conn_, purpose="subagent"):
        self.seen = []

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        self.seen.append(copy.deepcopy(messages))
        return Reply(text="", tool_calls=[ToolCall(
            id="f", name="finish", arguments={"summary": "child resumed and done"},
            raw_arguments="")], finish_reason="tool_calls")


def wait_task(mgr, task_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = mgr.get(task_id)
        if rec is not None and rec.status != "running":
            return rec
        time.sleep(0.01)
    raise AssertionError(f"task {task_id} did not finish: {mgr.get(task_id)}")


parent = store.create(purpose="review", agent="review", title="T5 parent",
                      model="fake", system="parent sys", task="parent task")
mgr1 = TaskManager(str(db.db_path()), job_id=1,
                   llm_factory=lambda c, p: BudgetChild(c, p),
                   specs={"fake": SPEC}, max_concurrency=1,
                   max_steps=5, max_seconds=10, parent_session_id=parent.id)
t = mgr1.spawn("child task", "do child work", "fake")
rec = wait_task(mgr1, t["task_id"])
check("child stopped with budget", rec.status == "budget", rec.brief())
children = store.children(parent.id)
check("one child session linked to parent",
      len(children) == 1 and children[0].parent_id == parent.id
      and children[0].status == "budget", [(c.id, c.status) for c in children])
child_id = children[0].id
check("child initial task persisted",
      [m["role"] for m in store.messages(child_id)] == ["system", "user"],
      store.messages(child_id))
mgr1.close()

ok_children = []


def ok_factory(c, p):
    llm = OkChild(c, p)
    ok_children.append(llm)
    return llm


mgr2 = TaskManager(str(db.db_path()), job_id=1, llm_factory=ok_factory,
                   specs={"fake": SPEC}, max_concurrency=1,
                   max_steps=5, max_seconds=10, parent_session_id=parent.id)
check("restored report is available", mgr2.wait(timeout=5.0), "no report")
report_msgs = mgr2.drain()
rec2 = wait_task(mgr2, "task-1")
check("restored child resumed its session",
      rec2.status == "completed" and "child resumed and done" in rec2.summary,
      rec2.brief())
check("no duplicate child session created",
      len(store.children(parent.id)) == 1
      and store.get(child_id).status == "completed"
      and store.get(child_id).resume_count == 1,
      (len(store.children(parent.id)), store.get(child_id).status,
       store.get(child_id).resume_count))
check("restored child saw its persisted history",
      ok_children and ok_children[0].seen
      and ok_children[0].seen[0] == [{"role": "system", "content": "You are a fake worker."},
                                     {"role": "user", "content": "do child work"}],
      ok_children[0].seen[0] if ok_children and ok_children[0].seen else None)
check("parent gets one completion report",
      len(report_msgs) == 1 and 'task_id="task-1"' in report_msgs[0]["content"]
      and 'status="completed"' in report_msgs[0]["content"], report_msgs)
mgr2.close()

print("T6 CLI lists sessions and prints a transcript/log")
env = os.environ.copy()
out = subprocess.run([sys.executable, "-m", "keikan", "sessions"], cwd=ROOT,
                     env=env, capture_output=True, text=True, encoding="utf-8",
                     errors="replace")
check("sessions list works", out.returncode == 0 and sess.id in out.stdout,
      (out.stdout[-400:], out.stderr[-400:]))
out = subprocess.run([sys.executable, "-m", "keikan", "sessions", sess.id],
                     cwd=ROOT, env=env, capture_output=True, text=True,
                     encoding="utf-8", errors="replace")
check("session transcript prints messages",
      out.returncode == 0 and "--- #1 system ---" in out.stdout
      and "--- #3 assistant ---" in out.stdout and "noop" in out.stdout,
      out.stdout[-500:])
out = subprocess.run([sys.executable, "-m", "keikan", "sessions", sess.id, "--json"],
                     cwd=ROOT, env=env, capture_output=True, text=True,
                     encoding="utf-8", errors="replace")
try:
    blob = json.loads(out.stdout)
    cli_ok = (out.returncode == 0 and blob["session"]["id"] == sess.id
              and len(blob["messages"]) >= 4)
except Exception:
    blob = {}
    cli_ok = False
check("session JSON log works", cli_ok, out.stdout[:200] + out.stderr[:200])

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
