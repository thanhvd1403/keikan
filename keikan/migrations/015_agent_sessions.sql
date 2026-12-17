-- 015_agent_sessions.sql
--
-- Durable agent sessions, modelled on OpenCode's session/message history.
-- A session survives budget parks, pause/preempt and worker restarts: the agent
-- loop reloads the persisted messages and continues the exact next model call
-- instead of starting a fresh conversation. Child subagents are child sessions.
-- job_id is intentionally not a foreign key so logs remain readable after a
-- target/job is removed.

CREATE TABLE IF NOT EXISTS sessions (
  id                 TEXT PRIMARY KEY,
  job_id             INTEGER,
  parent_id          TEXT REFERENCES sessions(id) ON DELETE CASCADE,
  purpose            TEXT NOT NULL,
  agent              TEXT,
  title              TEXT NOT NULL DEFAULT '',
  model              TEXT,
  work_dir           TEXT,
  status             TEXT NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running','completed','budget','interrupted',
                                       'error','cancelled')),
  resume_count       INTEGER NOT NULL DEFAULT 0,
  metadata           TEXT CHECK (metadata IS NULL OR json_valid(metadata)),
  cost_usd           REAL NOT NULL DEFAULT 0,
  tokens_in          INTEGER NOT NULL DEFAULT 0,
  tokens_out         INTEGER NOT NULL DEFAULT 0,
  tokens_cached      INTEGER NOT NULL DEFAULT 0,
  tokens_cached_write INTEGER NOT NULL DEFAULT 0,
  last_error         TEXT,
  created_at         INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  updated_at         INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_sessions_job
  ON sessions(job_id, purpose, parent_id, status);
CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_id, id);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);

CREATE TABLE IF NOT EXISTS session_messages (
  id         INTEGER PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  seq        INTEGER NOT NULL,
  role       TEXT NOT NULL CHECK (role IN ('system','user','assistant','tool')),
  data       TEXT NOT NULL CHECK (json_valid(data)),
  meta       TEXT CHECK (meta IS NULL OR json_valid(meta)),
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (session_id, seq)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_session_messages_session
  ON session_messages(session_id, seq);
