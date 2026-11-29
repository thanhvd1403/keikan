-- 004_job_pause_reason.sql
--
-- Why a job is not running matters. Conflating these makes preemption permanent:
--
--   'user'     operator held it                      -> never scheduled
--   'global'   the top-bar panic switch              -> never scheduled until resumed
--   'archive'  its target was archived               -> never scheduled while archived
--   'preempt'  the scheduler parked it for a higher-priority job
--                                                   -> ELIGIBLE again as soon as the slot frees
--
-- Without the last one, "preempt the running job" silently kills that job's turn forever.

ALTER TABLE jobs ADD COLUMN paused_by TEXT;

-- Existing rows predate the column: treat them as deliberate operator holds.
UPDATE jobs SET paused_by = 'user' WHERE paused_at IS NOT NULL AND paused_by IS NULL;

CREATE INDEX idx_jobs_paused_by ON jobs(paused_by) WHERE paused_at IS NOT NULL;
