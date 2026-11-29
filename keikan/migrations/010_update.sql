-- Self-update: one row, written by the web process and by the root update unit.
-- Kept out of `config` so the config page does not grow rows the operator cannot act on.
CREATE TABLE IF NOT EXISTS update_state (
  id            INTEGER PRIMARY KEY CHECK (id = 1),
  checked_at    INTEGER,             -- last successful/attempted check, ms
  local_sha     TEXT,                -- HEAD when last checked, 12 chars
  remote_sha    TEXT,                -- origin/<branch> when last checked, 12 chars
  behind        INTEGER NOT NULL DEFAULT 0,
  phase         TEXT,                -- NULL | requested | updating | failed
  detail        TEXT,
  error         TEXT,
  requested_at  INTEGER,
  requested_by  TEXT
);

INSERT OR IGNORE INTO update_state (id) VALUES (1);
