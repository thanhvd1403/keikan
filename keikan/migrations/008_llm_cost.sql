-- 008_llm_cost.sql
--
-- OpenCode Go reports four token classes and the dollar cost itself:
--
--   usage.opencode.tokens = {input, output, cache_read, cache_write_5m, cache_write_1h}
--   usage.opencode.list_cost = what the request cost at the model's price
--   usage.cost               = what was charged (0 while a Go allowance covers it)
--
-- We budget against list_cost: a $ limit has to mean something even when the
-- subscription is what actually pays.
--
-- `tokens_in` now means *uncached* input, so the cost formula is uniform:
--   cost = in*Pin + cache_read*Pread + cache_write*Pwrite + out*Pout
-- Older rows counted cache reads inside tokens_in; only new rows use this meaning.

ALTER TABLE llm_calls ADD COLUMN tokens_cached_write INTEGER NOT NULL DEFAULT 0;

DROP VIEW IF EXISTS v_token_totals;
CREATE VIEW v_token_totals AS
  SELECT date(created_at/1000, 'unixepoch') AS day,
         purpose,
         model,
         COUNT(*)                AS calls,
         SUM(tokens_in)          AS tokens_in,
         SUM(tokens_out)         AS tokens_out,
         SUM(tokens_cached)      AS tokens_cached,
         SUM(tokens_cached_write) AS tokens_cached_write,
         SUM(cost_usd)           AS cost_usd
  FROM llm_calls
  GROUP BY 1, 2, 3;
