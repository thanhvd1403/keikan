"""What a conversation is allowed to spend.

The gate is checked *before* a request leaves the process and reconciled against
reported usage afterwards. A job that runs out of budget stops triaging; it never
stops scanning.

Dollar windows are rolling. While spend is under a limit the call is allowed even
if only a few cents remain (and even if the call's estimated cost may cross the
limit); the cost is recorded afterwards. Once a limit is reached, a hold row is
written until the window has fully rolled clear (latest call + window length), so
the worker waits for the reset instead of re-claiming the job every time old calls
age off by a few cents. The next call is then rebuilt from the persisted session.
"""

from __future__ import annotations

import sqlite3
import time

from .. import config as cfg
from .wire import Usage, wire_model


class BudgetStop(RuntimeError):
    """No tokens left for this job, or the dollar window is spent."""


def _reset_label(until_ms: int) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(until_ms / 1000))
    except (OverflowError, OSError, ValueError):
        return str(until_ms)


class Budget:
    """Token and dollar limits for one conversation."""

    def __init__(self, conn: sqlite3.Connection, conf: dict, purpose: str,
                 job_id: int | None, model: str, max_output_tokens: int):
        self.conn = conn
        self.conf = conf
        self.purpose = purpose
        self.job_id = job_id
        self.model = model
        self.max_output_tokens = max_output_tokens

    def remaining(self) -> tuple[int, int]:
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

    def _latest_call_ms(self, seconds: int) -> int | None:
        row = self.conn.execute(
            "SELECT MAX(created_at) AS last FROM llm_calls "
            "WHERE created_at >= unixepoch()*1000 - ?",
            (seconds * 1000,),
        ).fetchone()
        return int(row["last"]) if row and row["last"] is not None else None

    def _hold(self, label: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM budget_holds WHERE window_key = ?", (label,)).fetchone()

    def _set_hold(self, label: str, limit: float, until_ms: int, reason: str) -> None:
        now = int(time.time() * 1000)
        self.conn.execute(
            """
            INSERT INTO budget_holds (window_key, limit_usd, until_ms, reason,
                                      created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(window_key) DO UPDATE SET
              limit_usd = excluded.limit_usd,
              until_ms = excluded.until_ms,
              reason = excluded.reason,
              updated_at = excluded.updated_at
            """,
            (label, float(limit), int(until_ms), reason[:500], now, now),
        )

    def _clear_hold(self, label: str) -> None:
        self.conn.execute("DELETE FROM budget_holds WHERE window_key = ?", (label,))

    def _reset_ms(self, seconds: int, now_ms: int) -> int:
        """When the window is completely clear of the calls that filled it."""
        latest = self._latest_call_ms(seconds)
        if latest is None:
            return now_ms
        # created_at is floored to a SQLite second and spent() uses `>=`, so go one
        # whole second past latest + window to guarantee the latest call is outside.
        return max(now_ms, (latest // 1000 + seconds + 1) * 1000)

    def price_for(self, model: str | None = None) -> dict:
        """Per-1M rates for this model, falling back to the `*` row."""
        rows = self.conf.get("llm.pricing") or []
        if not isinstance(rows, list):
            return {}
        name = wire_model(self.conf, model or self.model)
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

    def check(self, estimate: int) -> None:
        budget, remaining = self.remaining()
        if budget and estimate > remaining:
            raise BudgetStop(f"token budget: need ~{estimate}, {remaining} left of {budget}")

        now_ms = int(time.time() * 1000)
        blocked: list[str] = []
        for label, seconds, limit in self.windows():
            used = self.spent(seconds)
            hold = self._hold(label)
            if not limit:
                if hold is not None:
                    self._clear_hold(label)
                continue
            if hold is not None:
                until_ms = int(hold["until_ms"])
                limit_changed = abs(float(hold["limit_usd"]) - float(limit)) > 1e-9
                # A config change or a cleared ledger makes the old hold stale.
                if limit_changed or until_ms <= now_ms or used <= 0:
                    self._clear_hold(label)
                    hold = None
            if hold is not None:
                until_ms = int(hold["until_ms"])
                blocked.append(
                    f"{label} spend limit reached (${used:.2f} of ${limit:.2f}); "
                    f"waiting for reset at {_reset_label(until_ms)}"
                )
                continue
            if used >= limit:
                # Let the call that consumed the last cents run; the *next* call
                # records this hold and waits until the window has rolled clear.
                until_ms = self._reset_ms(seconds, now_ms)
                self._set_hold(
                    label, limit, until_ms,
                    f"{label} spend limit reached (${used:.2f} of ${limit:.2f})",
                )
                blocked.append(
                    f"{label} spend limit reached (${used:.2f} of ${limit:.2f}); "
                    f"waiting for reset at {_reset_label(until_ms)}"
                )
            # Under the limit: do NOT reserve the estimated call cost. A call is
            # allowed while any budget remains, even if it crosses the limit; the
            # actual cost is recorded afterwards and the next call is blocked.
        if blocked:
            raise BudgetStop("; ".join(blocked))

    def record(self, usage: Usage, status: str, latency_ms: int,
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
