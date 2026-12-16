"""Context compaction: threshold, structured summary, recent-tail keep, nudges."""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan.agent import Tools  # noqa: E402
from keikan.agent import compact  # noqa: E402
from keikan.agent.loop import run as loop_run  # noqa: E402
from keikan.llm import Reply, ToolCall  # noqa: E402

SUMMARY = """## Objective
- Verify candidates in the repository.

## Requirements
- Keep verdicts honest.

## Decisions
- Delegate independent checks.

## Work State
### Completed
- Checked the first batch.

### Active
- (none)

### Blocked
- (none)

## Next Move
1. Finish the session.

## Relevant Files
- `src/app.py`: entry point

## Important Context
- No confirmed vulnerabilities yet."""

print("T1 flattening drops tool results before losing exchanges")
msgs = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "start"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "t1", "type": "function",
         "function": {"name": "read", "arguments": "{\"path\":\"a.py\"}"}}]},
    {"role": "tool", "tool_call_id": "t1", "content": "y" * 12000},
]
text = compact._flatten_and_drop_oldest(msgs, 300)
assert text and "[Tool result omitted]" in text, text
assert "start" in text and "read(" in text
print("  shortened transcript:", len(text), "chars")

print("T2 recent tail keeps newest entries within keep, drops old")
msgs = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "first " + "a" * 1000},
    {"role": "assistant", "content": "first answer " + "b" * 1000},
    {"role": "user", "content": "second question"},
    {"role": "assistant", "content": "second answer"},
]
tail = compact.recent_tail(msgs, 40)
assert "second question" in tail and "second answer" in tail, tail
assert "first " not in tail
print("  tail starts at latest exchange:", repr(tail[:60]))

print("T3 compact() updates a previous checkpoint and keeps recent text")


class SummaryLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, tools=None, model=None):
        self.calls.append((messages, tools))
        text = self.replies.pop(0) if self.replies else SUMMARY
        return Reply(text=text, tool_calls=[], finish_reason="stop")


previous = ("<conversation-checkpoint>\n<summary>\nold summary\n</summary>\n"
            "<recent-context>\n[User]: old recent\n</recent-context>\n"
            "</conversation-checkpoint>")
messages = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": previous},
    {"role": "user", "content": "new question"},
    {"role": "assistant", "content": "new answer"},
]
llm = SummaryLLM([SUMMARY])
new_messages, meta = compact.compact(
    llm, messages, context_tokens=6000, keep_tokens=1000)
assert meta["update"] is True
request = llm.calls[0][0]
assert "Update the existing checkpoint" in request[1]["content"]
assert "old summary" in request[1]["content"]
checkpoint = new_messages[1]["content"]
assert "<conversation-checkpoint>" in checkpoint and "<summary>" in checkpoint
assert "new question" in checkpoint and "old recent" not in checkpoint, checkpoint
print("  update prompt sent; checkpoint rebuilt")

print("T4 loop compacts over the limit and continues")
CALLED = {"normal": 0, "compaction": 0}


class LoopLLM:
    conf = {"agent.context_tokens": 1200, "agent.compact_keep_tokens": 100}

    def __init__(self, summary_replies):
        self.summary_replies = list(summary_replies)
        self.requests = []

    def chat(self, messages, tools=None, model=None):
        self.requests.append((messages, tools))
        if tools is None:
            CALLED["compaction"] += 1
            text = (self.summary_replies.pop(0) if self.summary_replies else SUMMARY)
            return Reply(text=text, tool_calls=[], finish_reason="stop")
        CALLED["normal"] += 1
        if CALLED["normal"] == 1:
            return Reply(text="", finish_reason="tool_calls", tool_calls=[
                ToolCall(id="big", name="big", arguments={}, raw_arguments="{}")])
        return Reply(text="", finish_reason="tool_calls", tool_calls=[
            ToolCall(id="fin", name="finish", arguments={"summary": "done"},
                     raw_arguments='{"summary":"done"}')])


tools = Tools()
tools.add("big", "returns a lot", {}, lambda a: "z" * 8000)
tools.add("finish", "finish", {"summary": {"type": "string"}},
          lambda a: '{"ok": true}', ["summary"])
llm = LoopLLM([SUMMARY])
res = loop_run(llm, tools, "sys", "task", finish_tool="finish",
               context_tokens=1200, compact_keep_tokens=100)
assert res.stopped == "done" and res.compactions == 1 and res.steps == 2, res
assert CALLED["compaction"] == 1 and CALLED["normal"] == 2, CALLED
compact_req = llm.requests[1][0]
assert llm.requests[1][1] is None
assert any(w in compact_req[1]["content"] for w in ("## Objective", "required"))
main_after = llm.requests[2][0]
assert main_after[0]["role"] == "system"
assert main_after[1]["content"].startswith("<conversation-checkpoint>"), main_after[1]
print("  compactions:", res.compactions, "steps:", res.steps)

print("T5 a reply that skips the template is nudged once")
CALLED["normal"] = 0
llm = LoopLLM(["I will summarize in prose only.", SUMMARY])
res = loop_run(llm, tools, "sys", "task", finish_tool="finish",
               context_tokens=1200, compact_keep_tokens=100)
assert res.stopped == "done" and res.compactions == 1, res
compaction_calls = [r for r in llm.requests if r[1] is None]
assert len(compaction_calls) == 2, len(compaction_calls)
nudge = compaction_calls[1][0]
assert any(m.get("role") == "user" and "did not fill in the required summary template"
           in m.get("content", "") for m in nudge), nudge
print("  nudged once; summary accepted")

print("T6 two template misses stop with an error instead of looping")
CALLED["normal"] = 0
llm = LoopLLM(["bad prose", "still bad"])
res = loop_run(llm, tools, "sys", "task", finish_tool="finish",
               context_tokens=1200, compact_keep_tokens=100)
assert res.stopped == "error" and "compaction failed" in res.error, res
assert len([r for r in llm.requests if r[1] is None]) == 2
print("  stopped:", res.error[:70])
print("\nOK")
