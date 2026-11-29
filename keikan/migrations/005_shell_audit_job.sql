-- 005_shell_audit_job.sql
--
-- The Logs section is one timeline per target: scanner subprocesses, LLM calls, and
-- agent tool/shell use. shell_audit had no way to attribute a command to a target,
-- so an agent's shell tool calls could not appear there.
--
-- Nullable on purpose: commands run outside a job (maintenance, recon) stay unattributed.

ALTER TABLE shell_audit ADD COLUMN job_id INTEGER REFERENCES jobs(id);

CREATE INDEX idx_shell_job ON shell_audit(job_id) WHERE job_id IS NOT NULL;
