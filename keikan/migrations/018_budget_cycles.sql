-- 018_budget_cycles.sql
--
-- Dollar windows are now tumbling cycles anchored at the first call of a cycle:
-- the daily cycle starts at its first call and ends 24h later, so hitting the limit
-- holds only until that cycle's own end (never a fresh 24h from the limit hit or the
-- latest call). The current cycle's bounds live in budget_cycles so the gate, the
-- worker and the dashboard all agree on the same spend.

CREATE TABLE budget_cycles (
  window_key     TEXT PRIMARY KEY,
  cycle_start_ms INTEGER NOT NULL,
  cycle_end_ms   INTEGER NOT NULL,
  updated_at     INTEGER NOT NULL
) STRICT;

-- Holds written under the old rolling/latest-call semantics carry wrong reset
-- times; clear them. The gate immediately recomputes the correct cycle and hold.
DELETE FROM budget_holds;
