"""Minimal MCP client over Streamable HTTP.

We need two remote tools from Exa, not a framework. The whole protocol surface used
here is: `initialize` → `notifications/initialized` → `tools/list` / `tools/call`, with
responses that may arrive as JSON or as a single SSE event.

Anything unexpected raises `McpError`; recon treats a dead search provider as a missing
source, not as a reason to stop. That keeps the free-tier dependency honest: the queue
still refills from GitHub when Exa is down.
"""

from __future__ import annotations

import json
import logging
from typing import Any

log = logging.getLogger("keikan.mcp")

PROTOCOL = "2025-06-18"


class McpError(RuntimeError):
    pass


class McpClient:
    def __init__(self, url: str, name: str = "mcp", timeout: float = 45.0):
        import httpx

        self.url = url
        self.name = name
        self.session_id: str | None = None
        self._id = 0
        self._tools: list[dict] | None = None
        self._client = httpx.Client(timeout=timeout, follow_redirects=True,
                                    headers={"user-agent": "keikan/0.1"})

    # ------------------------------------------------------------ transport
    def _headers(self) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
            headers["mcp-protocol-version"] = PROTOCOL
        return headers

    def _post(self, payload: dict) -> dict | None:
        import httpx

        try:
            resp = self._client.post(self.url, headers=self._headers(), json=payload)
        except httpx.HTTPError as exc:
            raise McpError(f"{self.name}: {exc}") from exc
        if resp.headers.get("mcp-session-id"):
            self.session_id = resp.headers["mcp-session-id"]
        if resp.status_code == 202 or not resp.content:
            return None
        if resp.status_code >= 400:
            raise McpError(f"{self.name}: HTTP {resp.status_code} {resp.text[:300]}")
        return self._parse(resp, payload.get("id"))

    @staticmethod
    def _parse(resp, want_id: Any) -> dict:
        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            for block in resp.text.split("\n\n"):
                for line in block.splitlines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if want_id is None or data.get("id") == want_id:
                        return data
            raise McpError(f"{McpClient.__name__}: no event for id {want_id}")
        try:
            return resp.json()
        except ValueError as exc:
            raise McpError(f"not JSON: {resp.text[:200]}") from exc

    def _rpc(self, method: str, params: dict | None = None, *, notify: bool = False) -> dict:
        self._id += 1
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            payload["id"] = self._id
        data = self._post(payload)
        if data is None:
            return {}
        if "error" in data:
            raise McpError(f"{self.name}: {data['error']}")
        return data.get("result") or {}

    # ------------------------------------------------------------ protocol
    def initialize(self) -> dict:
        result = self._rpc("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "keikan", "version": "0.1"},
        })
        try:
            self._rpc("notifications/initialized", {}, notify=True)
        except McpError:
            pass  # optional notification; some servers 405 it
        return result

    def list_tools(self) -> list[dict]:
        if self._tools is None:
            self.initialize()
            self._tools = list(self._rpc("tools/list", {}).get("tools") or [])
        return self._tools

    def call(self, tool: str, arguments: dict) -> str:
        if self._tools is None:
            self.list_tools()
        result = self._rpc("tools/call", {"name": tool, "arguments": arguments})
        if result.get("isError"):
            raise McpError(f"{self.name}.{tool}: {_flatten(result)[:300]}")
        return _flatten(result)

    def close(self) -> None:
        try:
            if self.session_id:
                self._client.delete(self.url, headers=self._headers())
        except Exception:  # noqa: BLE001 - closing a dead session is not an error
            pass
        finally:
            self._client.close()


def _flatten(result: dict) -> str:
    parts = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
        elif isinstance(item, dict) and item.get("type") == "resource":
            res = item.get("resource") or {}
            parts.append(str(res.get("text") or res.get("uri") or ""))
    if not parts and result.get("structuredContent"):
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return "\n".join(parts).strip()
