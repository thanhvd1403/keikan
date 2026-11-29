-- 006_worker.sql
--
-- Everything the worker needs to record that the dashboard did not already have.
--
-- jobs.repo_dir / work_env are written *before* the work starts, so a crash mid-scan
-- leaves a breadcrumb. The worker sweeps both on boot; a scan that dies must not leak
-- 300 MB of rootfs into a 20 GB disk.

ALTER TABLE jobs ADD COLUMN agent_summary TEXT;
ALTER TABLE jobs ADD COLUMN repo_dir TEXT;
ALTER TABLE jobs ADD COLUMN work_env TEXT;
ALTER TABLE jobs ADD COLUMN stage_started_at INTEGER;

-- The finding detail page is the product: an agent verdict nobody can audit is noise.
ALTER TABLE findings ADD COLUMN detail TEXT;        -- markdown write-up from the agent
ALTER TABLE findings ADD COLUMN evidence TEXT;      -- JSON [{path,line,note}]
ALTER TABLE findings ADD COLUMN confidence REAL;
ALTER TABLE findings ADD COLUMN cwe TEXT;
ALTER TABLE findings ADD COLUMN confirmed_at INTEGER;

CREATE INDEX idx_findings_fp ON findings(fingerprint);

-- The tarball carries the commit time on every member, so cache hits must remember it
-- too: otherwise a rescan of a cached checkout loses the branch/date chip.
ALTER TABLE repo_cache ADD COLUMN committed_at INTEGER;

-- Liveness. The dashboard must be able to say "worker last seen 4s ago" instead of
-- guessing from a job that has not moved.
CREATE TABLE workers (
  id         TEXT PRIMARY KEY,                    -- 'worker@host:pid'
  hostname   TEXT NOT NULL,
  pid        INTEGER NOT NULL,
  version    TEXT NOT NULL,
  started_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  last_seen  INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  note       TEXT
) STRICT;

-- Recon is an agent now, so a run has a model, a token count and a summary of *why*
-- it added what it added. Without the summary the queue becomes unexplainable.
ALTER TABLE recon_runs ADD COLUMN model TEXT;
ALTER TABLE recon_runs ADD COLUMN tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE recon_runs ADD COLUMN summary TEXT;
