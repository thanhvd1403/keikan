"""GitHub's public API, budgeted.

Unauthenticated search allows 10 requests per minute and 60 core requests per hour.
That is enough for a 4-hourly recon pass if — and only if — every call is deliberate.
The agent sees the remaining budget and is told to spend it on searches that narrow the
list, not on enumerating it.

No token is required for public reads. If `KEIKAN_GITHUB_TOKEN` is set the limits rise
and the same code path is used; the token never reaches a subprocess or a log line.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3

from .. import config as cfg
from . import buckets

log = logging.getLogger("keikan.github")

API = "https://api.github.com"
SEARCH_BUCKET = "github.search"
CORE_BUCKET = "github.core"


class RateLimited(RuntimeError):
    pass


def _token(conn: sqlite3.Connection) -> str:
    return os.environ.get(str(cfg.get(conn, "recon.github_token_env")
                              or "KEIKAN_GITHUB_TOKEN"), "")


def _limits(conn: sqlite3.Connection) -> tuple[float, float]:
    """(capacity, refill/sec) for search: 10/min anonymous, 30/min authenticated."""
    if _token(conn):
        return 30.0, 30.0 / 60.0
    return 10.0, 10.0 / 60.0


def remaining(conn: sqlite3.Connection) -> float:
    capacity, refill = _limits(conn)
    return buckets.peek(conn, SEARCH_BUCKET, capacity, refill)


def search(conn: sqlite3.Connection, query: str, per_page: int = 20) -> dict:
    capacity, refill = _limits(conn)
    allowed, left = buckets.take(conn, SEARCH_BUCKET, capacity, refill)
    if not allowed:
        raise RateLimited(f"github search budget exhausted; {left:.1f} tokens left")
    return _get(conn, "/search/repositories",
                {"q": query, "sort": "stars", "order": "desc",
                 "per_page": max(1, min(int(per_page or 20), 30))})


def repo(conn: sqlite3.Connection, full_name: str) -> dict:
    allowed, left = buckets.take(conn, CORE_BUCKET, 60.0, 60.0 / 3600.0)
    if not allowed:
        raise RateLimited(f"github core budget exhausted; {left:.1f} tokens left")
    return _get(conn, f"/repos/{full_name}", {})


def _get(conn: sqlite3.Connection, path: str, params: dict) -> dict:
    import httpx

    headers = {"accept": "application/vnd.github+json", "user-agent": "keikan/0.1",
               "x-github-api-version": "2022-11-28"}
    token = _token(conn)
    if token:
        headers["authorization"] = f"Bearer {token}"
    try:
        resp = httpx.get(API + path, params=params, headers=headers, timeout=30)
    except httpx.HTTPError as exc:
        raise RateLimited(f"github: {exc}") from exc

    if resp.status_code in (403, 429):
        reset = resp.headers.get("x-ratelimit-reset", "")
        if reset.isdigit():
            buckets.block_until(conn, SEARCH_BUCKET, int(reset) * 1000)
        raise RateLimited(f"github HTTP {resp.status_code}: {resp.text[:200]}")
    if resp.status_code == 404:
        raise RateLimited("github: not found")
    if resp.status_code >= 400:
        raise RateLimited(f"github HTTP {resp.status_code}: {resp.text[:200]}")

    limit = resp.headers.get("x-ratelimit-remaining", "")
    if limit.isdigit() and int(limit) <= 2:
        # Trust the server over our own arithmetic.
        log.info("github says %s requests remain", limit)

    try:
        return resp.json()
    except ValueError as exc:
        raise RateLimited("github: response was not JSON") from exc


def summarise(data: dict, limit: int = 20) -> list[dict]:
    """Trim the search payload to what a model needs to make a decision."""
    items = data.get("items") if isinstance(data, dict) else None
    out = []
    for item in (items or [])[:limit]:
        if not isinstance(item, dict):
            continue
        out.append({
            "repo": item.get("full_name"),
            "stars": item.get("stargazers_count"),
            "language": item.get("language"),
            "pushed_at": (item.get("pushed_at") or "")[:10],
            "size_kb": item.get("size"),
            "archived": bool(item.get("archived")),
            "description": (item.get("description") or "")[:200],
            "topics": (item.get("topics") or [])[:6],
            "license": ((item.get("license") or {}).get("spdx_id")),
        })
    return out


def shape_repo(item: dict) -> dict:
    if not isinstance(item, dict):
        return {}
    return {
        "repo": item.get("full_name"),
        "stars": item.get("stargazers_count"),
        "language": item.get("language"),
        "default_branch": item.get("default_branch"),
        "pushed_at": (item.get("pushed_at") or "")[:10],
        "size_kb": item.get("size"),
        "archived": bool(item.get("archived")),
        "description": (item.get("description") or "")[:300],
        "license": ((item.get("license") or {}).get("spdx_id")),
        "open_issues": item.get("open_issues_count"),
    }


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
