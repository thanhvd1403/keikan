# keikan — design (draft v0.1)

Autonomous public-repo security scanner. Target box: 1 process pair, 0.5–2 vCPU, 500 MB RAM,
SQLite for all state. Optimised for "edit on the VM, restart in under a second".

> Status: draft. Schema and state machine are the parts to argue about now. Everything else is
> downstream of them.

---

## 1. Non-negotiable constraints

| Constraint | Consequence |
|---|---|
| 500 MB RAM total | one scan at a time; scanners are short-lived subprocesses; no Docker, no Redis, no Node build step |
| 0.5 vCPU | no parallelism beyond 2; no `multiprocessing`; asyncio only |
| 24/7 on a cheap box | every job has a lease + expiry so a reboot resumes cleanly; nothing important lives only in memory |
| Editable on the VM | interpreted, no build step, `systemctl restart` is the deploy |
| Findings are sensitive | no auto-submission, summaries only in push notifications, full detail stays on the box |
| Untrusted input | repos are **never executed**; static analysis only; every shell call is sandboxed |

## 2. Hard architectural rule

**The deterministic pipeline is the product. The LLM is an optional optimisation layer.**

Phase 1 must deliver value with zero tokens: fetch → ast-grep → gitleaks → osv-scanner → store →
dashboard. If the LLM is rate-limited, expensive, or wrong, scanning continues and you lose nothing
but triage precision. This also means a broken agent loop can never stall the queue.

Corollary: the agent does **not** decide what to scan next in a tight loop. It runs on a timer
(and on demand), writes to the queue, and exits. No 24/7 token burn for idling.

---

## 3. Process model

Two processes, one SQLite file, no message broker.

```
        browser ── HTTP ──► keikan-web ──┐
        phone   ◄── push ──┤             │  WAL, single writer per table-owner
                                        ├──► /var/lib/keikan/state.db
                                        │
                       keikan-worker ───┘
                             │
                    ┌────────┴─────────┐
                 bwrap+cgroup      httpx
                    │                 │
              ast-grep gitleaks   LLM API / GitHub / OSV
              osv-scanner syft
```

Why two processes: if the agent wedges on a bad LLM response, the dashboard still works and you can
cancel the job. Costs ~40 MB, buys the thing you need at 3 a.m.

Why SQLite instead of a queue: it is already the source of truth, it survives `kill -9`, and you can
inspect every state transition with the `sqlite3` CLI over SSH. Redis would add a second failure
mode and 20 MB for zero benefit at this scale.

Rules that keep it safe:

- `PRAGMA journal_mode=WAL; synchronous=NORMAL; busy_timeout=5000; foreign_keys=ON;`
- **One writer per table.** The worker owns `jobs`/`scan_runs`/`findings`; the web owns
  `commands`/`config`. The worker also writes `notifications` through the notifier
  helpers. Nothing else writes across owners.
- **One scheduler, one executor.** `queue.pump()` (called by the web process every 5 s) is
  the only thing that decides what runs. It claims the head of the queue with
  `lease_owner='pump'`. The worker **adopts** a `claimed` job by rewriting the owner, so
  there are never two schedulers disagreeing. If the web process is down, the worker
  calls the same `pump()` itself with its own owner — same transaction, same invariants.
- Every job has `lease_expires_at`. The pump recovers two shapes of abandonment: an
  expired lease owned by someone else, and a running state with no lease at all (a
  process killed between the state write and the lease write). No separate recovery path.
- Single instance enforced with a `flock` on `<db dir>/worker.lock`, held for the
  process lifetime. The kernel releases it when the worker dies, including on `kill -9`.

---

## 4. Module layout

```
/opt/keikan/
  pyproject.toml            # wheels only — nothing that compiles on the VM
  migrations/*.sql          # hand-rolled, applied in filename order
  keikan/
    __main__.py             # web | worker | recon | scan | doctor | init | health
    config.py               # defaults in code, overrides in the `config` table
    db.py                   # connection, PRAGMAs, migrations, transaction helper
    proc.py                 # bounded subprocess: timeout, kill tree, capped capture
    fsutil.py               # deletion that survives read-only trees
    status.py               # "is it working?" for the dashboard and `doctor`
    events.py               # the one writer for the events table
    overview.py             # headline counts, shared by the dashboard and recon
    settings.py             # /config rows + the validated write path
    extensions.py           # skill/tool/mcp rows and the enable switch
    notify.py               # outbox → Telegram / ntfy, summary only
    seed.py                 # demo data for the dashboard
    llm/
      adapter.py            # HTTP client + the chat() call; no SDK
      wire.py               # dataclasses, session id, usage/tool-call parsing
      budget.py             # token cap + dollar windows, checked before every call
    agent/
      loop.py               # tool-calling loop; unlimited limits, background message hook
      session.py            # durable OpenCode-style session + message store
      tools.py              # OpenCode-style read / grep / write / edit / bash + ast_grep + path contract
      subagents.py          # OpenCode-inspired background tasks + task/task_cancel tools
    queue/
      model.py              # vocabulary, eligibility and slot reads
      scheduler.py          # pump, preemption, leases, ensure_job
      commands.py           # play/pause/reorder/add, global pause, recon switch
    worker/
      runner.py             # the loop: heartbeat, update gate, scan, recon, sleep
      lease.py              # identity, lease, take/stage/owned/touch
      job.py                # one job: fetch → scan → triage → report, retries
      fetch.py              # ls-remote sha, tarball, safe extract, LRU cache
      scanners.py           # ast-grep (+ gitleaks) → Candidate → findings
      finding_tools.py      # save_finding rules + finish gate, shared by main and children
      triage.py             # stage 1: batched verification, finish gate, delegation
      review.py             # stage 2: unit reviewers, coverage ledger, cross-unit pass
      review_plan.py        # deterministic unit planner + per-job coverage ledger
    recon/
      agent.py              # the hourly pass when the queue is empty: queue snapshot → sources → add_target
      github.py             # unauth search/repo, rate buckets in SQLite
      mcp.py                # minimal Streamable-HTTP MCP client (Exa)
      buckets.py            # persistent token buckets
    sandbox/
      __init__.py           # public API re-exports
      base.py               # Env, SandboxError, the package logger
      backend.py            # capability probe, backend selection, describe
      lifecycle.py          # create/destroy/sweep job dirs, disk usage
      exec.py               # run_bash, run_scanner, sandboxed_repo
      rootfs.py             # per-job copy of the base tree (the disk-risk code)
      bwrap.py              # argv builders (pure, testable)
      local.py              # dev-only, refuses unless explicitly enabled
    rules/
      sgconfig.yml          # bundled stage-0 rule pack
      rules/*.yml
    web/
      app.py                # Starlette routes
      queries.py            # read models for the templates
      render.py             # Jinja filters
      templates/ static/
  ops/
    keikan-web.service
    keikan-worker.service
    mkrootfs.sh             # one-time debootstrap of the sandbox base tree
```

`keikan.worker.scanners.binary()` is the important seam: every scanner is a subprocess
with a declared version and a `parse()` that returns the same `Candidate` shape. Adding
osv-scanner or cppcheck is one branch in `run()`, no scheduler change. A missing binary
records a `scan_runs` error and is skipped; it never fails the job.

---

## 5. SQLite schema

Conventions: timestamps are **unix epoch milliseconds** (`INTEGER`); JSON in `TEXT` with
`CHECK(json_valid(...))`; enums as `TEXT` with `CHECK(x IN (...))`; `STRICT` tables. Requires
SQLite ≥ 3.38 (Debian 12 / Ubuntu 24.04 are fine).

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;

