"""Agent loop: unlimited limits, finite step cap, background message drain/wait."""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan.agent import Tools  # noqa: E402
from keikan.agent.loop import run as loop_run  # noqa: E402
from keikan.llm import Reply, ToolCall  # noqa: E402


def finish_call():
    return ToolCall(id="fin", name="finish", arguments={"summary": "done"}, raw_arguments="")


class ScriptLLM:
    def __init__(self, actions):
        self.actions = list(actions)
        self.n = 0
        self.seen = []

    def chat(self, messages, tools=None, model=None):
        self.seen.append([dict(m) for m in messages])
        action = self.actions[min(self.n, len(self.actions) - 1)]
        self.n += 1
        if isinstance(action, Reply):
            return action
        return Reply(text="", tool_calls=[action], finish_reason="tool_calls")


tools = Tools()
tools.add("noop", "no-op", {"x": {"type": "string"}}, lambda a: "ok", ["x"])
tools.add("finish", "finish", {"summary": {"type": "string"}},
          lambda a: '{"ok": true}', ["summary"])

print("T1 default limits are unlimited (25 tool steps + finish)")
actions = [ToolCall(id=f"s{i}", name="noop", arguments={"x": str(i)}, raw_arguments="")
           for i in range(25)] + [finish_call()]
res = loop_run(ScriptLLM(actions), tools, "sys", "task", finish_tool="finish")
assert res.stopped == "done" and res.steps == 26 and res.tool_calls == 26, res
print("  steps:", res.steps, "stopped:", res.stopped)

print("T2 a configured finite max_steps still stops")
res = loop_run(ScriptLLM([actions[0]] * 5), tools, "sys", "task",
               max_steps=2, finish_tool="finish")
assert res.stopped == "max_steps" and res.steps == 2, res

print("T3 background report wakes an idle main model")
bg = {"ready": False, "sent": False}


class BG:
    def drain(self):
        if bg["ready"] and not bg["sent"]:
            bg["sent"] = True
            return [{"role": "user", "content": "<subagent status=\"completed\">ok</subagent>"}]
        return []

    def active(self):
        return not bg["sent"]

    def wait(self, timeout=1.0):
        bg["ready"] = True
        return True


llm = ScriptLLM([Reply(text="waiting for child", tool_calls=[], finish_reason="stop"),
                 finish_call()])
res = loop_run(llm, tools, "sys", "task", finish_tool="finish", background=BG())
assert res.stopped == "done" and res.steps == 2, res
second_messages = llm.seen[1]
assert any("<subagent" in str(m.get("content") or "") for m in second_messages), second_messages
assert any(m.get("role") == "assistant" and "waiting for child" in m.get("content", "")
           for m in second_messages), second_messages
print("  report delivered after one wait; steps:", res.steps)

print("T4 prose without finish is nudged to call finish")
llm = ScriptLLM([Reply(text="all done", tool_calls=[], finish_reason="stop"),
                 finish_call()])
res = loop_run(llm, tools, "sys", "task", finish_tool="finish")
assert res.stopped == "done" and res.steps == 2 and llm.n == 2, (res, llm.n)
nudge_msgs = llm.seen[1]
assert any(m.get("role") == "user" and "finish" in str(m.get("content", ""))
           for m in nudge_msgs), nudge_msgs
assert any(m.get("role") == "assistant" and "all done" in m.get("content", "")
           for m in nudge_msgs), nudge_msgs
print("  nudged once, then finish accepted")

print("T5 repeated prose still terminates after the bounded nudges")
llm = ScriptLLM([Reply(text="still prose", tool_calls=[], finish_reason="stop")])
res = loop_run(llm, tools, "sys", "task", finish_tool="finish")
assert res.stopped == "no_finish" and res.summary == "still prose", res
assert llm.n == 3, llm.n   # initial answer + 2 nudges
print("  terminated no_finish after", llm.n, "calls")
print("\nOK")
