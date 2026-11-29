-- 002_queue_lanes.sql
--
-- Splits the overloaded `state` column into three orthogonal things:
--   state     lifecycle only:  active | ignored | archived
--   lane      which board:     user | agent
--   deferred  a flag (timestamp), not a timer: deferred items stay candidates
--
-- `position` is the explicit order inside a lane, because the operator can reorder.
-- SQLite cannot ALTER a CHECK constraint, so this rebuilds the table.

PRAGMA foreign_keys = OFF;

CREATE TABLE targets_v2 (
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

  state           TEXT NOT NULL DEFAULT 'active'
                  CHECK (state IN ('active','ignored','archived')),
  lane            TEXT NOT NULL DEFAULT 'agent'
                  CHECK (lane IN ('agent','user')),
  position        INTEGER NOT NULL DEFAULT 0,
  deferred_at     INTEGER,                          -- NULL = will be scanned

  score           REAL    NOT NULL DEFAULT 0,
  score_json      TEXT,
  first_seen      INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  last_seen       INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (host, owner, repo)
) STRICT;

INSERT INTO targets_v2 (
  id, host, owner, repo, url, default_branch, language, size_kb, stars, pushed_at,
  license_spdx, has_advisory, advisory_ids, bounty_source, bounty_max_usd, signal_json,
  state, lane, position, deferred_at, score, score_json, first_seen, last_seen
)
SELECT
  id, host, owner, repo, url, default_branch, language, size_kb, stars, pushed_at,
  license_spdx, has_advisory, advisory_ids, bounty_source, bounty_max_usd, signal_json,
  CASE state WHEN 'ignored' THEN 'ignored' WHEN 'archived' THEN 'archived' ELSE 'active' END,
  CASE WHEN state = 'pinned' THEN 'user' ELSE 'agent' END,
  0,
  CASE WHEN state = 'deferred' THEN COALESCE(deferred_until, unixepoch()*1000) ELSE NULL END,
  score, score_json, first_seen, last_seen
FROM targets
ORDER BY score DESC, id;

-- Initial order per lane: score descending, deferred items last.
CREATE TEMP TABLE _pos AS
SELECT id,
       row_number() OVER (
         PARTITION BY lane
         ORDER BY (deferred_at IS NOT NULL), score DESC, id
       ) - 1 AS pos
FROM targets_v2;
UPDATE targets_v2 SET position = (SELECT pos FROM _pos WHERE _pos.id = targets_v2.id);
DROP TABLE _pos;

DROP TABLE targets;
ALTER TABLE targets_v2 RENAME TO targets;

CREATE INDEX idx_targets_lane ON targets(lane, position)
  WHERE state = 'active' AND deferred_at IS NULL;
CREATE INDEX idx_targets_deferred ON targets(deferred_at)
  WHERE deferred_at IS NOT NULL;
CREATE INDEX idx_targets_state ON targets(state);
CREATE INDEX idx_targets_score ON targets(score DESC) WHERE state = 'active';

PRAGMA foreign_keys = ON;