-- ---------------------------------------------------------------- targets
-- A repo we know about, whether or not it is in the active queue.
CREATE TABLE targets (
  id              INTEGER PRIMARY KEY,
  host            TEXT    NOT NULL,              -- canonical hostname: 'github.com' | 'gitlab.com'
  owner           TEXT    NOT NULL,
  repo            TEXT    NOT NULL,
  url             TEXT    NOT NULL,
  default_branch  TEXT,
  language        TEXT,
  size_kb         INTEGER,
  stars           INTEGER,
  pushed_at       INTEGER,
  license_spdx    TEXT,

  -- recon signals (why this target exists)
  has_advisory    INTEGER NOT NULL DEFAULT 0,     -- 0/1
  advisory_ids    TEXT,                           -- JSON array: GHSA-..., CVE-...
  bounty_source   TEXT,                           -- 'hackerone' | 'bugcrowd' | 'huntr' | NULL
  bounty_max_usd  INTEGER,
  bounty_detail   TEXT,                           -- programme/scope/reward notes from recon; NULL = no detail
  signal_json     TEXT,                           -- raw source payload, for auditing the score

  -- operator state. Four independent facts, not one enum:
  --   state     lifecycle: active | ignored | archived
  --   lane      which board: user | agent
  --   position  explicit order inside the lane (drag and drop)
  --   deferred_at  NULL = scannable; set = paused but still a candidate
  state           TEXT NOT NULL DEFAULT 'active'
                  CHECK (state IN ('active','ignored','archived')),
  lane            TEXT NOT NULL DEFAULT 'agent'
                  CHECK (lane IN ('agent','user')),
  position        INTEGER NOT NULL DEFAULT 0,
  deferred_at     INTEGER,

  -- derived (ordering signal for the agent; not displayed)
  score           REAL    NOT NULL DEFAULT 0,
  score_json      TEXT,
  first_seen      INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  last_seen       INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (host, owner, repo)
) STRICT;

CREATE INDEX idx_targets_lane ON targets(lane, position)
  WHERE state = 'active' AND deferred_at IS NULL;
CREATE INDEX idx_targets_deferred ON targets(deferred_at) WHERE deferred_at IS NOT NULL;
CREATE INDEX idx_targets_state ON targets(state);

### The queue model

Two boards, one table. `lane` picks the board, `position` picks the row, the operator owns both.

| Action | Effect |
|---|---|
| **play / bolt** | pause every other running job, move the target to the top of the prioritized lane, un-archive it, reuse/create its job as `queued`. One transaction |
| **pause** | set `jobs.paused_at`. The worker stops at the next state boundary, then the slot passes to the next prioritized target |
| pin | `lane = 'user'`, **bottom** of the prioritized queue. Does not start it, does not preempt, does not create a job |
| unpin | `lane = 'agent'`, bottom of the agent queue. Refused while the target holds the slot |
| archive | set `deferred_at` **and** hold its jobs. Still a candidate, rendered folded under "Deferred" |
| un-archive | clear `deferred_at` and the hold, then re-run the priority check |
| remove | `state = 'ignored'` — history and job rows kept |
| drag | rewrite `position = 0..n-1` for that lane, then re-run the priority check. If the **runner** is no longer the top row, it is held (`paused`) and the new top takes the slot |

### The one scan slot

One worker, one scan slot. The queue is the **work list**, not a list of pre-made jobs: `pump()`
takes the head target, creates a job for it if it has none, and claims it. Without that, a numbered
target that had never been scanned would wait forever.

A target is eligible when it is active, not archived, not held, not already running, and either has
a queued job, has never been scanned, or is past `queue.rescan_after_days`. A finished scan drops out
of eligibility until it is due again — otherwise the pump would rescan the head forever.

**The runner is always the top row.** Before claiming, the pump moves the target to the head of the
prioritized lane. Everything else follows from that single move:

| action | result |
|---|---|
| play on X | X jumps to the top and runs; the previous runner is pushed down to `#1` |
| pause the runner | it keeps its place, the next eligible target is lifted above it — so the paused item is `#1` and the old `#1` runs |
| drag the runner below the top | it is **held** (visible `paused`) and the new top runs. This is a stop, unlike play, which only parks the old runner with a `preempt` mark so it is eligible again when the slot frees |
| global pause | the pump stops claiming and every job is held; every row is numbered and nothing runs |

Preemption and handover are deliberately different promises. `play` means "this one now,
the other one later" — the parked job keeps a `preempt` mark and loses nothing but its
turn. Dragging the *running* row down means "I am done with this": the job gets an
operator hold, so it will not silently restart when its old position comes round again.

**Numbers are gapless across both lanes, excluding the runner (`▶`) and Finished.** A target whose
latest job is `done` and whose rescan window is not open yet leaves the boards for the collapsed
**Finished** list between the queue and Deferred. Its rows are compact: repo name, a `finished` tag,
the latest job's finding count (and true badge when non-zero), and one requeue button (the same
`play` action, moving it to the top of the prioritized queue with a fresh job). Once
`queue.rescan_after_days` opens, the target returns to its board for the normal rescan. A row that
cannot run right now says why instead of leaving a gap: `paused` or `finished`. A failed job does not
stay in the queue at all — exhausting its attempts parks the target in Deferred — so the only way to
have zero running tasks is the global switch.

The two boards stay continuous because the runner always lives in the prioritized lane; an agent item
that takes the slot is promoted there first, then repositioned.

Selection order is `(lane = 'user' first, then position)`. `jobs.priority` is the score snapshot taken
at enqueue time and is **not** a second ordering signal: two sources of truth for "what runs next" is
exactly how a board drifts out of sync with reality.

`lane` values stay `user` / `agent` in the schema; `user` renders as **Prioritized Queue**. Renaming
the enum would cost another table rebuild for a label.

**Play/pause and archive are different axes** and must not be collapsed into one button:

| | flag | answers | scope |
|---|---|---|---|
| play / pause | `jobs.paused_at` | may the worker touch *this run* right now? | one job |
| archive | `targets.deferred_at` | should this repo be scheduled at all? | whole target |

A paused job still shows its branch and commit date — it was started. An archived target does not
lose its job, so un-archiving resumes exactly where it was.

**Scan metadata** lives on the job (`branch`, `committed_at`), not the target, because the same repo
rescanned on a different branch is a different unit of work. The chip is shown only for the **run in
progress or held** (a non-terminal job), so on screen `branch/YYYY-MM-DD` always means "this is the
commit being worked on right now" — a completed scan shows nothing, which is why an item can have a
chip and still not be running. Plain sans text, no box, on the same line as the repo name.

### One button, two states

| state | icon | what the click promises |
|---|---|---|
| running right now | pause | hold this scan; the slot passes to the next target |
| everything else | play | move to the top of the prioritized queue and run now |

With exactly one scan slot, "rescan", "resume" and "start something new" are the same action, so
they get the same button — a separate "bolt" for untouched targets was implying a distinction that
does not exist. A held item keeps a `paused` badge; queued items carry no badge at all, because the
list order already says what runs next and the spinner is the button itself.

`defer` is deliberately not a timer. A timer answers "when", which is a scheduling question nobody
asked; a flag answers "may the worker touch this", which is the real question, and leaves the
operator in control of re-enabling it.

Reorder is sent as the **full ordered id list** for the lane and checked against the server's
current set, so a stale tab gets a 409 instead of silently dropping rows.

Layout invariant: every board/deferred/removed row renders **four grid cells** — leading
number/static slot, main, findings badges, actions. Rows that cannot be dragged emit the same static
slot instead of omitting the cell, otherwise every column shifts left (which is how the deferred
list broke on narrow screens). Finished rows are the one deliberately compact variant: main,
finding count, and its single requeue action, no drag slot or metadata.

