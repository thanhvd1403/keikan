"""Persistent token buckets.

GitHub's unauthenticated search API allows 10 requests per minute. A restart must not
reset the allowance, and a 403 must not turn into a retry storm, so the bucket lives in
SQLite next to everything else.

The refill uses wall clock deltas. If the server tells us to wait until a reset that is
in the future, `updated_at` is stored in the future: elapsed time is clamped at zero, so
the bucket stays empty until the reset actually passes.
"""

from __future__ import annotations

import sqlite3
import time


def take(conn: sqlite3.Connection, key: str, capacity: float,
         refill_per_second: float, cost: float = 1.0) -> tuple[bool, float]:
    """Spend `cost` from the bucket. Returns (allowed, tokens_left)."""
    now = int(time.time() * 1000)
    row = conn.execute("SELECT tokens, updated_at FROM rate_buckets WHERE key = ?",
                       (key,)).fetchone()
    if row is None:
        tokens, updated = float(capacity), now
    else:
        tokens, updated = float(row["tokens"]), float(row["updated_at"])

    elapsed = max(0.0, (now - updated) / 1000)
    tokens = min(float(capacity), tokens + elapsed * refill_per_second)

    if tokens >= cost:
        tokens -= cost
        allowed = True
    else:
        allowed = False

    conn.execute(
        "INSERT INTO rate_buckets (key, tokens, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET tokens = excluded.tokens, updated_at = excluded.updated_at",
        (key, tokens, now),
    )
    return allowed, tokens


def block_until(conn: sqlite3.Connection, key: str, reset_ms: int) -> None:
    """Drain the bucket until the server's reset time."""
    conn.execute(
        "INSERT INTO rate_buckets (key, tokens, updated_at) VALUES (?, 0, ?) "
        "ON CONFLICT(key) DO UPDATE SET tokens = 0, updated_at = excluded.updated_at",
        (key, int(max(reset_ms, time.time() * 1000))),
    )


def peek(conn: sqlite3.Connection, key: str, capacity: float,
         refill_per_second: float) -> float:
    row = conn.execute("SELECT tokens, updated_at FROM rate_buckets WHERE key = ?",
                       (key,)).fetchone()
    if row is None:
        return float(capacity)
    elapsed = max(0.0, (time.time() * 1000 - float(row["updated_at"])) / 1000)
    return min(float(capacity), float(row["tokens"]) + elapsed * refill_per_second)
