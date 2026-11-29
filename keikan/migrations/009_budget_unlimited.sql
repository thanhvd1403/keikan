-- 009_budget_unlimited.sql
--
-- The per-job token cap defaults to 0 now, meaning unlimited: the dollar windows
-- (llm.limit_*_usd) are the real spend control, and a token count was ending
-- sessions before the agent could finish reading a repository.
--
-- Rows still carrying the old default are reset rather than left at 40000, and
-- jobs already queued with that budget are opened up too. Anything the operator
-- changed by hand is left alone: updated_by is no longer 'defaults'/'demo'.

UPDATE config SET value = '0'
 WHERE key = 'triage.budget_per_target'
   AND value = '40000'
   AND COALESCE(updated_by, 'defaults') IN ('defaults', 'demo');

UPDATE jobs SET token_budget = 0 WHERE token_budget = 40000;
