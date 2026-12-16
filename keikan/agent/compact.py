"""Context compaction for one agent session.

Adapted from OpenCode's session compaction (`packages/core/src/session/compaction.ts`
at tag v2.2.5, anomalyco/opencode, MIT; see THIRD_PARTY_NOTICES.md). When the
estimated prompt crosses the configured window, the older conversation is replaced
by a structured checkpoint summary plus the newest `keep` tokens of the conversation
kept verbatim as text.

Kept behaviours:
- One structured summary prompt with a template; a reply that skips the template is
  nudged once, then fails.
- A previous checkpoint is updated rather than rewritten from scratch.
- The newest messages within `keep` tokens (default 15k) stay beside the summary.
- If the conversation is too large for the summary request, old exchanges are
  shortened oldest-first in levels (tool outputs clipped, tool outputs removed,
  user text only, omitted) before anything is dropped.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from ..llm.wire import estimate_tokens

COMPACT_SYSTEM = (
    "You are a compaction agent. Your only job is to summarize the conversation "
    "into the structured checkpoint requested by the user. Do not continue the task "
    "and do not call tools."
)

SUMMARY_TEMPLATE = """You MUST use this format for your response (you may omit sections that aren't applicable). Do not include the <template> tags in your response.
<template>
## Objective
- [one or two brief sentences describing what the user is trying to accomplish]

## Requirements
- [constraints, preferences, requirements, and scope boundaries stated by the user, or "(none)"]

## Decisions
- [decisions already made and why, or "(none)"]

## Work State
Break the objective into smaller goals and report which are completed, which are being worked on, and which are blocked.
### Completed
- [goals that have been completed; otherwise "(none)"]

### Active
- [goals currently being worked on; otherwise "(none)"]

### Blocked
- [anything blocking progress, and why; otherwise "(none)"]

## Next Move
1. [ordered list of next actions, or "(none)"]

## Relevant Files
List the files and directories, other than the current working directory, that another agent would need to open to continue this work. Include at most 15, most important first. Do not list every file that was read or changed. Include paths outside the current working directory when relevant. If none, write "(none)".
- `[file or directory path]`: [brief reason it matters]

## Important Context
- [facts the next agent cannot continue without and cannot easily find on its own; or "(none)"]
</template>"""

SUMMARY_RULES = """Rules:
- Keep each section concise. Use terse, single-line bullets, not prose paragraphs or nested lists.
- Prefer short references over detailed restatement. It is fine to leave out information the next agent can recover from the code or the files listed above.
- Preserve exact file paths, symbols, commands, error strings, URLs, and identifiers.
- Carry forward only user questions or requests that remain unanswered or require further action. Do not repeat ones that newer history has answered or resolved. Preserve exact wording when carrying one forward.
- Preserve consequential workflow state, including whether changes are uncommitted, committed, pushed, under review, or merged.
- Do not mention the summary process or that context was compacted."""

NUDGE = (
    "The previous response did not fill in the required summary template. Do not call "
    "tools. Return the summary as text using the exact section headings from the template."
)

# Shortening levels for a transcript request, in the order they apply (OpenCode).
OUTPUTS_CLIPPED = 1
OUTPUTS_REMOVED = 2
USER_ONLY = 3
OMITTED = 4
TRANSCRIPT_LEVELS = (0, OUTPUTS_CLIPPED, OUTPUTS_REMOVED, USER_ONLY, OMITTED)
TRANSCRIPT_CLIP = 2000

HEADINGS = tuple(
    line.strip() for line in SUMMARY_TEMPLATE.splitlines()
    if line.strip().startswith("##")
)
CHECKPOINT_OPEN = "<conversation-checkpoint>"
CHECKPOINT_CLOSE = "</conversation-checkpoint>"
SUMMARY_OPEN = "<summary>"
SUMMARY_CLOSE = "</summary>"
RECENT_OPEN = "<recent-context>"
RECENT_CLOSE = "</recent-context>"


class CompactionError(RuntimeError):
    """The session could not be compacted into the configured window."""


@dataclass
class Checkpoint:
    summary: str
    recent: str = ""


def build_prompt(update: bool, legacy: bool = False) -> str:
    """The OpenCode summary prompt; update mode consolidates an existing checkpoint."""
    shared = [
        "Summarize only what the user and the assistant said and did. Leave out "
        "instructions and setup the assistant was given rather than told by the user: "
        "repository conventions, instruction files such as AGENTS.md, and environment "
        "details like this session's ID. The next agent receives current versions of "
        "all of these separately.",
        SUMMARY_TEMPLATE,
        SUMMARY_RULES,
        "Do not continue the task or call tools.",
        "Return only the structured summary in the requested format. Do not include a "
        "preamble, explanation, or other commentary.",
    ]
    if not update:
        return "\n\n".join([
            "You MUST summarize the conversation above into a structured summary "
            "that will be given to another agent to resume the work.",
            *shared,
        ])
    lines = [
        "Update the existing checkpoint in the conversation above into one consolidated summary.",
    ]
    if legacy:
        lines.append(
            "The existing checkpoint was written with an earlier format that recorded "
            "far more detail than this one asks for. Rewrite it at the level of detail "
            "described below rather than carrying its detail forward. Keep its "
            "requirements, decisions, and open questions; they came from earlier "
            "conversation with the user."
        )
    lines += [
        "Newer history always takes precedence over the existing checkpoint. Preserve "
        "previous information unless newer history clearly contradicts, supersedes, "
        "resolves, or makes it stale. If something is no longer relevant to continuing "
        "the work, you may remove it.",
        "Incorporate newer requirements, decisions, progress, and context. Reconcile "
        "Work State and Next Move: move completed work out of Active, remove resolved "
        "blockers and answered questions, and preserve unresolved or pending work.",
        "Return only the updated Markdown sections. Do not reproduce the "
        "`<conversation-checkpoint>`, `<summary>`, or `<recent-context>` wrapper tags "
        "from the previous checkpoint.",
        *shared,
    ]
    return "\n\n".join(lines)


def _tokens(text: str) -> int:
    """Rough token count; same 3.2 chars/token pessimism as wire.estimate_tokens."""
    return int(len(text) / 3.2) + 1 if text else 0


def _clip(value: str, limit: int = TRANSCRIPT_CLIP) -> str:
    if len(value) <= limit:
        return value
    half = limit // 2
    omitted = len(value) - limit
    return (
        f"{value[:half]}\n[… {omitted} characters omitted …]\n{value[-half:]}"
    )


def _content(message: dict) -> str:
    value = message.get("content")
    if value is None:
        return ""
    if isinstance(value, list):
        return "".join(
            str(part.get("text", "")) for part in value if isinstance(part, dict)
        )
    return str(value)


def _tool_call_line(call: dict, *, clip_input: bool = False) -> str:
    fn = call.get("function") if isinstance(call, dict) else None
    if not isinstance(fn, dict):
        return ""
    name = str(fn.get("name") or "tool")
    args = fn.get("arguments")
    if not isinstance(args, str):
        args = json.dumps(args, ensure_ascii=False, default=str)
    if clip_input:
        args = _clip(args)
    return f"[Assistant tool call]: {name}({args})"


def message_text(message: dict) -> str:
    """One message as transcript text, as OpenCode's recent-text serializer does.

    Used to select and keep the newest `keep` tokens beside the summary. Long tool
    output is shortened here so a single result cannot swallow the whole tail.
    """
    role = message.get("role")
    if role == "system":
        return ""
    if role == "user":
        text = _content(message)
        return f"[User]: {text}" if text else ""
    if role == "assistant":
        parts: list[str] = []
        text = _content(message)
        if text:
            parts.append(f"[Assistant]: {text}")
        for call in message.get("tool_calls") or []:
            line = _tool_call_line(call)
            if line:
                parts.append(line)
        return "\n".join(parts)
    if role == "tool":
        return f"[Tool result]: {_clip(_content(message))}"
    return ""


def flatten_message(message: dict, level: int) -> str:
    """One message at a shortening level (OpenCode's flattenMessage)."""
    role = message.get("role")
    if role == "system" or level >= OMITTED:
        return ""
    if level >= USER_ONLY and role != "user":
        return ""
    if role == "user":
        text = _content(message)
        if not text:
            return ""
        return f"[User]: {_clip(text) if level >= USER_ONLY else text}"
    if role == "assistant":
        parts: list[str] = []
        text = _content(message)
        if text:
            parts.append(f"[Assistant]: {text}")
        for call in message.get("tool_calls") or []:
            line = _tool_call_line(call, clip_input=level >= OUTPUTS_REMOVED)
            if line:
                parts.append(line)
        return "\n".join(parts)
    if role == "tool":
        if level >= OUTPUTS_REMOVED:
            return "[Tool result omitted]"
        output = _content(message)
        if level >= OUTPUTS_CLIPPED:
            output = _clip(output)
        return f"[Tool result]: {output}"
    return ""


def _is_user(message: dict) -> bool:
    return message.get("role") == "user"


def _is_checkpoint(message: dict) -> bool:
    return (
        _is_user(message)
        and _content(message).lstrip().startswith(CHECKPOINT_OPEN)
    )


def parse_checkpoint(message: dict) -> Checkpoint | None:
    if not _is_checkpoint(message):
        return None
    text = _content(message)
    summary = re.search(
        re.escape(SUMMARY_OPEN) + r"(.*?)" + re.escape(SUMMARY_CLOSE), text, re.S
    )
    recent = re.search(
        re.escape(RECENT_OPEN) + r"(.*?)" + re.escape(RECENT_CLOSE), text, re.S
    )
    if summary is None:
        return None
    return Checkpoint(
        summary=summary.group(1).strip(),
        recent=recent.group(1).strip() if recent else "",
    )


def _first_checkpoint(messages: list[dict]) -> tuple[int, Checkpoint] | None:
    for index, message in enumerate(messages):
        if message.get("role") == "system":
            continue
        parsed = parse_checkpoint(message)
        if parsed is not None:
            return index, parsed
        return None
    return None


def _entries(messages: list[dict]) -> tuple[list[dict], Checkpoint | None]:
    """Transcript entries for tail selection, with a previous checkpoint's recent text."""
    found = _first_checkpoint(messages)
    previous = found[1] if found else None
    entries: list[dict] = []
    start = 0
    if found:
        index, parsed = found
        if parsed.recent:
            entries.append({"role": "user", "text": f"[User]: {parsed.recent}",
                            "checkpoint": True})
        start = index + 1
    for message in messages[start:]:
        if message.get("role") == "system":
            continue
        text = message_text(message)
        if text:
            entries.append({"role": message.get("role"), "text": text})
    return entries, previous


def _oldest_to_drop(entries: list[dict], keep: int) -> int:
    total = 0
    start = len(entries)
    while start > 0:
        size = _tokens(entries[start - 1]["text"]) + 1
        if total + size > keep:
            break
        total += size
        start -= 1
    return start


def recent_tail(messages: list[dict], keep: int) -> str:
    """The newest entries within `keep` tokens, kept verbatim beside the summary.

    Mirrors OpenCode's recentStart: drop the oldest until the tail fits; if the whole
    conversation fits, keep only the latest exchange (unless a previous summary
    already kept recent text); if there is only one exchange, keep nothing new.
    """
    entries, previous = _entries(messages)
    if not entries or keep <= 0:
        return ""
    start = _oldest_to_drop(entries, keep)
    if start > 0:
        chosen = entries[start:]
    else:
        latest_input = max(
            (i for i, entry in enumerate(entries) if entry["role"] == "user"),
            default=-1,
        )
        if latest_input > 0:
            chosen = entries[latest_input:]
        elif previous is not None and previous.recent:
            chosen = entries
        else:
            chosen = []
    return "\n\n".join(entry["text"] for entry in chosen)


def _flatten_and_drop_oldest(messages: list[dict], room: int) -> str | None:
    """Serialize the conversation as text, shortening oldest exchanges first.

    Returns the transcript that fits `room` tokens, or None when even the shortest
    surviving form cannot fit.
    """
    groups: list[list[dict]] = []
    for message in messages:
        if message.get("role") == "system":
            continue
        if _is_user(message) or not groups:
            groups.append([message])
        else:
            groups[-1].append(message)
    exchanges: list[list[str]] = []
    for group in groups:
        renders = [
            "\n".join(line for line in (flatten_message(m, level) for m in group) if line)
            for level in TRANSCRIPT_LEVELS
        ]
        if renders[0]:
            exchanges.append(renders)
    if not exchanges:
        return None

    def note(omitted: int) -> str:
        if not omitted:
            return ""
        word = "exchange" if omitted == 1 else "exchanges"
        return f"[{omitted} older {word} omitted]\n\n"

    levels = [0] * len(exchanges)
    total = sum(_tokens(renders[0]) for renders in exchanges)
    newest = len(exchanges) - 1
    for level in TRANSCRIPT_LEVELS[1:]:
        for index in range(len(exchanges)):
            if total <= room:
                break
            if index == newest and not exchanges[index][level]:
                continue
            total += _tokens(exchanges[index][level]) - _tokens(
                exchanges[index][levels[index]]
            )
            levels[index] = level
    if total > room:
        return None
    omitted = sum(1 for i, level in enumerate(levels) if not exchanges[i][level])
    text = "\n\n".join(
        exchanges[i][levels[i]] for i in range(len(exchanges)) if exchanges[i][levels[i]]
    )
    result = note(omitted) + text
    if _tokens(result) > room:
        return None
    return result


def _filled(text: str) -> bool:
    return any(line.strip() in HEADINGS for line in str(text or "").splitlines())


def _checkpoint_text(summary: str, recent: str) -> str:
    parts = [
        CHECKPOINT_OPEN,
        f"{SUMMARY_OPEN}\n{summary.strip()}\n{SUMMARY_CLOSE}",
    ]
    if recent.strip():
        parts.append(f"{RECENT_OPEN}\n{recent.strip()}\n{RECENT_CLOSE}")
    parts.append(CHECKPOINT_CLOSE)
    return "\n".join(parts)


def compact(llm, messages: list[dict], *, context_tokens: int,
            keep_tokens: int = 15_000) -> tuple[list[dict], dict]:
    """Compact `messages` into a summary checkpoint plus the recent tail.

    Raises CompactionError if the summary request cannot be made to fit or the model
    will not produce the template even after one nudge. LLMError/BudgetStop from the
    summary call propagate so the caller handles them like any other model failure.
    """
    if context_tokens <= 0:
        return messages, {}
    found = _first_checkpoint(messages)
    previous = found[1] if found else None
    prompt = build_prompt(update=previous is not None)
    overhead = (
        _tokens(COMPACT_SYSTEM) + _tokens(prompt) + 256
    )
    room = context_tokens - overhead
    if room <= 0:
        raise CompactionError(
            f"context window {context_tokens} is smaller than the summary prompt"
        )
    transcript = _flatten_and_drop_oldest(messages, room)
    if transcript is None:
        raise CompactionError("conversation cannot be shortened to fit the summary request")

    request: list[dict] = [
        {"role": "system", "content": COMPACT_SYSTEM},
        {"role": "user", "content": f"{transcript}\n\n{prompt}"},
    ]
    reply = llm.chat(request, None)
    if not _filled(reply.text):
        request.append({"role": "assistant", "content": reply.text or ""})
        request.append({"role": "user", "content": NUDGE})
        reply = llm.chat(request, None)
        if not _filled(reply.text):
            raise CompactionError(
                "compaction summary did not match the required template"
            )

    summary = str(reply.text or "").strip()
    tail = recent_tail(messages, keep_tokens)
    system = [m for m in messages if m.get("role") == "system"]
    checkpoint = {"role": "user", "content": _checkpoint_text(summary, tail)}
    new_messages = system + [checkpoint]
    meta = {
        "summary_chars": len(summary),
        "tail_chars": len(tail),
        "update": previous is not None,
        "estimated_before": estimate_tokens(messages, None),
    }
    meta["estimated_after"] = estimate_tokens(new_messages, None)
    return new_messages, meta
