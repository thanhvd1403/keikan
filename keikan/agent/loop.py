"""Tool-calling loop.

A deliberately small loop: one model, one conversation, optional background-task
messages, hard limits on steps and wall clock (0 or None = unlimited), and every
tool result fed back as text. No planner agent, no "reflection" step — the model
chooses its own tools and, where allowed, delegates to background subagents.

Failure is data: a tool that raises becomes an `error` tool result so the model can
recover, and a transport failure ends the session without touching the job state.

The background hook is modelled on OpenCode's subagent/task tool (anomalyco/opencode,
MIT): the parent keeps working while children run, and each child's completion arrives
as a new user-level message instead of a polled status call.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from . import compact as compaction

log = logging.getLogger("keikan.agent")

MAX_TOOL_CHARS = 64_000     # backstop above the OpenCode 50 KB tool output cap
MAX_FINISH_NUDGES = 2       # prose without tool calls gets asked to call `finish`


@dataclass
class ToolSpec:
    name: str
    description: str
    properties: dict
    required: list[str]
    fn: Callable[[dict], str]

    def openai(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": self.properties,
                    "required": self.required,
                    "additionalProperties": False,
                },
            },
        }


class Tools:
    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}

    def add(self, name: str, description: str, properties: dict,
            fn: Callable[[dict], str], required: list[str] | None = None) -> None:
        self._specs[name] = ToolSpec(name, description, properties, required or [], fn)

    def names(self) -> list[str]:
        return list(self._specs)

    def openai(self) -> list[dict]:
        return [spec.openai() for spec in self._specs.values()]

    def call(self, name: str, args: dict) -> str:
        spec = self._specs.get(name)
        if spec is None:
            return _error(f"unknown tool {name!r}; available: {', '.join(self._specs)}")
        try:
            result = spec.fn(args or {})
        except Exception as exc:  # noqa: BLE001 - the model gets to see the failure
            log.debug("tool %s failed", name, exc_info=True)
            return _error(f"{type(exc).__name__}: {exc}")
        if not isinstance(result, str):
            result = json.dumps(result, ensure_ascii=False, default=str)
        if len(result) > MAX_TOOL_CHARS:
            result = result[:MAX_TOOL_CHARS] + f"\n… truncated ({len(result)} chars)"
        return result


def _error(message: str) -> str:
    return json.dumps({"error": message})


@dataclass
class AgentResult:
    summary: str = ""
    steps: int = 0
    stopped: str = "done"      # done | max_steps | timeout | budget | error | no_finish | cancelled
    error: str = ""
    finished: bool = False
    tool_calls: int = 0
    compactions: int = 0
    finish_reason: str = ""
    log: list[str] = field(default_factory=list)


class ChatLike(Protocol):
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             model: str | None = None): ...


class BackgroundLike(Protocol):
    """A task manager that delivers child results as chat messages."""

    def drain(self) -> list[dict]: ...
    def active(self) -> bool: ...
    def wait(self, timeout: float = 1.0) -> bool: ...


def run(llm: ChatLike, tools: Tools, system: str, task: str, *,
        max_steps: int | None = None, max_seconds: float | None = None,
        finish_tool: str | None = "finish",
        on_step: Callable[[int, str], None] | None = None,
        should_stop: Callable[[], str | None] | None = None,
        background: BackgroundLike | None = None,
        context_tokens: int | None = None,
        compact_keep_tokens: int | None = None,
        ) -> AgentResult:
    """Run one conversation. ``0``/``None`` for a limit means unlimited.

    When ``background`` is present, completed child reports are drained into the
    conversation before every model call. If the model replies with text while
    children are still running, the loop waits for the next report and continues
    instead of ending the session with work in flight.
    """
    from ..llm import BudgetStop, LLMError
    from ..llm.wire import estimate_tokens

    conf = getattr(llm, "conf", None) or {}
    if context_tokens is None:
        try:
            context_tokens = int(conf.get("agent.context_tokens", 600_000) or 0)
        except (TypeError, ValueError):
            context_tokens = 600_000
    if compact_keep_tokens is None:
        try:
            compact_keep_tokens = int(conf.get("agent.compact_keep_tokens", 15_000) or 0)
        except (TypeError, ValueError):
            compact_keep_tokens = 15_000

    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": task},
    ]
    result = AgentResult()
    started = time.monotonic()
    schemas = tools.openai()
    step = 0
    nudges = 0

    while True:
        if max_seconds and time.monotonic() - started > max_seconds:
            result.stopped = "timeout"
            break
        if background is not None:
            for message in background.drain():
                messages.append(message)
        if should_stop is not None:
            try:
                reason = should_stop()
            except Exception:  # noqa: BLE001 - a broken predicate must not wedge the loop
                reason = None
            if reason:
                result.stopped = "cancelled"
                result.error = str(reason)
                break
        if max_steps and step >= max_steps:
            result.stopped = "max_steps"
            break

        if context_tokens and estimate_tokens(messages, schemas) > context_tokens:
            before = estimate_tokens(messages, schemas)
            try:
                messages, meta = compaction.compact(
                    llm, messages, context_tokens=context_tokens,
                    keep_tokens=compact_keep_tokens,
                )
            except BudgetStop as exc:
                result.stopped = "budget"
                result.error = str(exc)
                break
            except LLMError as exc:
                result.stopped = "error"
                result.error = f"compaction failed: {exc}"
                break
            except compaction.CompactionError as exc:
                result.stopped = "error"
                result.error = f"compaction failed: {exc}"
                break
            result.compactions += 1
            after = estimate_tokens(messages, schemas)
            log.info("context compacted: %s -> %s estimated tokens (%s)",
                     before, after, meta)
            if after > context_tokens:
                result.stopped = "error"
                result.error = (
                    f"compaction failed: still {after} estimated tokens "
                    f"(limit {context_tokens})"
                )
                break

        step += 1
        result.steps = step
        try:
            reply = llm.chat(messages, schemas)
        except BudgetStop as exc:
            result.stopped = "budget"
            result.error = str(exc)
            break
        except LLMError as exc:
            result.stopped = "error"
            result.error = str(exc)
            break
        if should_stop is not None:
            try:
                reason = should_stop()
            except Exception:  # noqa: BLE001
                reason = None
            if reason:
                result.stopped = "cancelled"
                result.error = str(reason)
                break

        result.finish_reason = getattr(reply, "finish_reason", "") or ""
        if not reply.tool_calls:
            if background is not None and background.active():
                # The model has nothing else to do until a child reports. Keep the
                # assistant turn, wait for the next completion, and continue.
                messages.append({"role": "assistant", "content": reply.text or ""})
                background.wait(timeout=1.0)
                continue
            if finish_tool and nudges < MAX_FINISH_NUDGES:
                # A prose-only answer is not a session end while a finish contract
                # exists: ask for the tool call instead of silently stopping as
                # no_finish. Bounded so a stubborn model still terminates.
                nudges += 1
                messages.append({"role": "assistant", "content": reply.text or ""})
                messages.append({
                    "role": "user",
                    "content": (f"You replied without calling the `{finish_tool}` tool. "
                                f"Call `{finish_tool}` now with a concise summary of "
                                "what you did and what remains."),
                })
                continue
            result.summary = reply.text.strip()
            result.stopped = "no_finish"
            log.warning("agent ended without finish (finish_reason=%s, text_chars=%d, "
                        "steps=%d, tool_calls=%d)",
                        result.finish_reason or "unknown", len(result.summary),
                        result.steps, result.tool_calls)
            break

        messages.append({
            "role": "assistant",
            "content": reply.text or "",
            "tool_calls": [
                {"id": call.id, "type": "function",
                 "function": {"name": call.name,
                              "arguments": call.raw_arguments or json.dumps(call.arguments)}}
                for call in reply.tool_calls
            ],
        })

        for call in reply.tool_calls:
            result.tool_calls += 1
            if call.arguments == {} and call.raw_arguments.strip() not in ("", "{}"):
                output = _error(call.bad_arguments("not valid JSON"))
            else:
                output = tools.call(call.name, call.arguments)
            result.log.append(f"{call.name}({_brief(call.arguments)}) -> {_brief(output)}")
            if on_step:
                try:
                    on_step(step, f"{call.name} {_brief(call.arguments, 80)}")
                except Exception:
                    pass
            messages.append({"role": "tool", "tool_call_id": call.id, "content": output})

            if finish_tool and call.name == finish_tool and not output.startswith('{"error"'):
                result.finished = True
                result.stopped = "done"
                try:
                    result.summary = str(call.arguments.get("summary") or result.summary)
                except Exception:
                    pass
                return result

    if result.stopped == "max_steps":
        log.info("agent hit max_steps=%s", max_steps)
    return result


def _brief(value, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")
