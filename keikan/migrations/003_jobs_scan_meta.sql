-- 003_jobs_scan_meta.sql
--
-- Scan metadata belongs to the job, not the target: a rescan of the same repo on a
-- different branch is a different unit of work, and "untouched" must look different
-- from "scanned last week".
--
-- paused_at is deliberately NOT a new state value. The state machine already has
-- enough states; whether the operator wants the worker to touch this job right now
-- is an orthogonal flag, exactly like targets.deferred_at.
--
--   target.deferred_at  = archived: do not schedule this repo at all
--   job.paused_at       = paused:   stop (or hold) this particular run

ALTER TABLE jobs ADD COLUMN branch TEXT;
ALTER TABLE jobs ADD COLUMN committed_at INTEGER;
ALTER TABLE jobs ADD COLUMN paused_at INTEGER;

CREATE INDEX idx_jobs_paused ON jobs(paused_at) WHERE paused_at IS NOT NULL;
