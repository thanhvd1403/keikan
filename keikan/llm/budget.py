"""What a conversation is allowed to spend.

The gate is checked *before* a request leaves the process and reconciled against
reported usage afterwards. A job that runs out of budget stops triaging; it never
stops scanning.

Dollar windows are tumbling cycles anchored at the first call of a cycle: the 5-hour
cycle starts when its first call is made and ends 5 hours later, the daily cycle
starts at the first call of its 24-hour cycle, and the weekly cycle starts at the
first call of its 7-day cycle. A cycle resets all at once when it ends; calls do not
slide the end forward and old calls do not make spend partially roll off while a
cycle is active. A cycle is never extended by hitting the limit: hitting it holds the
pipeline only until that cycle's own end. While spend is under a limit a call is
allowed even if only a few cents remain (and even if the call's estimated cost may
cross the limit); actual cost is recorded afterwards. The next call is refused once
the cycle's spend is at or over the limit, and a hold row records that cycle's end.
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


def _save_cycle(conn: sqlite3.Connection, label: str, start_ms: int, end_ms: int) -> None:
    now = int(time.time() * 1000)
    conn.execute(
        """
        INSERT INTO budget_cycles (window_key, cycle_start_ms, cycle_end_ms, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(window_key) DO UPDATE SET
          cycle_start_ms = excluded.cycle_start_ms,
          cycle_end_ms = excluded.cycle_end_ms,
          updated_at = excluded.updated_at
        """,
        (label, int(start_ms), int(end_ms), now),
    )


def _derive_cycle(conn: sqlite3.Connection, seconds: int) -> tuple[int | None, int | None]:
    """Replay calls into tumbling cycles; return the latest cycle's bounds."""
    rows = conn.execute(
        "SELECT created_at FROM llm_calls WHERE status != 'budget_stop' "
        "ORDER BY created_at, id"
    ).fetchall()
    start = end = None
    span = int(seconds) * 1000
    for row in rows:
        ts = int(row["created_at"] or 0) // 1000 * 1000
        if start is None or ts >= end:
            start = ts
            end = ts + span
    return start, end


def reset_window(conn: sqlite3.Connection, label: str,
                 now_ms: int | None = None, *, actor: str = "web") -> dict:
    """Start one dollar window's cycle fresh now and clear its hold.

    Only the chosen window moves; other windows keep their cycles and holds. The
    boundary is the exact reset time in milliseconds so calls recorded earlier in the
    same second stay out of the new cycle. Call history in ``llm_calls`` is kept for
    audit and old cycles remain represented by those rows.
    """
    windows = {name: int(seconds) for name, seconds, _key in cfg.COST_WINDOWS}
    if label not in windows:
        raise ValueError(
            f"unknown spend window {label!r}; expected one of {', '.join(windows)}")
    start = int(time.time() * 1000) if now_ms is None else int(now_ms)
    end = start + windows[label] * 1000
    from .. import db
    from ..events import log_event

    with db.tx(conn):
        _save_cycle(conn, label, start, end)
        conn.execute("DELETE FROM budget_holds WHERE window_key = ?", (label,))
        log_event(conn, "budget.reset", actor,
                  {"window_key": label, "cycle_start_ms": start, "cycle_end_ms": end})
    return {"label": label, "start_ms": start, "end_ms": end,
            "seconds": windows[label]}


def window_state(conn: sqlite3.Connection, label: str, seconds: int,
                 now_ms: int | None = None, *, persist: bool = True) -> dict:
    """State of one dollar window's current cycle.

    `active` is true while now is inside the cycle anchored at its first call.
    `spent` and `calls` are the sums for that cycle only; an expired cycle has
    zero spend until the next call starts a new cycle.
    """
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    row = conn.execute(
        "SELECT cycle_start_ms, cycle_end_ms FROM budget_cycles WHERE window_key = ?",
        (label,)).fetchone()
    start = int(row["cycle_start_ms"]) if row else None
    end = int(row["cycle_end_ms"]) if row else None
    if start is not None and end is not None:
        # Direct/legacy inserts after the stored cycle need a fresh replay.
        latest = conn.execute(
            "SELECT MAX(created_at) AS ts FROM llm_calls WHERE status != 'budget_stop'"
        ).fetchone()
        latest_ts = int(latest["ts"]) if latest and latest["ts"] is not None else None
        if latest_ts is not None and latest_ts >= end:
            start, end = _derive_cycle(conn, seconds)
            if start is not None and persist:
                _save_cycle(conn, label, start, end)
    else:
        start, end = _derive_cycle(conn, seconds)
        if start is not None and persist:
            _save_cycle(conn, label, start, end)
    base = {
        "label": label, "seconds": int(seconds), "active": False,
        "start_ms": start, "end_ms": end, "spent": 0.0, "calls": 0,
    }
    if start is None or end is None or now < start or now >= end:
        return base
    totals = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) AS spent, COUNT(*) AS calls "
        "FROM llm_calls WHERE status != 'budget_stop' "
        "AND created_at >= ? AND created_at < ?",
        (start, end),
    ).fetchone()
    base.update({
        "active": True,
        "spent": float(totals["spent"] or 0),
        "calls": int(totals["calls"] or 0),
    })
    return base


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
        """Spend in the active cycle for the window with this length (0 if idle)."""
        now = int(time.time() * 1000)
        for label, secs, _key in cfg.COST_WINDOWS:
            if int(secs) == int(seconds):
                return float(window_state(self.conn, label, secs, now)["spent"])
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS c FROM llm_calls "
            "WHERE status != 'budget_stop' AND created_at >= unixepoch()*1000 - ?",
            (int(seconds) * 1000,),
        ).fetchone()
        return float(row["c"] or 0)

    def _touch_cycles(self, now_ms: int) -> None:
        """Start a new cycle for every window whose previous cycle has ended."""
        for label, seconds, _key in cfg.COST_WINDOWS:
            state = window_state(self.conn, label, seconds, now_ms)
            if state["active"]:
                continue
            start = (int(now_ms) // 1000) * 1000
            _save_cycle(self.conn, label, start, start + int(seconds) * 1000)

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
            if not limit:
                if self._hold(label) is not None:
                    self._clear_hold(label)
                continue
            state = window_state(self.conn, label, seconds, now_ms)
            hold = self._hold(label)
            if not state["active"]:
                # The cycle ended (or has not started): the window is clear now.
                if hold is not None:
                    self._clear_hold(label)
                continue
            used = float(state["spent"])
            if used >= limit:
                until_ms = int(state["end_ms"])
                reason = (
                    f"{label} spend limit reached (${used:.2f} of ${limit:.2f})"
                )
                if (hold is None or int(hold["until_ms"]) != until_ms
                        or abs(float(hold["limit_usd"]) - float(limit)) > 1e-9):
                    self._set_hold(label, limit, until_ms, reason)
                blocked.append(
                    f"{label} spend limit reached (${used:.2f} of ${limit:.2f}); "
                    f"waiting for reset at {_reset_label(until_ms)}"
                )
            elif hold is not None:
                # A stale hold must never block a cycle whose spend is under limit.
                self._clear_hold(label)
            # Under the limit (or idle): do NOT reserve the estimated call cost. A call
            # is allowed while any budget remains, even if it crosses the limit; the
            # actual cost is recorded afterwards and the next call is blocked.
        if blocked:
            raise BudgetStop("; ".join(blocked))

    def record(self, usage: Usage, status: str, latency_ms: int,
               model: str | None = None) -> float:
        if status == "ok":
            self._touch_cycles(int(time.time() * 1000))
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
