-- 016_budget_holds.sql
--
-- Remember when a dollar window was hit so the worker waits for that window to
-- reset instead of repeatedly claiming a parked job as old calls slowly roll off.
-- A hold is keyed by the window label from cfg.COST_WINDOWS; the stored limit
-- lets a config change clear a stale hold.

CREATE TABLE IF NOT EXISTS budget_holds (
  window_key TEXT PRIMARY KEY,
  limit_usd  REAL NOT NULL,
  until_ms   INTEGER NOT NULL,
  reason     TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  updated_at INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_budget_holds_until ON budget_holds(until_ms);
