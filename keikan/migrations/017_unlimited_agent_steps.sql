-- 017_unlimited_agent_steps.sql
--
-- The only intended brake on an agent is dollar spend over rolling windows. Older
-- default rows still carry finite step/time caps (recon had 14 steps) which would
-- end a session before the job could finish reading the repository. Reset only rows
-- still owned by the old defaults; an explicit operator value is left untouched.

UPDATE config SET value = '0'
 WHERE key IN ('agent.max_steps', 'agent.max_seconds', 'recon.max_steps')
   AND value != '0'
   AND COALESCE(updated_by, 'defaults') IN ('defaults', 'demo');
