"""LLM access: one HTTP client, no SDK.

Why not an SDK: the vendor SDKs pull in pydantic plus a telemetry stack for the four
fields we actually use (`messages`, `tools`, `tool_calls`, `usage`). On a 500 MB box
that trade is indefensible, and the wire format is stable.

The three pieces are separate on purpose:

  wire.py     dataclasses, session identity, response parsing (no HTTP, no DB)
  budget.py   the token cap and the dollar windows, checked before every call
  adapter.py  this client: resolve the key/model, POST, then hand the result to the
              parsers and the budget

`status.py` asks the facade `_check_budget(0)` only to explain a block, and triage
asks `_remaining()`; both delegate to the budget object.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any

from .. import config as cfg
from .budget import Budget, BudgetStop
from .wire import (
    SESSION_HEADERS,
    USER_AGENT,
    LLMError,
    Reply,
    Usage,
    estimate_tokens,
    new_session_id,
    opencode_host,
    parse_reply,
    parse_usage,
    wire_model,
)

log = logging.getLogger("keikan.llm")


class LLM:
    """One conversation against an OpenAI-compatible /chat/completions endpoint."""

    def __init__(self, conn: sqlite3.Connection, purpose: str, job_id: int | None = None,
                 model: str | None = None, session_id: str | None = None):
        self.conn = conn
        self.purpose = purpose
        self.job_id = job_id
        self.conf = cfg.load(conn)
        self.base_url = str(self.conf.get("llm.base_url") or "").rstrip("/")
        self.api_key = self._env_key()
        self.model = self._wire_model(model or self.conf.get("llm.model") or "")
        self.timeout_s = float(self.conf.get("llm.timeout_s") or 120)
        self.max_output_tokens = max(0, int(self.conf.get("llm.max_output_tokens") or 0))
        # One LLM instance is one conversation, so this id is stable for every request
        # the session makes. Callers resuming a durable session pass its stored id so
        # provider routing and prompt caching keep the same affinity (OpenCode sends
        # the session id on every request for this reason).
        self.session_id = session_id or new_session_id()
        self.send_session = opencode_host(self.base_url)
        self.budget = Budget(conn, conf=self.conf, purpose=purpose, job_id=job_id,
                             model=self.model,
                             max_output_tokens=self.max_output_tokens)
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
        return wire_model(self.conf, model)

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

    # ------------------------------------------------------------ budget facade
    # Kept on the facade because callers already ask the conversation: status.py
    # checks `_check_budget(0)` to explain a block, triage reads `_remaining()`.
    def _remaining(self) -> tuple[int, int]:
        return self.budget.remaining()

    def windows(self) -> list[tuple[str, int, float]]:
        return self.budget.windows()

    def spent(self, seconds: int) -> float:
        return self.budget.spent(seconds)

    def price_for(self, model: str | None = None) -> dict:
        return self.budget.price_for(model)

    def cost_of(self, usage: Usage, model: str | None = None) -> float:
        return self.budget.cost_of(usage, model)

    def _check_budget(self, estimate: int) -> None:
        self.budget.check(estimate)

    # ------------------------------------------------------------ call
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             model: str | None = None) -> Reply:
        if not self.configured:
            raise LLMError(self.why_unavailable() or "llm not configured")

        use_model = self._wire_model(model) if model else self.model
        estimate = estimate_tokens(messages, tools)
        try:
            self.budget.check(estimate + self.max_output_tokens)
        except BudgetStop:
            self.budget.record(Usage(), "budget_stop", 0, use_model)
            raise

        payload: dict = {
            "model": use_model,
            "messages": messages,
            "temperature": 0.2,
        }
        if self.max_output_tokens > 0:
            payload["max_tokens"] = self.max_output_tokens
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        started = time.monotonic()
        data = self._post(payload)
        latency = int((time.monotonic() - started) * 1000)

        usage = parse_usage(data)
        self.budget.record(usage, "ok", latency, use_model)
        reply = parse_reply(data)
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

        self.budget.record(Usage(), "error", 0)
        raise LLMError(f"request failed after {attempts} attempts: {last}")
