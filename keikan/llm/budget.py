"""What a conversation is allowed to spend.

The gate is checked *before* a request leaves the process and reconciled against the
reported usage afterwards. A job that runs out of budget stops triaging; it never
stops scanning.
"""

from __future__ import annotations

import sqlite3

from .. import config as cfg
from .wire import Usage, wire_model


class BudgetStop(RuntimeError):
    """No tokens left for this job, or the dollar window is spent."""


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
