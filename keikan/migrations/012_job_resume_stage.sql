-- 012_job_resume_stage.sql
--
-- A budget-parked job hands the slot back without spending an attempt. Once the
-- deterministic fetch + scan has completed, remember the stage to resume at so the
-- next claim goes straight back to triage with the same pinned commit instead of
-- re-fetching, re-running ast-grep/gitleaks, or re-copying the sandbox rootfs.

ALTER TABLE jobs ADD COLUMN resume_stage TEXT;
