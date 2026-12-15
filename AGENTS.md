# keikan — notes for coding agents

keikan is an autonomous security scanner for public GitHub repositories: a Starlette
dashboard, a single worker process, SQLite in WAL mode, and one scan slot. It is designed
to run on a 500 MB / 1–2 vCPU Ubuntu VM with no Docker, no Redis and no Node build step.

`DESIGN.md` is the source of truth for behaviour and the decision log. `README.md` covers
install and operations. This file is only the working agreement for agents changing the
code.

## Read before you change these

- **Queue** (`keikan/queue/`: `scheduler.py` owns `pump`, `enforce_priority`,
  `hold_runner_if_buried`; `commands.py` owns play/pause/reorder) — the runner is always
  the top row, play preempts, pause parks at `#1`, and a global pause is the only
  "nothing running". Read DESIGN.md §Queue.
- **Budget** (`keikan/llm/`, `keikan/worker/runner.py`) — a dollar-window stop halts
  everything: recon, the current job, and deterministic scans. Not just LLM calls.
- **Sandbox** (`keikan/sandbox/`) — bwrap with a per-job rootfs copy. Never set
  `sandbox.backend=local` or `sandbox.allow_local=true` on the VM.
- **Recon** (`keikan/recon/`) — one agent pass every 4 hours, steerable from the dashboard
  via `recon.instructions`.
- **Triage** (`keikan/worker/triage.py`, `review.py`, `finding_tools.py`,
  `keikan/agent/subagents.py`) — every scanner candidate must get a `true`/`false`/
  `uncertain`/`duplicate` verdict before a job can be `done`; `finish` is gated; the main
  agent may delegate to background subagents (`task`); stage 2 is a separate risk-prioritised
  source review. Default agent limits are unlimited (0); dollar windows still stop everything.

## Ground rules

- Python 3.12; runtime deps stay small. Anything that needs a daemon is out.
- Two processes, one SQLite file. The scheduler is shared: the web calls `pump()`, the
  worker adopts the claim.
- Migrations are append-only: add `keikan/migrations/NNN_name.sql`, never edit an applied
  one.
- A new config key needs a default in `keikan/config.py` **and** a description in
  `keikan/config_docs.py`; add a migration if it is stored.
- The dashboard must never pretend work happened. Anything needing the worker is written
  to `commands`, not faked in `targets`/`jobs`.
- `var/` is local state (DB, logs, job dirs) and is gitignored. Never commit it, and never
  point a test at `var/keikan.db`; pass `KEIKAN_DB=var/test.db` instead.
- Keep the update path honest: anything that changes `requirements.txt` or the units needs
  a matching note in README's deploy section, because the VM self-updates from `main`.

## Verify

```bash
# Windows dev box
.\.venv\Scripts\python.exe -m pyflakes keikan
.\.venv\Scripts\python.exe -m keikan web --port 8765     # then open http://127.0.0.1:8765

# VM / Linux
python -m pyflakes keikan
python -m keikan doctor
```

The suite lives in `tests/` and runs each script against its own database:

```bash
python tests/run.py             # all of them
python tests/run.py queue       # only names containing "queue"
```

A change to the queue, worker or update path should at least pass `test_full_job`,
`test_handover`, `test_budget_gate`, `test_paths` and `test_update`. Three suites skip
themselves when their prerequisite is absent: `test_header` needs `KEIKAN_WEB_URL` for a
running dashboard, and `test_recon_*` need `KEIKAN_TEST_NETWORK=1`. A change is not done
because it imports — start the app, click the affected page, and show the output.

## Skills

`.opencode/skills/` vendors Addy Osmani's Agent Skills (MIT; see
`.opencode/skills/UPSTREAM` and `LICENSE` there). They are unmodified process guides — do
not edit them. Load one with the `skill` tool (`id: "<id>"`) or `@<id>`:

| When | Skill |
|---|---|
| Starting a session, choosing a workflow | `using-agent-skills` |
| The ask is vague | `interview-me`, then `spec-driven-development` |
| Turning a spec into tasks | `planning-and-task-breakdown` |
| Any change across multiple files | `incremental-implementation` |
| Logic, a bug, or a behaviour change | `test-driven-development`, `debugging-and-error-recovery` |
| Refactoring or simplifying | `code-simplification`, `code-review-and-quality` |
| Module boundaries, public interfaces | `api-and-interface-design` |
| User input, auth, secrets, dependencies | `security-and-hardening` |
| Commits, branching, releases | `git-workflow-and-versioning`, `shipping-and-launch` |
| Architecture decisions and docs | `documentation-and-adrs` |
| The dashboard templates and CSS | `frontend-ui-engineering`, `accessibility-engineering` |

Rules of engagement:

1. Load the skill before acting when the table applies; follow its verification gate.
2. If a skill's advice conflicts with `DESIGN.md` or the ground rules above, the repo
   wins on facts and the skill wins on process. Say which one you followed.
3. Do not use a skill to bypass a real constraint (memory, single slot, no daemons) or to
   weaken a test to get green.
