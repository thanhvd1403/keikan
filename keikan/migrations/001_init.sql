-- 001_init.sql — keikan schema v1
-- Timestamps are unix epoch milliseconds. JSON columns are TEXT + CHECK(json_valid()).
-- Requires SQLite >= 3.38 (STRICT tables, unixepoch(), json_valid).

CREATE TABLE IF NOT EXISTS schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;

-- ---------------------------------------------------------------- targets
CREATE TABLE targets (
  id              INTEGER PRIMARY KEY,
  host            TEXT    NOT NULL,
  owner           TEXT    NOT NULL,
  repo            TEXT    NOT NULL,
  url             TEXT    NOT NULL,
  default_branch  TEXT,
  language        TEXT,
  size_kb         INTEGER,
  stars           INTEGER,
  pushed_at       INTEGER,
  license_spdx    TEXT,

  has_advisory    INTEGER NOT NULL DEFAULT 0,
  advisory_ids    TEXT,
  bounty_source   TEXT,
  bounty_max_usd  INTEGER,
  signal_json     TEXT,

  state           TEXT NOT NULL DEFAULT 'candidate'
                  CHECK (state IN ('candidate','queued','pinned','deferred','ignored','archived')),
  deferred_until  INTEGER,
  defer_reason    TEXT,

  score           REAL    NOT NULL DEFAULT 0,
  score_json      TEXT,
  first_seen      INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  last_seen       INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (host, owner, repo)
) STRICT;

CREATE INDEX idx_targets_state_score ON targets(state, score DESC);
CREATE INDEX idx_targets_deferred ON targets(deferred_until) WHERE state = 'deferred';

-- ---------------------------------------------------------------- jobs
-- commit_sha = '' means "not yet resolved"; the fetcher fills it in.
-- The UNIQUE constraint therefore also acts as "one pending job per target".
CREATE TABLE jobs (
  id              INTEGER PRIMARY KEY,
  target_id       INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
  commit_sha      TEXT    NOT NULL,
  state           TEXT    NOT NULL DEFAULT 'queued'
                  CHECK (state IN ('queued','claimed','fetching','scanning','triaging',
                                   'reporting','done','failed','deferred','cancelled')),

  priority        REAL    NOT NULL DEFAULT 0,
  pinned          INTEGER NOT NULL DEFAULT 0,

  lease_owner     TEXT,
  lease_expires_at INTEGER,
  attempts        INTEGER NOT NULL DEFAULT 0,
  next_attempt_at INTEGER,

  token_budget    INTEGER NOT NULL DEFAULT 0,
  tokens_used     INTEGER NOT NULL DEFAULT 0,

  created_at      INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  started_at      INTEGER,
  finished_at     INTEGER,
  last_error      TEXT,
  UNIQUE (target_id, commit_sha)
) STRICT;

CREATE INDEX idx_jobs_pick ON jobs(pinned DESC, priority DESC, created_at);
CREATE INDEX idx_jobs_state ON jobs(state);
CREATE INDEX idx_jobs_target ON jobs(target_id, id DESC);

-- ---------------------------------------------------------------- scan runs
CREATE TABLE scan_runs (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  tool         TEXT    NOT NULL,
  tool_version TEXT,
  argv_json    TEXT,
  exit_code    INTEGER,
  duration_ms  INTEGER,
  peak_rss_kb  INTEGER,
  stdout_path  TEXT,
  error        TEXT,
  started_at   INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  finished_at  INTEGER
) STRICT;

CREATE INDEX idx_scan_runs_job ON scan_runs(job_id);

-- ---------------------------------------------------------------- findings
CREATE TABLE findings (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  scan_run_id  INTEGER REFERENCES scan_runs(id) ON DELETE SET NULL,
  tool         TEXT    NOT NULL,
  rule_id      TEXT    NOT NULL,
  capability   TEXT,
  severity     TEXT    NOT NULL DEFAULT 'unknown'
               CHECK (severity IN ('critical','high','medium','low','info','unknown')),
  path         TEXT    NOT NULL,
  line         INTEGER,
  col          INTEGER,
  snippet      TEXT,
  message      TEXT,
  fingerprint  TEXT    NOT NULL,
  triage_state TEXT    NOT NULL DEFAULT 'pending'
               CHECK (triage_state IN ('pending','reachable','unreachable','uncertain','duplicate')),
  created_at   INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (job_id, fingerprint)
) STRICT;

CREATE INDEX idx_findings_job ON findings(job_id, triage_state);
CREATE INDEX idx_findings_open ON findings(capability, severity);
CREATE INDEX idx_findings_triage ON findings(triage_state, severity);

