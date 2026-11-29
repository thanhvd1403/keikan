-- 007_triage_report.sql
--
-- The finding page is the product: a verdict a human can check. That needs more than a
-- markdown blob and a float.
--
--   repro        JSON array of verification steps, rendered as an ordered list
--   scan_severity  what the scanner said, kept after the agent revises `severity`
--                  (so "scanner said high, agent judged critical" is visible)
--
-- `confidence` already exists. It is deliberately not mirrored into a "confident" flag:
-- the band is derived at render time, so the thresholds can change without a backfill.

ALTER TABLE findings ADD COLUMN repro TEXT;
ALTER TABLE findings ADD COLUMN scan_severity TEXT;

UPDATE findings SET scan_severity = severity WHERE scan_severity IS NULL;
