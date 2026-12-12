"""Wire shapes for an OpenAI-compatible /chat/completions endpoint.

No HTTP here: dataclasses, the OpenCode Go session identity, and the two parsers that
normalise token classes and tool calls. Keeping them separate from the client is what
lets the budget be tested without a server.
"""

from __future__ import annotations

import json
import secrets
import urllib.parse
from dataclasses import dataclass, field

from .. import __version__

USER_AGENT = f"keikan/{__version__}"
SESSION_HEADERS = ("x-opencode-session", "x-opencode-session-id")


class LLMError(RuntimeError):
    """Transport or protocol failure. Callers degrade, they do not crash the queue."""


def opencode_host(base_url: str) -> bool:
    """Only opencode.ai wants the session header. Sending it elsewhere can trip CORS
    preflight or a strict header allowlist on another gateway."""
    host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    return host == "opencode.ai" or host.endswith(".opencode.ai")


def new_session_id() -> str:
    """`ses_` + 26 chars, the shape OpenCode itself uses."""
    return "ses_" + secrets.token_hex(13)


@dataclass
class Usage:
    tokens_in: int = 0            # uncached input
    tokens_out: int = 0
    tokens_cached: int = 0        # cache read
    tokens_cached_write: int = 0
    cost_usd: float | None = None  # None = the provider did not say; price it ourselves

    @property
    def total(self) -> int:
        return (self.tokens_in + self.tokens_out
                + self.tokens_cached + self.tokens_cached_write)

    @property
    def billable(self) -> int:
        """What counts against a per-job token budget.

        Cache *reads* are excluded: with prompt caching the same context is re-read on
        every step, and charging it again would end sessions early for no reason. Cache
        writes are new work, so they count.
        """
        return self.tokens_in + self.tokens_out + self.tokens_cached_write


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    raw_arguments: str = ""

    def bad_arguments(self, problem: str) -> str:
        return f"tool {self.name}: could not parse arguments ({problem}); raw: {self.raw_arguments[:400]}"


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str = ""
    message: dict = field(default_factory=dict)   # exactly what goes back into history


def wire_model(conf: dict, model: str) -> str:
    """`opencode-go/deepseek-v4.1-flash` -> `deepseek-v4.1-flash` on the wire."""
    for provider in conf.get("llm.providers") or []:
        prefix = f"{provider}/"
        if model.startswith(prefix):
            return model[len(prefix):]
    return model


def estimate_tokens(messages: list[dict], tools: list[dict] | None) -> int:
    """Rough prompt size. Deliberately pessimistic: 3.2 chars per token, not 4."""
    chars = 0
    for m in messages:
        chars += len(str(m.get("content") or ""))
        if m.get("tool_calls"):
            chars += len(json.dumps(m["tool_calls"]))
    if tools:
        chars += len(json.dumps(tools))
    return int(chars / 3.2) + 256


def parse_usage(data: dict) -> Usage:
    """Normalise the token classes and the reported cost.

    OpenCode Go is the reference shape: `usage.opencode.tokens.input` excludes
    cache reads and writes, and `opencode.list_cost` is the price at list rates
    (the thing a dollar budget should track, even when a subscription pays).

    Everything else falls back to the OpenAI/Anthropic/DeepSeek spellings, and a
    plain `prompt_tokens` is assumed to *include* cache reads, which is what the
    OpenAI-compatible APIs do.
    """
    u = data.get("usage") or {}
    op = u.get("opencode") or {}
    toks = op.get("tokens") or {}
    details = u.get("prompt_tokens_details") or {}

    def num(*values) -> int:
        for value in values:
            if isinstance(value, (int, float)) and value:
                return int(value)
        return 0

    cache_read = num(toks.get("cache_read"), details.get("cached_tokens"),
                     u.get("cache_read_input_tokens"), u.get("prompt_cache_hit_tokens"))
    cache_write = (num(toks.get("cache_write_5m")) + num(toks.get("cache_write_1h"))
                   or num(details.get("cache_write_tokens"),
                          u.get("cache_creation_input_tokens")))
    out = num(u.get("completion_tokens"), toks.get("output"))

    if toks:
        # explicit split: input is already uncached
        tokens_in = num(toks.get("input"))
    else:
        prompt = num(u.get("prompt_tokens"))
        tokens_in = max(0, prompt - cache_read - cache_write)

    cost = op.get("list_cost")
    if cost is None:
        cost = u.get("cost")
    try:
        cost = float(cost) if cost is not None else None
    except (TypeError, ValueError):
        cost = None

    return Usage(tokens_in=tokens_in, tokens_out=out, tokens_cached=cache_read,
                 tokens_cached_write=cache_write, cost_usd=cost)


def parse_reply(data: dict) -> Reply:
    choices = data.get("choices") or []
    if not choices:
        raise LLMError(f"no choices in response: {str(data)[:300]}")
    choice = choices[0]
    msg = choice.get("message") or {}
    calls: list[ToolCall] = []
    for i, raw in enumerate(msg.get("tool_calls") or []):
        fn = raw.get("function") or {}
        text = fn.get("arguments") or "{}"
        if isinstance(text, dict):
            args, raw_text = text, json.dumps(text)
        else:
            raw_text = str(text)
            try:
                args = json.loads(raw_text) if raw_text.strip() else {}
            except json.JSONDecodeError:
                args = None  # type: ignore[assignment]
        if not isinstance(args, dict):
            # Keep the call so the loop can tell the model what it broke, instead
            # of silently dropping a step and burning the budget again.
            args = {}
            calls.append(ToolCall(id=raw.get("id") or f"call_{i}", name=fn.get("name") or "",
                                  arguments={}, raw_arguments=raw_text))
            continue
        calls.append(ToolCall(id=raw.get("id") or f"call_{i}",
                              name=fn.get("name") or "", arguments=args,
                              raw_arguments=raw_text))

    text_out = msg.get("content") or ""
    if isinstance(text_out, list):  # some gateways return content parts
        text_out = "".join(p.get("text", "") for p in text_out if isinstance(p, dict))

    return Reply(
        text=str(text_out),
        tool_calls=calls,
        finish_reason=choice.get("finish_reason") or "",
        message=msg,
    )
