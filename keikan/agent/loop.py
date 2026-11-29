"""Tool-calling loop.

A deliberately small loop: one model, one conversation, hard limits on steps and wall
clock, and every tool result fed back as text. No planner agent, no sub-agents, no
"reflection" step — on a 0.5 vCPU box the only scarce resource is tokens, and the
fastest way to waste them is a model talking to itself.

Failure is data: a tool that raises becomes an `error` tool result so the model can
recover, and a transport failure ends the session without touching the job state.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

log = logging.getLogger("keikan.agent")

MAX_TOOL_CHARS = 24_000     # one bad `read` must not eat the context window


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
    log: list[str] = field(default_factory=list)


class ChatLike(Protocol):
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             model: str | None = None): ...


def run(llm: ChatLike, tools: Tools, system: str, task: str, *,
        max_steps: int = 18, max_seconds: int = 600,
        finish_tool: str | None = "finish", on_step: Callable[[int, str], None] | None = None,
        should_stop: Callable[[], str | None] | None = None,
        ) -> AgentResult:
    from ..llm import BudgetStop, LLMError

    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": task},
    ]
    result = AgentResult()
    started = time.monotonic()
    schemas = tools.openai()

    for step in range(1, max_steps + 1):
        if time.monotonic() - started > max_seconds:
            result.stopped = "timeout"
            break
        if should_stop is not None:
            try:
                reason = should_stop()
            except Exception:  # noqa: BLE001 - a broken predicate must not wedge the loop
                reason = None
            if reason:
                result.stopped = "cancelled"
                result.error = str(reason)
                break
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

        if not reply.tool_calls:
            result.summary = reply.text.strip()
            result.stopped = "no_finish"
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
    else:
        result.stopped = "max_steps"

    if result.stopped == "max_steps":
        log.info("agent hit max_steps=%s", max_steps)
    return result


def _brief(value, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")
