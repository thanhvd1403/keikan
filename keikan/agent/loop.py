"""Tool-calling loop.

A deliberately small loop: one model, one conversation, optional background-task
messages, hard limits on steps and wall clock (0 or None = unlimited), and every
tool result fed back as text. No planner agent, no "reflection" step — the model
chooses its own tools and, where allowed, delegates to background subagents.

Failure is data: a tool that raises becomes an `error` tool result so the model
can recover, and a transport failure ends the session without touching the job state.

Sessions can be persisted through ``SessionStore`` (OpenCode-style durable
session/message history): every system/user/assistant/tool message is written as
it is appended, compaction adds a checkpoint row, and a later call with the same
session id reloads the history and continues the exact next model call.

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
from .session import SessionStore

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
    session_id: str = ""
    log: list[str] = field(default_factory=list)


class ChatLike(Protocol):
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             model: str | None = None): ...


class BackgroundLike(Protocol):
    """A task manager that delivers child results as chat messages."""

    def drain(self) -> list[dict]: ...
    def active(self) -> bool: ...
    def wait(self, timeout: float = 1.0) -> bool: ...


def _is_budget_error(message: str | None) -> bool:
    text = str(message or "")
    return "spend limit" in text or "token budget" in text


def _session_status(result: AgentResult) -> str:
    if result.finished or result.stopped == "done":
        return "completed"
    if result.stopped == "budget":
        return "budget"
    if result.stopped == "cancelled":
        return "budget" if _is_budget_error(result.error) else "interrupted"
    return "error"


def _usage_meta(usage) -> dict | None:
    if usage is None:
        return None
    return {
        "tokens_in": int(getattr(usage, "tokens_in", 0) or 0),
        "tokens_out": int(getattr(usage, "tokens_out", 0) or 0),
        "tokens_cached": int(getattr(usage, "tokens_cached", 0) or 0),
        "tokens_cached_write": int(getattr(usage, "tokens_cached_write", 0) or 0),
        "cost_usd": float(getattr(usage, "cost_usd", 0) or 0),
    }


def run(llm: ChatLike, tools: Tools, system: str, task: str, *,
        max_steps: int | None = None, max_seconds: float | None = None,
        finish_tool: str | None = "finish",
        on_step: Callable[[int, str], None] | None = None,
        should_stop: Callable[[], str | None] | None = None,
        background: BackgroundLike | None = None,
        context_tokens: int | None = None,
        compact_keep_tokens: int | None = None,
        session_store: SessionStore | None = None,
        session_id: str | None = None,
        session_meta: dict | None = None,
        ) -> AgentResult:
    """Run one conversation. ``0``/``None`` for a limit means unlimited.

    When ``session_store`` is supplied the conversation is persisted: every
    message is appended before the next model call, and passing an existing
    ``session_id`` resumes the persisted history exactly where it stopped. When
    no limit is given at all, the loop only ends when the model calls ``finish``,
    a backing background task completes, or a stop/budget condition fires.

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

    result = AgentResult()
    messages: list[dict]

    if session_store is not None:
        meta = dict(session_meta or {})
        if session_id is None:
            rec = session_store.create(
                purpose=str(meta.get("purpose") or "agent"),
                agent=meta.get("agent"),
                title=str(meta.get("title") or ""),
                job_id=meta.get("job_id"),
                parent_id=meta.get("parent_id"),
                model=meta.get("model") or getattr(llm, "model", None),
                work_dir=meta.get("work_dir"),
                system=system, task=task, metadata=meta.get("metadata"),
            )
            session_id = rec.id
            messages = [{"role": "system", "content": system},
                        {"role": "user", "content": task}]
        else:
            rec = session_store.get(session_id)
            if rec is None:
                rec = session_store.create(
                    purpose=str(meta.get("purpose") or "agent"),
                    agent=meta.get("agent"),
                    title=str(meta.get("title") or ""),
                    job_id=meta.get("job_id"),
                    parent_id=meta.get("parent_id"),
                    model=meta.get("model") or getattr(llm, "model", None),
                    work_dir=meta.get("work_dir"),
                    system=system, task=task, metadata=meta.get("metadata"),
                    session_id=session_id,
                )
                messages = ([{"role": "system", "content": system}] if system else []) + [
                    {"role": "user", "content": task}]
            else:
                # Settle any tool call that was in flight if the process died.
                session_store.repair_interrupted_tools(session_id)
                messages = session_store.messages(session_id)
                if not messages:
                    if system:
                        session_store.append_message(
                            session_id, {"role": "system", "content": system})
                    if task:
                        session_store.append_message(
                            session_id, {"role": "user", "content": task})
                    messages = ([{"role": "system", "content": system}] if system else []) + [
                        {"role": "user", "content": task}]
                else:
                    log.info("session %s resumed (%s messages)", session_id, len(messages))
            session_store.mark_running(session_id)
        result.session_id = session_id
        if hasattr(llm, "session_id"):
            try:
                llm.session_id = session_id
            except Exception:  # noqa: BLE001 - fake/stub LLMs may not allow it
                pass
    else:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": task},
        ]

    def persist(message: dict, meta: dict | None = None) -> None:
        if session_store is not None and session_id:
            session_store.append_message(session_id, message, meta)

    started = time.monotonic()
    schemas = tools.openai()
    step = 0
    nudges = 0

    try:
        while True:
            if max_seconds and time.monotonic() - started > max_seconds:
                result.stopped = "timeout"
                break
            if background is not None:
                for message in background.drain():
                    messages.append(message)
                    persist(message, {"source": "background"})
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
                    compacted, meta = compaction.compact(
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
                messages = compacted
                result.compactions += 1
                after = estimate_tokens(messages, schemas)
                log.info("context compacted: %s -> %s estimated tokens (%s)",
                         before, after, meta)
                if session_store is not None and session_id and messages:
                    checkpoint = messages[-1]
                    if (checkpoint.get("role") == "user"
                            and str(checkpoint.get("content") or "").lstrip().startswith(
                                compaction.CHECKPOINT_OPEN)):
                        cm = dict(meta)
                        cm["compaction"] = True
                        persist(checkpoint, cm)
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
            if session_store is not None and session_id:
                session_store.record_usage(session_id, getattr(reply, "usage", None))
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
            reply_meta = {"finish_reason": result.finish_reason}
            usage_meta = _usage_meta(getattr(reply, "usage", None))
            if usage_meta:
                reply_meta["usage"] = usage_meta
            if not reply.tool_calls:
                if background is not None and background.active():
                    # The model has nothing else to do until a child reports. Keep the
                    # assistant turn, wait for the next completion, and continue.
                    assistant = {"role": "assistant", "content": reply.text or ""}
                    messages.append(assistant)
                    persist(assistant, reply_meta)
                    background.wait(timeout=1.0)
                    continue
                if finish_tool and nudges < MAX_FINISH_NUDGES:
                    # A prose-only answer is not a session end while a finish contract
                    # exists: ask for the tool call instead of silently stopping as
                    # no_finish. Bounded so a stubborn model still terminates.
                    nudges += 1
                    assistant = {"role": "assistant", "content": reply.text or ""}
                    messages.append(assistant)
                    persist(assistant, reply_meta)
                    nudge = {
                        "role": "user",
                        "content": (f"You replied without calling the `{finish_tool}` tool. "
                                    f"Call `{finish_tool}` now with a concise summary of "
                                    "what you did and what remains."),
                    }
                    messages.append(nudge)
                    persist(nudge, {"source": "finish_nudge"})
                    continue
                result.summary = reply.text.strip()
                result.stopped = "no_finish"
                log.warning("agent ended without finish (finish_reason=%s, text_chars=%d, "
                            "steps=%d, tool_calls=%d)",
                            result.finish_reason or "unknown", len(result.summary),
                            result.steps, result.tool_calls)
                break

            assistant_message = {
                "role": "assistant",
                "content": reply.text or "",
                "tool_calls": [
                    {"id": call.id, "type": "function",
                     "function": {"name": call.name,
                                  "arguments": call.raw_arguments or json.dumps(call.arguments)}}
                    for call in reply.tool_calls
                ],
            }
            messages.append(assistant_message)
            persist(assistant_message, reply_meta)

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
                tool_message = {"role": "tool", "tool_call_id": call.id, "content": output}
                messages.append(tool_message)
                persist(tool_message, {"tool_call_id": call.id, "tool": call.name})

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
    finally:
        if background is not None and not result.finished and hasattr(background, "halt"):
            reason = result.error or result.stopped or "parent session interrupted"
            try:
                background.halt(reason)
            except Exception:  # noqa: BLE001
                pass
        if session_store is not None and session_id:
            try:
                if result.finished:
                    status = "completed"
                elif result.stopped == "done":
                    # An exception escaped before finish; keep it resumable.
                    status = "interrupted"
                else:
                    status = _session_status(result)
                meta = {
                    "last_stopped": result.stopped,
                    "last_steps": result.steps,
                    "last_tool_calls": result.tool_calls,
                    "last_finish_reason": result.finish_reason,
                    "last_summary": (result.summary or "")[:4000],
                }
                session_store.set_status(
                    session_id, status,
                    error=result.error if status in ("budget", "interrupted", "error") else None,
                    metadata=meta,
                )
            except Exception:  # noqa: BLE001 - never mask the agent result
                log.exception("could not persist final session status")


def _brief(value, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")
