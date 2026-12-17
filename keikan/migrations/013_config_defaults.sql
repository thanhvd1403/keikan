-- 013_config_defaults.sql
--
-- Operator-selected defaults that existing databases should pick up unless the
-- value was explicitly customised:
--   * recon every hour (was every 4 hours); scheduled recon still waits for an
--     empty queue.
--   * LLM request timeout 300s (was 120s): legitimate review/subagent calls often
--     take 2-5 minutes and were being cut off mid-completion.
--   * scanner timeout 1800s (was 900s): gitleaks was killed on large repositories.
-- The new scan.gitleaks_max_file_mb key is filled in by seed_defaults().

UPDATE config SET value = '300'
 WHERE key = 'llm.timeout_s'
   AND value = '120'
   AND COALESCE(updated_by, 'defaults') IN ('defaults', 'demo');

UPDATE config SET value = '60'
 WHERE key = 'recon.interval_minutes'
   AND value = '240'
   AND COALESCE(updated_by, 'defaults') IN ('defaults', 'demo');

UPDATE config SET value = '1800'
 WHERE key = 'scan.timeout_s'
   AND value = '900'
   AND COALESCE(updated_by, 'defaults') IN ('defaults', 'demo');
