"""The agent loop's stop predicate: used by the recon-only switch."""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan.agent import loop  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


class Call:
    def __init__(self, name, args=None):
        self.id = "c1"
        self.name = name
        self.arguments = args or {}
        self.raw_arguments = "{}"

    def bad_arguments(self, why):
        return why


class Reply:
    def __init__(self, calls=(), text=""):
        self.tool_calls = list(calls)
        self.text = text


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def chat(self, messages, tools=None, model=None):
        self.calls += 1
        return self.replies.pop(0)


print("T1 stopped before the first model call")
llm = FakeLLM([])
result = loop.run(llm, loop.Tools(), "sys", "task",
                  should_stop=lambda: "recon stopped by the operator")
check("cancelled", result.stopped == "cancelled", result.stopped)
check("reason recorded", "operator" in result.error, result.error)
check("no model call wasted", llm.calls == 0, llm.calls)

print("T2 stopped at the next step boundary")
tools = loop.Tools()
tools.add("look", "a tool", {}, lambda args: "ok")
llm = FakeLLM([Reply([Call("look")]), Reply([], "should not happen")])
seen = {"n": 0}


def stop_after_first():
    seen["n"] += 1
    return None if seen["n"] == 1 else "recon stopped by the operator"


result = loop.run(llm, tools, "sys", "task", finish_tool=None, should_stop=stop_after_first)
check("cancelled", result.stopped == "cancelled", result.stopped)
check("one step completed", result.steps == 1, result.steps)
check("model called once", llm.calls == 1, llm.calls)

print("T3 no predicate and no finish tool keeps prose as no_finish")
llm = FakeLLM([Reply([], "all done")])
result = loop.run(llm, loop.Tools(), "sys", "task", finish_tool=None)
check("no_finish as before", result.stopped == "no_finish", result.stopped)
check("summary kept", result.summary == "all done", result.summary)
check("only one call", llm.calls == 1, llm.calls)

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