CREATE TABLE triage_verdicts (
  id         INTEGER PRIMARY KEY,
  finding_id INTEGER NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
  stage      INTEGER NOT NULL,
  model      TEXT NOT NULL,
  verdict    TEXT NOT NULL CHECK (verdict IN ('reachable','unreachable','uncertain')),
  confidence REAL,
  reason     TEXT,
  evidence   TEXT,
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;

CREATE INDEX idx_triage_finding ON triage_verdicts(finding_id, id DESC);

-- ---------------------------------------------------------------- token accounting
CREATE TABLE llm_calls (
  id            INTEGER PRIMARY KEY,
  job_id        INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
  purpose       TEXT NOT NULL,
  model         TEXT NOT NULL,
  tokens_in     INTEGER NOT NULL DEFAULT 0,
  tokens_out    INTEGER NOT NULL DEFAULT 0,
  tokens_cached INTEGER NOT NULL DEFAULT 0,
  cost_usd      REAL    NOT NULL DEFAULT 0,
  latency_ms    INTEGER,
  status        TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok','error','budget_stop')),
  created_at    INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;

CREATE INDEX idx_llm_calls_job ON llm_calls(job_id);
CREATE INDEX idx_llm_calls_time ON llm_calls(created_at);

CREATE VIEW v_token_totals AS
  SELECT date(created_at/1000, 'unixepoch') AS day,
         purpose,
         model,
         COUNT(*)        AS calls,
         SUM(tokens_in)  AS tokens_in,
         SUM(tokens_out) AS tokens_out,
         SUM(cost_usd)   AS cost_usd
  FROM llm_calls
  GROUP BY 1, 2, 3;

-- ---------------------------------------------------------------- control plane
CREATE TABLE commands (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL,
  payload    TEXT NOT NULL CHECK (json_valid(payload)),
  state      TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new','taken','done','failed')),
  created_by TEXT,
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  taken_at   INTEGER,
  result     TEXT
) STRICT;

CREATE INDEX idx_commands_new ON commands(state, created_at);

CREATE TABLE config (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL CHECK (json_valid(value)),
  updated_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  updated_by TEXT
) STRICT;

CREATE TABLE extensions (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL CHECK (kind IN ('skill','tool','mcp')),
  name       TEXT NOT NULL,
  spec       TEXT NOT NULL CHECK (json_valid(spec)),
  enabled    INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (kind, name)
) STRICT;

-- ---------------------------------------------------------------- recon
CREATE TABLE recon_runs (
  id          INTEGER PRIMARY KEY,
  source      TEXT NOT NULL,
  started_at  INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  finished_at INTEGER,
  found       INTEGER NOT NULL DEFAULT 0,
  added       INTEGER NOT NULL DEFAULT 0,
  error       TEXT
) STRICT;

CREATE TABLE rate_buckets (
  key        TEXT PRIMARY KEY,
  tokens     REAL NOT NULL,
  updated_at INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;

-- ---------------------------------------------------------------- notifications
CREATE TABLE notifications (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL,
  dedupe_key TEXT NOT NULL UNIQUE,
  payload    TEXT NOT NULL CHECK (json_valid(payload)),
  state      TEXT NOT NULL DEFAULT 'pending'
             CHECK (state IN ('pending','sent','failed','dropped')),
  attempts   INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  sent_at    INTEGER
) STRICT;

CREATE INDEX idx_notifications_pending ON notifications(state) WHERE state = 'pending';

-- ---------------------------------------------------------------- observability
CREATE TABLE events (
  id     INTEGER PRIMARY KEY,
  ts     INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  level  TEXT NOT NULL DEFAULT 'info' CHECK (level IN ('debug','info','warn','error')),
  kind   TEXT NOT NULL,
  job_id INTEGER,
  actor  TEXT,
  data   TEXT CHECK (data IS NULL OR json_valid(data))
) STRICT;

CREATE INDEX idx_events_ts ON events(ts DESC);

CREATE TABLE shell_audit (
  id          INTEGER PRIMARY KEY,
  ts          INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  argv        TEXT NOT NULL,
  cwd         TEXT,
  net_policy  TEXT NOT NULL,
  exit_code   INTEGER,
  duration_ms INTEGER,
  truncated   INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE INDEX idx_shell_ts ON shell_audit(ts DESC);

CREATE TABLE repo_cache (
  key       TEXT PRIMARY KEY,
  path      TEXT NOT NULL,
  bytes     INTEGER NOT NULL,
  sha256    TEXT,
  last_used INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;
