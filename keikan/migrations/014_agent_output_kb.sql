-- 014_agent_output_kb.sql
--
-- Match OpenCode's 50 KB tool output cap for existing databases unless the
-- operator customised agent.max_output_kb.

UPDATE config SET value = '50'
 WHERE key = 'agent.max_output_kb'
   AND value = '32'
   AND COALESCE(updated_by, 'defaults') IN ('defaults', 'demo');