-- ---------------------------------------------------------------- jobs
-- One (target, commit) unit of work. Idempotent: rescanning an unchanged commit is a no-op.
CREATE TABLE jobs (
  id              INTEGER PRIMARY KEY,
  target_id       INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
  commit_sha      TEXT    NOT NULL,
  state           TEXT    NOT NULL DEFAULT 'queued'
                  CHECK (state IN ('queued','claimed','fetching','scanning','triaging',
                                   'reporting','done','failed','deferred','cancelled')),

  priority        REAL    NOT NULL DEFAULT 0,     -- snapshot of target score at enqueue time
  pinned          INTEGER NOT NULL DEFAULT 0,     -- operator override beats priority

  lease_owner     TEXT,                           -- worker instance id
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

CREATE INDEX idx_jobs_pick ON jobs(pinned DESC, priority DESC, created_at)
  WHERE state IN ('queued','deferred');
CREATE INDEX idx_jobs_lease ON jobs(lease_expires_at) WHERE state NOT IN ('done','failed','cancelled');

-- ---------------------------------------------------------------- scan runs
CREATE TABLE scan_runs (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  tool         TEXT    NOT NULL,
  tool_version TEXT,
  argv_json    TEXT,
  exit_code    INTEGER,
  duration_ms  INTEGER,
  peak_rss_kb  INTEGER,                           -- measured, so the budget table stays honest
  stdout_path  TEXT,                              -- raw output kept out of the DB (disk is cheaper)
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
  capability   TEXT,                              -- 'rce' | 'sqli' | 'ssrf' | 'path-traversal' | ...
  severity     TEXT    NOT NULL DEFAULT 'unknown'
               CHECK (severity IN ('critical','high','medium','low','info','unknown')),
  path         TEXT    NOT NULL,
  line         INTEGER,
  col          INTEGER,
  snippet      TEXT,
  message      TEXT,
  -- stable across line drift: tool + rule + path + normalised snippet
  fingerprint  TEXT    NOT NULL,
  triage_state TEXT    NOT NULL DEFAULT 'pending'
               CHECK (triage_state IN ('pending','true','false','uncertain','duplicate')),
  created_at   INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (job_id, fingerprint)
) STRICT;

CREATE INDEX idx_findings_job ON findings(job_id, triage_state);
CREATE INDEX idx_findings_open ON findings(capability, severity) WHERE triage_state != 'false';

CREATE TABLE triage_verdicts (
  id         INTEGER PRIMARY KEY,
  finding_id INTEGER NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
  stage      INTEGER NOT NULL,                    -- 1 = verification, 2 = source review
  model      TEXT NOT NULL,
  verdict    TEXT NOT NULL CHECK (verdict IN ('true','false','uncertain','duplicate')),
  confidence REAL,
  reason     TEXT,
  evidence   TEXT,                                -- JSON: file:line refs the model cited
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;

-- ---------------------------------------------------------------- token accounting
CREATE TABLE llm_calls (
  id            INTEGER PRIMARY KEY,
  job_id        INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
  purpose       TEXT NOT NULL,                    -- 'triage' | 'review' | 'subagent' | 'recon' | 'gate'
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
-- "total tokens used" is a view, never a counter column (counters drift):
CREATE VIEW v_token_totals AS
  SELECT date(created_at/1000, 'unixepoch') AS day,
         purpose,
         model,
         SUM(tokens_in)  AS tokens_in,
         SUM(tokens_out) AS tokens_out,
         SUM(cost_usd)   AS cost_usd
  FROM llm_calls GROUP BY 1, 2, 3;

-- ---------------------------------------------------------------- durable agent sessions
-- One conversation per triage batch, review pass, recon pass or child subagent.
-- Messages are the exact OpenAI-compatible payloads, append-only; meta marks
-- finish/usage/compaction/interrupted tools. job_id is not a FK so logs survive
-- job deletion. Active context uses system messages + rows since the latest
-- meta.compaction checkpoint; the full history remains for `keikan sessions`.
CREATE TABLE sessions (
  id                 TEXT PRIMARY KEY,              -- ses_ + 26 chars
  job_id             INTEGER,
  parent_id          TEXT REFERENCES sessions(id) ON DELETE CASCADE,
  purpose            TEXT NOT NULL,                 -- triage | review | subagent | recon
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

CREATE TABLE session_messages (
  id         INTEGER PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  seq        INTEGER NOT NULL,
  role       TEXT NOT NULL CHECK (role IN ('system','user','assistant','tool')),
  data       TEXT NOT NULL CHECK (json_valid(data)),
  meta       TEXT CHECK (meta IS NULL OR json_valid(meta)),
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  UNIQUE (session_id, seq)
) STRICT;

-- ---------------------------------------------------------------- control plane
CREATE TABLE commands (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL,                       -- 'enqueue' | 'defer' | 'delete' | 'rescan' | 'notify'
  payload    TEXT NOT NULL CHECK (json_valid(payload)),
  state      TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new','taken','done','failed')),
  created_by TEXT,
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  taken_at   INTEGER,
  result     TEXT
) STRICT;

CREATE INDEX idx_commands_new ON commands(state, created_at) WHERE state = 'new';

CREATE TABLE config (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL CHECK (json_valid(value)),
  updated_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  updated_by TEXT
) STRICT;

-- skills / tools / MCP servers, managed from the dashboard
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
  id         INTEGER PRIMARY KEY,
  source     TEXT NOT NULL,
  started_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  finished_at INTEGER,
  found      INTEGER NOT NULL DEFAULT 0,
  added      INTEGER NOT NULL DEFAULT 0,
  error      TEXT
) STRICT;

-- token buckets for external APIs; survives restarts, so rate limits are respected across reboots
CREATE TABLE rate_buckets (
  key        TEXT PRIMARY KEY,                    -- 'github.search' | 'osv' | 'nvd'
  tokens     REAL NOT NULL,
  updated_at INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;

-- ---------------------------------------------------------------- notifications
CREATE TABLE notifications (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL,
  dedupe_key TEXT NOT NULL UNIQUE,                -- prevents spam on restart/retry
  payload    TEXT NOT NULL CHECK (json_valid(payload)),
  state      TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','sent','failed','dropped')),
  attempts   INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  sent_at    INTEGER
) STRICT;

-- ---------------------------------------------------------------- observability
CREATE TABLE events (                            -- append-only: dashboard feed + audit trail
  id      INTEGER PRIMARY KEY,
  ts      INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  level   TEXT NOT NULL DEFAULT 'info' CHECK (level IN ('debug','info','warn','error')),
  kind    TEXT NOT NULL,
  job_id  INTEGER,
  actor   TEXT,                                   -- 'worker' | 'agent' | 'user' | scanner name
  data    TEXT CHECK (data IS NULL OR json_valid(data))
) STRICT;

CREATE INDEX idx_events_ts ON events(ts DESC);

CREATE TABLE shell_audit (                       -- every agent shell command, forever
  id         INTEGER PRIMARY KEY,
  ts         INTEGER NOT NULL DEFAULT (unixepoch()*1000),
  argv       TEXT NOT NULL,
  cwd        TEXT,
  net_policy TEXT NOT NULL,
  exit_code  INTEGER,
  duration_ms INTEGER,
  truncated  INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE repo_cache (                        -- LRU-evicted tarball extractions
  key         TEXT PRIMARY KEY,                   -- host/owner/repo@sha
  path        TEXT NOT NULL,
  bytes       INTEGER NOT NULL,
  sha256      TEXT,
  last_used   INTEGER NOT NULL DEFAULT (unixepoch()*1000)
) STRICT;
```

### Why these choices

- **`UNIQUE (target_id, commit_sha)`** — rescan is free and idempotent. No dedupe logic in Python.
- **`priority` snapshot on `jobs`, not a join** — the queue ordering stays stable while recon
  reshuffles `targets.score`.
- **`position` on `targets`, not on `jobs`** — the operator orders *targets*, and a rescan of the
  same target must not jump the line.
- **`fingerprint`** — ast-grep line numbers move between commits; dedupe across scans needs content
  identity, not position.
- **`tokens_used` on `jobs`** — the budget check is one row read in the hot path, and a job that
  blows the budget is visible without aggregating.
- **`shell_audit` separate from `events`** — you will want to query it without scanning a feed that
  grows forever.
- **Raw scanner stdout on disk, not in the DB** — a 5 MB JSON blob in SQLite bloats every backup.
- No ORM. `sqlite3` + dataclasses is ~200 lines total and saves a dependency and ~15 MB.

---

## 6. Job state machine

```
queued ──claim──► claimed ──► fetching ──► scanning ──► triaging ──► reporting ──► done
   ▲                 │            │            │            │            │
   │                 └────────────┴────────────┴────────────┴────────────┴──► failed
   │                                    (attempts < max)                         │
   └────────────────────── next_attempt_at (backoff) ◄──────────────────────────┘

queued/claimed ──operator──► cancelled (the commit was already scanned)
```

Invariants as implemented:

1. A job is `claimed` only with a lease (`worker.lease_minutes`, default 30). The pump
   renews its own claims; the worker renews at every stage boundary.
2. A pause or a preemption is checked **between stages**, never mid-subprocess. The job
   goes back to `queued` with its `paused_at`/`paused_by` intact, so unpausing it makes it
   eligible again — from the top of the next stage, not the middle. The checkout is
   cached, so a restart costs seconds.
3. Failure increments `attempts` and sets `next_attempt_at = now + base·2^(n-1)`.
   `_eligible_targets` respects that timestamp, so a backing-off target is skipped and
   shows a `retry` tag instead of blocking the head.
4. After `queue.max_attempts` the job is marked `failed` **and the target is moved to
   Deferred**. The queue never shows a row that will not run again; the job history stays
   on the target page, which is where a post-mortem belongs.
5. `done` requires a `scan_runs` row per tool and `finished_at`. Triage may be skipped
   (no key, no budget, no candidates) without affecting `done`.
6. Idempotent rescan: `UNIQUE (target_id, commit_sha)`. If the resolved commit already has
   a job, the new job is `cancelled` with `duplicate commit`, and the target drops out of
   eligibility until `queue.rescan_after_days` passes.

The scheduler is one loop:

```
loop:
  if not globally_paused and no slot holder:
      job = claim_next()          # targets: lane='user' first, then position; skip deferred
      run(job)                    # each stage updates state under the lease
  sleep(config.queue.pump_seconds)  # 5s
```

`claim_next()` joins `jobs` to `targets` and orders by `(targets.lane = 'user') DESC,
targets.position` — the operator's drag order *is* the scan order, and
`targets.deferred_at IS NULL` is part of the WHERE clause. Deferred targets are invisible to
the worker, not merely deprioritised.

`memory_available_mb()` reads `/proc/meminfo` `MemAvailable`; the worker refuses to start a
scan below `scan.min_available_mb` (default 220 MB) and requeues the job for a minute later.
That is the actual protection against OOM-killing SSH; `MemoryMax` is the backstop.

---

## 7. Priority score

```
score =  w_bounty   * bounty_term      # log-scaled max payout, 0 when no program
       + w_advisory * advisory_term    # 1 if a GHSA/CVE exists *touching this repo's deps*
       + w_fresh    * freshness_term   # exp decay on pushed_at, 90-day half-life
       + w_reach    * reach_term       # log10(stars), capped
       + w_lang     * language_term    # operator-weighted languages
       - w_cost     * cost_term        # size_kb → expected scan seconds
       - w_repeat   * recently_scanned # penalty for targets scanned in last 14 days
```

Weights live in `config` (`scoring.weights`), so tuning needs no redeploy. `score_json` stores each
term so the dashboard can answer "why is this #1?" — which you will ask constantly and never be able
to reconstruct otherwise.

Term definitions belong in code with unit tests; this section is the contract, not the implementation.

---

## 8. Triage: verify every finding, then review the source

Stage 0 is deterministic and free. The LLM work has two separate passes:

| Stage | Input | Cost | Purpose |
|---|---|---|---|
| 0 | whole repo | 0 tokens | ast-grep + gitleaks produce candidate sinks |
| 1 | candidates in batches of `triage.batch_size` + the repo + a shell | budgeted | one verdict per candidate: `true`, `false`, `uncertain`, `duplicate` |
| 2 | deterministic review units + path to results JSON + a shell | budgeted | every-file unit review + coverage ledger + cross-unit pass for bugs the rules missed |

Stage 0 skips generated/vendored trees that are not source under review: ast-grep
filters node_modules/vendor/dist/build/coverage/minified and snapshot-output paths, and
gitleaks runs with an allowlist config (same generated/vendor/build/deployments trees) and
`scan.gitleaks_max_file_mb`. A scanner error/timeout that means the scan did not finish
raises `ScanIncomplete`: the job is retried and, after `queue.max_attempts`, failed and
deferred instead of being marked done with partial coverage. Missing optional binaries are
still a logged skip.

**Verdict vocabulary.** `true` is a confirmed vulnerability: attacker-controlled
input reaches the sink without an effective sanitizer and the code is reachable from
a request handler, consumer, CLI or exported API; it needs `evidence` and `repro`.
`false` is not a vulnerability or unreachable (test, dead code, sanitized, placeholder
secret) and needs `evidence`. `uncertain` needs `evidence`; `duplicate` names the
other candidate's fingerprint. Older builds used `reachable`/`unreachable`; those
values are not migrated (the operator reset the old database) and a fresh schema uses
`true`/`false` directly.

**Stage 1 — batched verification.** The main verification agent gets `read`, `grep`,
`ast_grep`, `write`, `edit`, `bash`, `save_finding`, `task`, `task_cancel` and `finish`. It
receives at most `triage.batch_size` candidates (default 15; 0 = all pending) best
severity first, and must save a verdict for every assigned fingerprint. `finish` is
rejected while an assigned candidate is still `pending` or a background task is still
running. A fresh session handles each batch and the outer loop keeps opening sessions
for the next pending batch until none remain, so nothing is silently left pending. If
two consecutive sessions make no progress the job fails honestly (`triage incomplete`)
instead of being marked `done`. `save_finding` rejects an unknown fingerprint, requires
`reason` for every verdict, `evidence` for `true`/`false`/`uncertain`, and `repro` for
`true`; when the job has a checkout, every evidence path must exist inside it and any
`line` must be within that file, otherwise `save_finding` returns an error and the model
must cite real lines. `reason` is required; stage 1 is not allowed to insert new findings.

**Background subagents (OpenCode-inspired).** `keikan/agent/subagents.py` adapts
OpenCode's `task`/`subagent` tool design (anomalyco/opencode, MIT; attribution in
README and the module header). `task(description, prompt, subagent_type, task_id?)`
launches a child in a background thread and returns immediately with a `task_id`; the
parent is told not to poll and gets the completion automatically as a user message
shaped like `<subagent task_id="…" type="…" status="completed">` containing
`<task_result>…</task_result>`. `task_cancel` cancels a running child; passing a
finished `task_id` resumes it with its previous report replayed as context. Stage-1
subagent types are `verifier` (verify assigned candidates and save verdicts) and
`explorer` (read-only data-flow investigation). Each child has its own SQLite
connection and LLM client, shares the job sandbox and counters, cannot spawn further
children (depth 1), and is capped by `agent.max_subagents` (default 2, 0 disables
delegation). A failed child is retried once automatically (except budget stops and
cancellations); failures log the exact stop reason including `finish_reason`, and the
default LLM request timeout is 300s. A budget stop in a child sets a shared fatal reason
that cancels the parent and siblings at the next step boundary and parks the job.

**Stage 2 — unit-based review with a coverage ledger.** After every candidate has a
verdict, including when stage 0 found nothing (`review.enabled`, default true), the
pass follows Cloudflare's `security-audit-skill` unit-review workflow (MIT; see
`THIRD_PARTY_NOTICES.md`). The deterministic planner in
`keikan/worker/review_plan.py` walks the checkout and classifies every file: code
extensions, configuration/template/CI/agent-instruction files and shebang scripts are
reviewable; vendored/dependency directories (including `vendor/` and bundled `libs/`),
VCS metadata, generated/minified/binary/lock files, docs, oversized data files,
translation JSON under `lang/` directories, test/spec/fixture files, and pure data
tables (e.g. `Intl/Data/Resources/`, `plugins/*/data/`, large PHP array dumps) are
excluded, and **every directory/file exclusion is recorded with a reason**. Reviewable
files are partitioned into non-overlapping units, keeping directories together where
possible and splitting a large directory into parts; `review.unit_max_files` (12) and
`review.unit_max_bytes` (96000) size the units only — they are a partition, not a cap
on how much work the pass may do. The immutable plan is `work/review-plan.json`; its
mutable coverage ledger is `work/review-coverage.json` plus
`work/review-coverage.md`. The ledger's `Files reviewed` line counts only files in
units whose status is `done`, out of the planned total; `coverage_totals` exposes those
as `done_files` / `done_lines` / `done_bytes` alongside the plan totals.

Every unit gets its own persisted `review-unit` child session with its own LLM client
and SQLite connection. A unit reviewer reads all files of its unit completely, makes
two passes (input-to-sink data flow, then absent/uneven controls), builds on
`work/triage-results.json` without repeating stage-1 verification, writes
`work/unit-notes/<unit>.md` (covered files, findings, leads for other units, open
questions), saves new findings as `true` (evidence and repro required) or `uncertain`
(evidence required) with `tool='agent'`, and calls `finish`. Unit prompts keep the
reviewer inside its unit: files outside the unit are read only for a concrete contract
or call site needed to judge its files, unrelated callers and other units are not
audited, the dedicated `read`/`grep`/`ast_grep` tools are preferred over shell
exploration, and the reviewer is told to stop once the two passes, evidence and notes
are complete (there is still no hard step cap; the dollar windows remain the brake).
Units are independent and
run up to `agent.max_subagents` at a time (default 2; 0 runs them sequentially so
coverage is never disabled). Because every reviewed file belongs to exactly one unit
and the ledger keeps completed units `done` across retries/resumes, a unit is never
reviewed twice and no reviewable file is silently skipped. An unfinished unit session
is resumed in place after a budget stop or error; its status is never silently treated
as clean.

Only when every unit is `done` does the separate cross-unit review session start. It
reads `work/review-coverage.md` / `.json`, `work/unit-notes/*.md`,
`work/triage-results.json` and the post-unit snapshot `work/review-findings.json`, and
resolves leads/open questions, groups root causes and checks defects that span unit
boundaries; it does not re-review every unit from scratch. It has file/shell tools,
`save_finding` with new findings allowed, and `finish`; `finish` is rejected while any
unit is not done or any finding is pending verification. New findings are inserted as
`tool='agent'` and must be `true` or `uncertain`; false leads are dropped rather than
stored. The two JSON snapshots contain every finding with its id, fingerprint, scanner
and triaged severity, location, verdict, confidence, latest reason, detail, repro,
evidence and verdict metadata/stage/timestamp, so the agents can build on triage and
avoid repeating verified candidates without receiving the whole triage dump in a
prompt. Review runs offline (`bash_net` forced off) and is steered to read only the
checkout, not upstream downloads, audit PDFs, or sleeps. `review.model` picks its model
and `review.instructions` appends operator steering to both unit and cross-unit
sessions, like `recon.instructions`. The report includes `units_total`, `units_done`,
`files_reviewed` (files in `done` units) and `files_excluded` (plus the plan/ledger
paths under the job's `work/` directory while it is kept).

Hard rules (enforced in code, not in the prompt):

- **No default step or wall-clock limit.** `agent.max_steps`, `agent.max_seconds` and
  `recon.max_steps` default to `0` (unlimited) for verification, review, unit
  reviewers, subagents and recon; the dollar windows below are the only intended brake
  on how long or how many steps an agent may run. Migration `017` resets old
  default-owned finite values to `0`; an explicit operator value still stops a session
  at that limit if set. Every agent step calls `lease.touch()`, renewing the job lease
  and the worker's `last_seen` row, and checks pause/preemption: a job that loses its
  slot stops at the next step boundary and is parked, not marked done.
- **Durable sessions on disk (OpenCode design).** Every agent conversation is a
  row in `sessions` with a stable `ses_…` id, purpose/agent/title/model/work directory,
  status, resume count, token/cost totals and metadata; its transcript is an ordered,
  append-only `session_messages` log. This follows OpenCode's session/message store
  (anomalyco/opencode, MIT; attribution in `THIRD_PARTY_NOTICES.md`): each turn is
  persisted as it happens (system + task, assistant tool calls, tool results, background
  subagent reports, finish nudges, compaction checkpoints) before the next model call,
  and the same session id is sent in the provider's `x-opencode-session` header across
  resumes for routing/cache affinity. A budget stop, pause/preemption or worker restart
  leaves the session durable; the next claim looks up the unfinished session for that
  job/stage, settles any tool call that was in flight as `Tool execution interrupted`
  (OpenCode's `failInterruptedTools`), reloads the exact persisted messages and continues
  the next model call instead of starting a fresh conversation. Statuses distinguish
  `running`, `completed`, `budget`, `interrupted`, `error` and `cancelled`; only
  resumable ones are picked up. Compaction appends a checkpoint row marked
  `meta.compaction`; the full log stays on disk, while active context is rebuilt from the
  latest checkpoint plus later rows (OpenCode's `filterCompacted` behaviour). Subagents
  are child sessions (`parent_id`) with their own persisted transcripts; a resumed parent
  restores unfinished children and continues them in place, delivering a finished child's
  report once. Recon passes are stored as sessions too. `python -m keikan sessions`
  lists sessions and prints one transcript (`--job`, `--json` filters/format) so a run
  can be audited later even after the job directory is removed.
- **Context window and compaction.** `agent.context_tokens` (default 600000; 0
  disables) bounds each model request. Before a call whose estimated prompt exceeds
  it, `keikan/agent/compact.py` replaces older history with a structured checkpoint
  summary using the OpenCode compaction algorithm (anomalyco/opencode, MIT; notice in
  `THIRD_PARTY_NOTICES.md`). It keeps the newest `agent.compact_keep_tokens` (default
  15000) verbatim beside the summary, updates an existing checkpoint rather than
  rewriting it, nudges a reply that skips the summary template once, and shortens old
  exchanges oldest-first (clip tool outputs, omit tool outputs, user text only, omit)
  when the summary request itself does not fit. The summary call is billed like any
  other LLM call and respects the dollar windows; a compaction that cannot fit or
  misses the template twice ends the session honestly as an error.
- Every call is checked against `job.token_budget` **before** it leaves the process and
  reconciled against real usage afterwards. `0` on the job means unlimited, which is
  the default: the dollar windows below are the spend control that actually matters.
  `BudgetStop` ends the session; a job that lost the LLM is handed back to the queue
  without spending an attempt. A `budget_stop` row is written to `llm_calls`.
- The dollar windows (`llm.limit_5h_usd`, `llm.limit_daily_usd`, `llm.limit_weekly_usd`,
  tumbling cycles anchored at each cycle's first call) stop **everything**: the queue
  pump refuses to start, recon is skipped, and a
  job whose verification hits the limit with candidates still pending is parked instead
  of completed. A scan whose candidates can never be judged is wasted CPU, so the
  deterministic stages are not an exception. If phase 1 is already complete and the
  separate review pass hits a window, the job is parked at `resume_stage='reviewing'`
  and resumes the **same persisted review session** when the window resets (its messages
  are already on disk; no new session is opened and no task is rebuilt). Only a completed
  review marks the job `done`. The lock is derived from spend on every tick, so the
  pipeline resumes by itself after the reset; a missing API key blocks the same way. A
  job parked after deterministic scanning records `jobs.resume_stage='triaging'` (or
  `'reviewing'` once phase 1 is complete), keeps its job directory (including the copied
  rootfs), and on the next claim resumes at that checkpoint on the same pinned commit
  without re-fetching, re-scanning or re-copying the rootfs. Non-budget review failures
  retry the job rather than marking it done. If the cached checkout vanished in the
  meantime, the kept sandbox is removed and the deterministic stages run again.
- `true` requires evidence and reproduction. `save_finding` rejects it without a
  `file:line` citation or verification steps, while the model can still fix it. Evidence
  paths must exist inside the checkout and cited lines must be within the file. A
  verdict nobody can reproduce is an opinion, and the report page says so when an older
  row has neither. `false` and `uncertain` require evidence too.

The finding page is the deliverable, so each verdict carries a report:

| field | content |
|---|---|
| `reason` | one paragraph: what, where, why it matters |
| `detail` | markdown narrative: attack path, preconditions, impact, fix |
| `repro` | ordered steps: exact request/command, payload, expected result |
| `evidence` | `[{path, line, note}]` — the lines the model actually read |
| `confidence` | 0–1, rendered as a word: confident (≥.8), likely (≥.5), low |
| `severity` | the severity **after** reachability; `scan_severity` keeps the scanner's |

`detail` is rendered by a ~50-line markdown subset (headings, lists, fenced code,
`` `code` ``, `**bold**`) that escapes HTML before emitting any tag. A repository can
contain hostile strings; the report must not be able to execute them.

### Provider: OpenCode Go

`llm.base_url` defaults to `https://opencode.ai/zen/go/v1` (OpenAI-compatible
`/chat/completions`). Two headers are required by the service and are sent on every
request to an `opencode.ai` host:

| Header | Value | Why |
|---|---|---|
| `User-Agent` | `keikan/<version>` | the service asks clients to identify themselves instead of looking like a bare HTTP library |
| `x-opencode-session` | `ses_` + 26 chars, one per conversation | routing and prompt caching; the service returns 400 without it |

`x-opencode-session-id` mirrors the same value (some gateways read that spelling). The
header is **only** sent to `opencode.ai` and subdomains: other gateways can reject
unknown headers or trip a CORS preflight. The id comes from the durable `sessions` row,
so a triage/review session, each child subagent or a recon pass keeps the same id for
all of its steps **and across budget-park resumes/restarts**.

The key comes from the environment, never the database: `OPENCODE_GO_API_KEY`, then
`OPENCODE_API_KEY`, then `KEIKAN_LLM_KEY`. The wire model name drops the provider prefix
(`opencode-go/deepseek-v4.1-flash` → `deepseek-v4.1-flash`).

### Cost and spend windows

Go reports four token classes and the price itself, so nothing is estimated:

```json
"usage": {
  "prompt_tokens": 1200, "completion_tokens": 300,
  "opencode": {
    "billing_source": "go", "list_cost": 0.00412,
    "tokens": { "input": 1200, "output": 300, "reasoning": 120,
                "cache_read": 8000, "cache_write_5m": 0, "cache_write_1h": 0 }
  }
}
```

| field | meaning |
|---|---|
| `opencode.tokens.input` | **uncached** input; cache reads/writes are separate |
| `cache_read`, `cache_write_5m/1h` | stored as `tokens_cached`, `tokens_cached_write` |
| `opencode.list_cost` | price at list rates — what a dollar budget tracks, even when a Go allowance is what actually pays |
| `usage.cost` | what was charged (0 while the allowance covers it) |

`cost_usd` = `list_cost`, else `usage.cost`, else `llm.pricing` (per-1M rates with a `*`
fallback row) so a non-OpenCode gateway still gets a number. Everything else about the
usage shape falls back to the OpenAI spelling, where `prompt_tokens` *includes* cache
reads; that is normalised to uncached input at the edge so the formula never changes.

Limits are dollar amounts over tumbling cycles: `llm.limit_5h_usd`,
`llm.limit_daily_usd`, `llm.limit_weekly_usd` (0 = no limit). Each window's cycle starts
at its **first call** and lasts its window length (5h / 24h / 7d); a cycle resets all at
once at that end, rather than rolling from the latest call or starting a fresh 24h hold
when the limit is exceeded. `budget_cycles` stores the current cycle bounds and is
updated only when a cycle starts; calls recorded in the cycle are summed against it.
The dashboard's spend table and the gate call the same `window_state()` helper, so the
spend shown is the current cycle's spend and the gate never holds while that number is
below the limit. The Tokens table's **reset limit** dropdown posts one chosen window to
`/tokens/reset`; `reset_window()` moves only that row's cycle start to now (clearing
only its hold, keeping `llm_calls` history for audit, and logging `budget.reset`), and
the table footer shows each active cycle's relative time until reset instead of an
absolute end date. Before every call the adapter only asks whether the current cycle is
at or over its limit; it does **not** reserve the call's estimated cost, so a call is
still allowed when only a few cents remain (and may cross the limit; actual provider
cost is recorded afterwards). Once the cycle is hit, the next call is refused and a
`budget_holds` row records the cycle's end as the reset time. While the hold is active
the whole pipeline stays stopped — `status.scan_block()` reports it with the reset
time, the pump refuses to start, and the worker does not re-claim the parked job as new
calls arrive — so there is one park event, not a `review.start`/`job.budget` loop. A
stale hold is cleared immediately when its cycle expired, its limit changed, or the
current cycle's spend is under limit. After the cycle ends, the next claim rebuilds the
next LLM call from the persisted session; the next call starts the next cycle.
`triage.enabled=false` remains the explicit way to run deterministic scans with no LLM
at all.

---

## 9. Agent tool surface

Tools are Python functions with JSON schemas, registered per session. Main and child
surfaces do not share state:

**Verification main** (one scan slot, one job, one batch): `read`, `grep`, `ast_grep`,
`write`, `edit`, `bash`, `save_finding`, `task`, `task_cancel`, `finish`.

**Review cross-unit main** (one job, after all units are done): file/shell tools +
`save_finding` (new `tool='agent'` findings as `true` or `uncertain`) + `finish`. It has
no `task` tool because unit reviewers already covered the files deterministically.

**Background children** (depth 1): `verifier` gets file/shell + `save_finding` (stage 1)
+ `finish`; stage-2 unit `reviewer` sessions get file/shell + `save_finding` (new
findings allowed) + `finish`; triage `explorer` gets file/shell + `finish` only.
Children never get `task`.

**Recon** (hourly when the queue is empty): `github_search`, `github_repo`, `exa_search`,
`add_target`, `finish`.

Deliberately absent: `sql` (no raw DB access), a generic `http` tool (recon gets
purpose-built clients with rate buckets), an `add_target` for triage (it reports, it does
not schedule), and anything that can submit to a bounty platform.

**File and shell tools (OpenCode design).** `keikan/agent/tools.py` follows OpenCode's
`read`, `grep`, `write`, `edit` and `bash` tool design, parameter names, success
messages, pagination and truncation (anomalyco/opencode, MIT; reference files
`packages/opencode/src/tool/read.ts`, `grep.ts`, `write.ts`, `edit.ts`, `shell.ts` and
`truncate.ts` at tag `v1.19.4`; notice in `THIRD_PARTY_NOTICES.md`). The deliberate
difference is the job-relative path contract above (`repo/...`, `work/...`, bare paths
repo-relative) instead of absolute host paths, and `repo/` stays read-only.

- **`read`** (`filePath`, optional `offset` 1-indexed, optional `limit` default 2000)
  reads a file or lists a directory. Files come back as `<path>`, `<type>file</type>`,
  `<content>` with `<line>: <content>` prefixes; directories come back as
  `<type>directory</type>` and `<entries>` with trailing `/` on subdirectories. Lines
  longer than 2000 characters are truncated with OpenCode's suffix, and output is capped
  at 2000 lines / 50 KB (`50 KB` footer tells the next `offset`); EOF shows the total
  line count. Files are streamed page by page, so there is no whole-file memory read.
- **`grep`** (`pattern`, optional `path` default `repo/`, optional `include` like
  `*.js` or `*.{ts,tsx}`) is a case-sensitive regex search. When `rg` is installed it
  runs ripgrep (`--json --hidden --no-ignore`, one thread, 1 MB file limit) with
  explicit exclusions matching the Python walker's skip dirs; if `rg` is absent or
  rejects a Python-supported regex (e.g. look-around), it falls back to the Python
  walker so existing patterns keep working. Both paths return OpenCode's grouped
  output: `Found N matches` (with `(more matches available)` when capped), `<path>:`
  then `  Line N: text`; at 100 matches it stops and prints the
  `(Results truncated. Consider using a more specific path or pattern.)` notice.
  Empty results return `No files found`.
- **`ast_grep`** (`pattern`, `lang`, optional `path` default `repo/`, optional `include`)
  runs the installed `ast-grep` binary in structural search mode (`--json=stream`,
  single-threaded, clean environment, 30 s timeout) using tree-sitter patterns such as
  `eval($X)` or `db.query($Q, $$$ARGS)`. It returns the same grouped output as `grep`
  (up to 100 matches) with the matched source line, reports unsupported languages and
  pattern parse errors clearly, and is available to verification, review units,
  cross-unit review, verifier/explorer children and unit reviewers. `grep` stays the
  ripgrep-backed regex tool; `ast_grep` is the structural alternative.
- **`write`** (`filePath`, `content`) overwrites/creates a file under `work/` and
  returns `Wrote file successfully.`; `repo/` is refused.
- **`edit`** (`filePath`, `oldString`, `newString`, optional `replaceAll`) performs
  exact replacements under `work/` with OpenCode's identical-string, empty-oldString,
  not-found and multiple-match errors, preserves the file's CRLF/LF line endings and
  returns `Edit applied successfully.`
- **`bash`** (`command`, optional `timeout` in milliseconds, optional `workdir` relative
  to the job root; use it instead of `cd`) runs inside the sandbox. Output is capped at
  2000 lines / 50 KB: when cut, the tail is shown with `...output truncated...` and
  `Full output saved to: <work file>`. A timeout appends OpenCode's
  `<shell_metadata>` block naming the timeout in milliseconds. `sleep`/wait commands
  are still refused so a tool call cannot hide background subagent completions.

`agent.max_output_kb` defaults to 50, matching OpenCode's 50 KB tool output limit. The
loop keeps a 64 KB character backstop so a single tool result cannot grow unbounded
(context compaction still bounds the full conversation at `agent.context_tokens`). Tool
limits for now are OpenCode's; if token cost needs trimming later, these are the knobs
to lower. The `task`/subagent structure (background launch, task ids, automatic
completion messages, resuming by task id) is adapted from OpenCode's `subagent` tool
(anomalyco/opencode, MIT); the notice is in `THIRD_PARTY_NOTICES.md`.

A tool that raises becomes an `error` result so the model can recover; a transport
failure ends the session without touching job state. When a session configured with a
finish tool replies in prose without any tool call and no background child is active,
the loop nudges it to call `finish` (up to twice) instead of ending as `no_finish`; only
a model that keeps ignoring the contract stops that way.
Setting `llm.max_output_tokens` to 0 (the default) omits `max_tokens` from the request
entirely; a positive value restores the per-completion cap.

### Recon

One agent pass every `recon.interval_minutes` (60), scheduled only after the worker
finds no scan job to run (empty queue). It reads the queue and the recent
scan results, searches GitHub (unauthenticated by default, rate-bucketed in SQLite) and
the web (Exa's hosted MCP, no key), and adds at most `recon.max_added` targets with a
written reason. Targets land in the **agent lane**, ordered by the score the agent
supplies; the prioritized lane is never touched. Adding a repo the queue already knows is
refused. The pass has no default step or wall-clock cap (`recon.max_steps=0`,
`agent.max_seconds=0`): it exits when the agent calls `finish`, the operator stops it,
or a global dollar window is reached. `recon.max_added` still limits how many targets
one pass may add so the queue cannot outgrow the scanner.

**Bounty first, and bounty bookkeeping.** The base prompt ranks a live paid bounty
programme that covers the repository above every other signal (HackerOne, Bugcrowd,
Immunefi, Intigriti, YesWeHack, Open Bug Bounty, Huntr, paid VDPs, rewarded GitHub
advisories) and tells the agent to verify scope and liveness with `exa_search` /
`github_repo`, give bounty repos the highest score, and avoid padding the queue with
no-bounty repos. `add_target` takes `bounty_source`, `bounty_max_usd` and optional
`bounty_detail` (programme, URL, in-scope assets, reward range, how it was verified).
If any bounty field is present, `bounty_source` is required; without it the repo has no
bounty tag, the target page says "no bounty", and `bounty_detail` is left NULL. With
`bounty_source` set, the queue row gets a bounty tag and the target page shows the
source, cap and detail.

**Recon now.** The Queue page has a `recon now` button that posts to `/recon/now`. The
web process never runs the agent itself: it inserts a `commands` row
(`kind='recon_now'`, state `new`), or reports that one is already pending. The worker
drains that command before claiming its next scan, runs one recon pass, and marks the
command `done`/`failed` with the result. The pass is forced: it runs even while
`recon.enabled` is off (the radar switch still governs scheduled passes only) and
writes a new `recon_runs.started_at`, which is what `recon_due()` reads, so the hourly
countdown restarts from the requested run. The button is disabled while a request is
pending or the LLM is blocked.

**Operator steering.** `recon.instructions` is free text, edited as plain text on the
config page, appended to the recon system prompt as an "Operator steering" section that
takes precedence over the general guidance where they disagree. This is how taste is
changed without a deploy: "prefer small repos with file-format parsers", "skip TypeScript
monorepos", "look at Go proxies this week". Hard limits stay in code and are restated in
the task every pass — `recon.max_added`, `recon.languages`, github.com only — and
`recon.min_stars` filters GitHub *search results before the model sees them*, so steering
toward small repositories also means lowering that floor. Anything the agent adds still
needs a written reason and a score, so a stray instruction cannot quietly flood the queue.

---

## 10. Sandboxed execution

Docker is off the table: a daemon plus a containerd shim is more RAM than the whole
worker. What remains is user namespaces, in two shapes.

**Scanners** never execute repo code, so their sandbox is defence in depth:

```
bwrap --die-with-parent --new-session --unshare-all --uid 0 --gid 0
  --ro-bind /usr /usr  ... (system toolchain)
  --ro-bind <cache>/<host>/<owner>/<repo>@<sha> /repo
  --tmpfs /tmp --proc /proc --dev /dev
  --chdir /repo -- ast-grep scan …
```

Network off, checkout read-only, and the only writable path is one `/out` directory for
report-writing scanners (gitleaks). The path the scanner is *given* is `/repo`, not the
host path; a single `sandboxed_repo()` mapping keeps the two from drifting, and the result
parser maps `/repo/...` back to a repo-relative path.

**The triage agent's bash** needs `apt`, `npm` and `pip`, which means a writable root:

```
bwrap --unshare-all --share-net --uid 0 --gid 0
  --bind <job>/root /                 # copy of sandbox.rootfs
  --ro-bind <checkout> /job/repo
  --bind <job>/work /job/work
  --proc /proc --dev /dev
  --chdir /job -- /bin/sh -lc <command>
```

| Policy | Implementation |
|---|---|
| no host writes | only `<job>/{root,work}` are writable; `/opt/keikan`, `/var/lib/keikan` and `$HOME` are not bound |
| root without privilege | uid 0 is mapped to the invoking user inside a user namespace; the host still owns every file |
| one environment per job | `cp -a --reflink=auto` from the prepared base rootfs; kept while a budget-parked job is queued at the triage checkpoint, deleted when the job ends or is paused, and swept at boot |
| memory | `systemd-run --scope -p MemoryMax=…` when a probe finds a working one; otherwise the service unit's `MemoryMax` covers the whole worker subtree |
| time and output | wall-clock timeout, 32 KB captured, `RLIMIT` via the scope's `TasksMax`; every call is written to `shell_audit` **before** it runs |
| disk | refuse to copy a rootfs below `sandbox.min_free_mb`; the copy is `~350 MB`, transient |

`ops/mkrootfs.sh` builds the base tree once with debootstrap (minbase + git, python, curl,
ripgrep). Everything else the agent installs itself, which is the point of giving it a
root tree instead of a fixed image.

The `local` backend exists only so the pipeline can be driven on a laptop. It refuses to
run unless `sandbox.allow_local` is true, logs that it is not a sandbox, and is never
enabled on the VM. With `backend=auto` and no bwrap on Linux, scanners refuse to run
rather than silently running unsandboxed.

---

## 11. Memory budget (enforced, not hoped for)

| Process | Cap | Expected |
|---|---|---|
| `keikan-web` | 160 M | 65–85 M |
| `keikan-worker` | 300 M | 90–130 M |
| triage sandbox scope | `sandbox.mem_mb` (256 M) | apt/npm peaks are short |
| scanner subprocess | inside the worker's cap | ast-grep: ~50 M, Rust, 0.5 s on a 700 KB repo |
| OS + sshd + systemd | — | 90–120 M |

When the `systemd-run` scope is available the sandbox is capped separately; when it is not,
the worker unit's `MemoryMax=300M` covers the worker **and** every child it spawns,
including bwrap. That single number is the real budget: 90 MB Python + 50 MB ast-grep +
a 150 MB `apt-get install` fits, and nothing gets to exceed it alone.

Plus a 2 GB swapfile and a scheduler that refuses to start a scan below 220 MB
`MemAvailable`. The memory floor is checked before *every* scan, not just at boot.

Measured on the dev box (2026-11, Windows, Python 3.14): ast-grep 0.51 over a 726 KB
checkout in 0.52 s; `ast-grep-cli` + `httpx` add 18 MB to the venv; a full
fetch → scan → store job for `expressjs/express` took 2 s wall clock. The RSS figures
above are projections; `keikan doctor` and the service units are what confirm them on the
VM.

---

## 12. Decisions log

| Decision | Choice | Consequence |
|---|---|---|
| Language / runtime | Python 3.12, stdlib-first | measured Go runtime saving is only ~80 MB of 500 MB, and a cold Go build peaks at 773 MB with a pure-Go SQLite driver — it cannot complete on this box without swap |
| Host | bare VM with systemd | `systemd-run --scope` sandbox and `systemd` timers work as specified in §10; no fallback path needed |
| Recon | GitHub search + advisory DB + OSV only | documented APIs, rate-limited, no ToS exposure. Bounty programs recorded manually via config/target edit |
| Languages | all ast-grep languages from day one | stage-0 is free to run; cost is bounded by the triage gate in §8, not by language count. Rule packs must be license-checked per file |
| Host value | canonical hostname (`github.com`) | `UNIQUE(host, owner, repo)` dedupes correctly regardless of how a target was added |
| Build order | dashboard first | the queue/findings views are the contract the worker has to satisfy; shaping them early exposes schema mistakes while they are still free |
| Queue model | two lanes (`user`/`agent`) + `position` + `deferred_at` flag | the operator's drag order is the scan order. Defer is a permission flag, not a timer, so nothing silently reappears or disappears |
| Reorder transport | full id list for the lane, validated server-side | a stale tab gets 409 instead of dropping rows |
| Theme / UI | Catppuccin Mocha palette, inline SVG icons, drag via pointer events | wide pastel hue range; muted text is 7.9:1 here versus 2.8:1 under the first palette (which failed AA outright); one pointer path for mouse and touch; no icon font, no build step |
| Queue row actions | play/pause (execution) + archive (scheduling) as two separate buttons | collapsing them hides the difference between "stop this run" and "never schedule this repo"; a paused job keeps its branch/commit, an archived target keeps its job |
| Scan metadata | `jobs.branch` + `jobs.committed_at`, rendered as `branch/YYYY-MM-DD` | per-run, not per-repo: a rescan on another branch is different work; untouched targets show nothing |
| Commit placeholder | `commit_sha = ''` means "unresolved" | one `UNIQUE(target_id, '')` row also acts as the duplicate-enqueue guard |
| Scheduler ownership | `pump()` in the web process; the worker adopts the claim | one scheduler, one executor; the worker calls the same pump when the web is down, so the queue never stalls on a dead dashboard |
| Pause semantics | checked at every agent step via `lease.touch` and between stages; the job returns to `queued` with its hold | long unlimited sessions release the slot at the next step boundary, not after the whole repository; the cached checkout makes restart cheap |
| Triage shape | batched verification with a finish gate + background subagents, then a separate risk-prioritised review pass | every candidate gets a saved `true`/`false`/`uncertain` verdict; a job never ends `done` with pending candidates; the main agent chooses when to delegate (OpenCode-style `task`) while the dollar gate bounds cost |
| LLM provider | OpenCode Go, OpenAI-compatible, `x-opencode-session` per durable session | no SDK, no pydantic, one HTTP file; the session header is required by the service and is host-gated; the same stored session id is reused after a resume |
| Sessions | durable `sessions` + `session_messages` rows in `state.db`, child sessions for subagents | budget stop/pause/restart resumes the same conversation at the next model call; interrupted tool calls settle before continuing; full logs stay inspectable with `keikan sessions` |
| Sandbox | bwrap user namespace + per-job rootfs copy | no Docker; `apt`/`npm` work because the job owns a throwaway root; deleted on finish (kept only while a budget-parked job resumes at triage) and swept at boot |
| Recon | agent pass every hour, only when the scan queue is empty; GitHub + Exa MCP, capped additions; `recon now` command in the Queue page | paid-bounty repos first with bounty source/amount/detail stored on the target; if Exa cannot verify bounty status the pass may still add attack-surface repos without bounty fields and records the gap; the worker drains the button request before the next scan and resets the hourly timer |
| Failure handling | retries with backoff, then `failed` + target → Deferred | the queue only contains things that will run; history stays on the target page |
| Self-update | request file + root `path` unit; pull as the checkout owner | the web process never holds sudo; the request cannot name a commit — apply re-resolves the branch, refuses a dirty tree, and the unit restarts keikan even when the pull fails |
| Recon switch | `recon.enabled` is read per agent step | discovery can be muted without touching the scan queue, and a running pass stops at the next step boundary |

### Still open

1. **Disk size / cache cap** — default 2 GB for checkouts, `sandbox.min_free_mb` 1.5 GB
   for the rootfs copy. Needs the real number from `df -h /`.
2. **Telegram bot token + chat id** (or an ntfy topic) — the outbox queues messages
   without one, and the dashboard says why nothing was sent.
3. **OpenCode Go key** — export `OPENCODE_API_KEY` (or `OPENCODE_GO_API_KEY`) in
   `/etc/keikan/env`. Without it the pipeline waits: a scan whose candidates cannot be
   triaged is wasted work, so the pump refuses to start.
4. **GitHub token** — optional. Unauthenticated search allows 10 req/min; a fine-grained
   PAT with public read raises it to 30. Never required for fetching, which uses
   `git ls-remote` + the codeload tarball.
5. **bwrap + base rootfs on the VM** — `apt install bubblewrap`, then `ops/mkrootfs.sh`.
   Without them scanners refuse to run on Linux and `doctor` says so.


---

## 13. Build order

| Phase | Deliverable | Status |
|---|---|---|
| 0 | skeleton: config, db, migrations, systemd units, `/healthz` | done |
| 1 | fetch → ast-grep → gitleaks → store → dashboard | done (gitleaks optional) |
| 2 | queue + scoring + recon + dashboard mutations | done |
| 3 | triage agent + token accounting + notifications | done (osv-scanner still open) |
| 4 | agent loop, sandbox, MCP, skills | done (skills UI is data only) |
| 5 | backups, log rotation, metrics, rate-limit tuning | open |

`osv-scanner` is the one scanner from the original list that is not implemented: it needs
a second binary and its own parser. The pipeline treats a missing scanner as a recorded
skip, so adding it later is a change in `worker/scanners.py` alone.

The next real step is not more code: run phase 1 on the VM for a week. The deterministic
pipeline will teach you more about the real workload than any amount of agent design, and
the numbers it produces (repo sizes, scan durations, finding counts) are what the triage
prompt and the budget defaults should be tuned against.
