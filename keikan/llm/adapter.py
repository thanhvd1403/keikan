"""LLM access, one file, no SDK.

Why not an SDK: the vendor SDKs pull in pydantic plus a telemetry stack for the four
fields we actually use (`messages`, `tools`, `tool_calls`, `usage`). On a 500 MB box
that trade is indefensible, and the wire format is stable.

What matters here is not the HTTP call, it is the **budget gate**. Every call is
checked against the job's remaining token budget and the daily spend ceiling *before*
it leaves the process, and reconciled against the real usage afterwards. A job that
runs out of budget stops triaging; it never stops scanning.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from .. import __version__, config as cfg

log = logging.getLogger("keikan.llm")

# OpenCode Go asks every client to identify itself by name instead of looking like a
# bare HTTP library, and to carry one stable id per conversation so requests for that
# conversation keep landing on the same upstream with a warm prompt cache.
USER_AGENT = f"keikan/{__version__}"
SESSION_HEADERS = ("x-opencode-session", "x-opencode-session-id")


def opencode_host(base_url: str) -> bool:
    """Only opencode.ai wants the session header. Sending it elsewhere can trip CORS
    preflight or a strict header allowlist on another gateway."""
    host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    return host == "opencode.ai" or host.endswith(".opencode.ai")


def new_session_id() -> str:
    """`ses_` + 26 chars, the shape OpenCode itself uses."""
    return "ses_" + secrets.token_hex(13)


class LLMError(RuntimeError):
    """Transport or protocol failure. Callers degrade, they do not crash the queue."""


class BudgetStop(RuntimeError):
    """No tokens left for this job, or the daily ceiling is spent."""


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


def _estimate_tokens(messages: list[dict], tools: list[dict] | None) -> int:
    """Rough prompt size. Deliberately pessimistic: 3.2 chars per token, not 4."""
    chars = 0
    for m in messages:
        chars += len(str(m.get("content") or ""))
        if m.get("tool_calls"):
            chars += len(json.dumps(m["tool_calls"]))
    if tools:
        chars += len(json.dumps(tools))
    return int(chars / 3.2) + 256


class LLM:
    """One conversation against an OpenAI-compatible /chat/completions endpoint."""

    def __init__(self, conn: sqlite3.Connection, purpose: str, job_id: int | None = None,
                 model: str | None = None):
        self.conn = conn
        self.purpose = purpose
        self.job_id = job_id
        self.conf = cfg.load(conn)
        self.base_url = str(self.conf.get("llm.base_url") or "").rstrip("/")
        self.api_key = self._env_key()
        self.model = self._wire_model(model or self.conf.get("llm.model") or "")
        self.timeout_s = float(self.conf.get("llm.timeout_s") or 120)
        self.max_output_tokens = int(self.conf.get("llm.max_output_tokens") or 2048)
        # One LLM instance is one conversation, so this id is stable for every request
        # the triage session or recon pass makes.
        self.session_id = new_session_id()
        self.send_session = opencode_host(self.base_url)
        self._client: Any = None

    # ------------------------------------------------------------ setup
    def _env_key(self) -> str:
        names = self.conf.get("llm.api_key_env") or "OPENCODE_API_KEY"
        if isinstance(names, str):
            names = [names]
        for name in names:
            value = os.environ.get(str(name), "")
            if value:
                return value
        return ""
    def _wire_model(self, model: str) -> str:
        """`opencode-go/deepseek-v4.1-flash` -> `deepseek-v4.1-flash` on the wire."""
        for provider in self.conf.get("llm.providers") or []:
            prefix = f"{provider}/"
            if model.startswith(prefix):
                return model[len(prefix):]
        return model

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model and
                    self.conf.get("llm.enabled", True))

    def why_unavailable(self) -> str:
        if not self.conf.get("llm.enabled", True):
            return "llm.enabled is false"
        if not self.base_url:
            return "llm.base_url is not set"
        if not self.api_key:
            return f"no API key in {self.conf.get('llm.api_key_env')}"
        if not self.model:
            return "llm.model is not set"
        return ""

    def _http(self):
        if self._client is None:
            import httpx

            headers = {
                "authorization": f"Bearer {self.api_key}",
                "content-type": "application/json",
                "user-agent": USER_AGENT,
            }
            if self.send_session:
                for name in SESSION_HEADERS:
                    headers[name] = self.session_id
            self._client = httpx.Client(
                timeout=httpx.Timeout(self.timeout_s, connect=15.0),
                headers=headers,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # ------------------------------------------------------------ budget
    def _remaining(self) -> tuple[int, int]:
        if not self.job_id:
            return (0, 0)
        row = self.conn.execute(
            "SELECT token_budget, tokens_used FROM jobs WHERE id = ?", (self.job_id,)
        ).fetchone()
        if row is None:
            return (0, 0)
        budget = int(row["token_budget"] or 0)
        used = int(row["tokens_used"] or 0)
        return (budget, max(0, budget - used) if budget else 0)

    def windows(self) -> list[tuple[str, int, float]]:
        """(label, seconds, limit_usd). 0 means the window is not enforced."""
        return [(label, seconds, float(self.conf.get(key) or 0))
                for label, seconds, key in cfg.COST_WINDOWS]

    def spent(self, seconds: int) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS c FROM llm_calls "
            "WHERE created_at >= unixepoch()*1000 - ?",
            (seconds * 1000,),
        ).fetchone()
        return float(row["c"] or 0)

    def price_for(self, model: str | None = None) -> dict:
        """Per-1M rates for this model, falling back to the `*` row."""
        rows = self.conf.get("llm.pricing") or []
        if not isinstance(rows, list):
            return {}
        name = self._wire_model(model or self.model)
        fallback: dict = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("model") == name:
                return row
            if row.get("model") == "*":
                fallback = row
        return fallback

    def cost_of(self, usage: Usage, model: str | None = None) -> float:
        if usage.cost_usd is not None:
            return float(usage.cost_usd)
        rate = self.price_for(model)
        per_m = 1_000_000
        return (
            usage.tokens_in * float(rate.get("in") or 0)
            + usage.tokens_out * float(rate.get("out") or 0)
            + usage.tokens_cached * float(rate.get("cache_read") or 0)
            + usage.tokens_cached_write * float(rate.get("cache_write") or 0)
        ) / per_m

    def _check_budget(self, estimate: int) -> None:
        budget, remaining = self._remaining()
        if budget and estimate > remaining:
            raise BudgetStop(f"token budget: need ~{estimate}, {remaining} left of {budget}")

        # Reserve this call's estimated cost before making it, so a limit is never
        # crossed by one whole request.
        est = self.cost_of(Usage(tokens_in=estimate,
                                 tokens_out=self.max_output_tokens))
        for label, seconds, limit in self.windows():
            if not limit:
                continue
            used = self.spent(seconds)
            if used >= limit:
                raise BudgetStop(f"{label} spend limit reached (${used:.2f} of ${limit:.2f})")
            if used + est > limit:
                raise BudgetStop(
                    f"{label} spend limit: ${used:.2f} used of ${limit:.2f}, "
                    f"this call is ~${est:.2f}")

    def _record(self, usage: Usage, status: str, latency_ms: int,
                model: str | None = None) -> float:
        cost = self.cost_of(usage, model)
        self.conn.execute(
            """
            INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out,
                                   tokens_cached, tokens_cached_write, cost_usd,
                                   latency_ms, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (self.job_id, self.purpose, model or self.model, usage.tokens_in,
             usage.tokens_out, usage.tokens_cached, usage.tokens_cached_write,
             cost, latency_ms, status),
        )
        if self.job_id:
            self.conn.execute(
                "UPDATE jobs SET tokens_used = tokens_used + ? WHERE id = ?",
                (usage.billable, self.job_id),
            )
        return cost

    # ------------------------------------------------------------ call
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             model: str | None = None) -> Reply:
        if not self.configured:
            raise LLMError(self.why_unavailable() or "llm not configured")

        use_model = self._wire_model(model) if model else self.model
        estimate = _estimate_tokens(messages, tools)
        try:
            self._check_budget(estimate + self.max_output_tokens)
        except BudgetStop:
            self._record(Usage(), "budget_stop", 0, use_model)
            raise

        payload: dict = {
            "model": use_model,
            "messages": messages,
            "max_tokens": self.max_output_tokens,
            "temperature": 0.2,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        started = time.monotonic()
        data = self._post(payload)
        latency = int((time.monotonic() - started) * 1000)

        usage = self._parse_usage(data)
        self._record(usage, "ok", latency, use_model)
        reply = self._parse_reply(data)
        reply.usage = usage
        return reply

    def _post(self, payload: dict, attempts: int = 3) -> dict:
        import httpx

        url = f"{self.base_url}/chat/completions"
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                resp = self._http().post(url, json=payload)
            except httpx.HTTPError as exc:
                last = exc
                if attempt == attempts:
                    break
                time.sleep(min(2 ** attempt, 10))
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                last = LLMError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                if attempt == attempts:
                    break
                retry_after = resp.headers.get("retry-after", "")
                delay = min(float(retry_after), 30) if retry_after.isdigit() else min(2 ** attempt, 20)
                log.warning("llm %s, retrying in %ss", resp.status_code, delay)
                time.sleep(delay)
                continue

            if resp.status_code >= 400:
                # Some OpenAI-compatible deployments renamed the output cap. Retry
                # once instead of failing a whole triage session over a field name.
                if (resp.status_code == 400 and "max_completion_tokens" in resp.text
                        and "max_tokens" in payload):
                    payload = {k: v for k, v in payload.items() if k != "max_tokens"}
                    payload["max_completion_tokens"] = self.max_output_tokens
                    continue
                raise LLMError(f"HTTP {resp.status_code}: {resp.text[:400]}")
            try:
                return resp.json()
            except ValueError as exc:
                raise LLMError(f"not JSON: {resp.text[:200]}") from exc

        self._record(Usage(), "error", 0)
        raise LLMError(f"request failed after {attempts} attempts: {last}")

    @staticmethod
    def _parse_usage(data: dict) -> Usage:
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

    @staticmethod
    def _parse_reply(data: dict) -> Reply:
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
