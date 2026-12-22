# keikan

Autonomous public-repo security scanner: recon → queue → static analysis → LLM verification + source review → report.
Built for a small always-on box (0.5–2 vCPU, 500 MB RAM) with SQLite as the only state store.

- Design and schema rationale: [DESIGN.md](DESIGN.md)
- Status: **worker pipeline complete** — recon agent, queue, ast-grep/gitleaks, batched
  verification with background subagents, a separate risk-prioritised source-review pass,
  token accounting, notifications. `osv-scanner` is the one open scanner.

## Quickstart (dev machine)

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt     # includes the ast-grep binary

python -m keikan init                 # migrate + write default config
python -m keikan seed-demo --reset    # optional: sample targets, jobs, findings
python -m keikan web                  # http://127.0.0.1:8765
python -m keikan doctor               # what is missing, and what it costs you
```

Windows: `.venv\Scripts\python.exe` instead of `.venv/bin/python`.

State lives in `var/keikan.db` (override with `--db` or `$KEIKAN_DB`).

To run the worker on a dev machine, the sandbox backend has to be the unisolated one —
never do this on the VM:

```bash
# edit sandbox.backend / sandbox.allow_local on the /config page (or set them here):
python -c "from keikan import db, config; c=db.connect(); \
config.set_value(c,'sandbox.backend','local'); config.set_value(c,'sandbox.allow_local',True)"
python -m keikan worker --once
```

## Commands

| Command | What it does |
|---|---|
| `keikan init` | migrate, fill missing config keys |
| `keikan web` | dashboard + scheduler (`pump`) |
| `keikan worker` | fetch → scan → verify → review → report, one job at a time |
| `keikan worker --once` | one iteration (tests, debugging) |
| `keikan recon` | force one recon agent pass |
| `keikan scan <id>` | scan one target now, bypassing queue order |
| `keikan doctor` | worker, LLM, scanners, sandbox, disk |
| `keikan sessions [id]` | list persisted agent sessions or print one transcript/log (`--job`, `--json`) |
| `keikan seed-demo` | disposable demo data |
| `python tests/run.py` | the suite: each test gets its own throwaway database |

## How a scan runs

```
pump (web, 5 s)                worker
  claim head ──────────────►   adopt (same lease, new owner)
                                 fetch    ls-remote sha → tarball → safe extract → cache
                                 scan     ast-grep (+ gitleaks) → findings, all pending
                                 verify   batches → one true/false/uncertain verdict each
                                          main agent may delegate with background `task`
                                 review   separate risk-prioritised source pass; new
                                          findings saved as true/uncertain
                                 report   done, notify, clean sandbox
```

A job is never marked `done` while a candidate is still `pending`; if verification
stalls or errors the job retries or fails honestly instead. Each candidate gets a
verdict (`true`, `false`, `uncertain`, `duplicate`) with evidence, and `true` also
requires reproduction steps. The main agent can run background subagents (`task`),
which report back automatically. Agent sessions have no default step or wall-clock
limit; the global dollar windows are the spend brake.

Agent conversations are durable (OpenCode-style `sessions` and `session_messages` in
`state.db`): every message, tool call/result, subagent child session and compaction
checkpoint is written as it happens. A budget stop, pause/preemption or worker restart
parks the job and the next claim resumes the **same session and next model call**
instead of starting over with a fresh conversation; `keikan sessions <id>` prints the
saved transcript later. A resumed parent continues unfinished child subagents in place
and delivers a completed child's report once.

Pause/preemption is checked **at every agent step** and between stages: a long session
stops at the next step boundary and the job goes back to `queued` with its hold intact
(the cached checkout restarts cheaply). Three failed attempts mark the job `failed` and
move the target to **Deferred** — the queue never lists something that will not run
again.

## Deploy on the VM

Tested on Ubuntu 24.04 LTS (Python 3.12). Debian 12 ships Python 3.11, which is too old
for `requires-python >=3.12` — install 3.12 first or use a newer base image.

```bash
sudo apt update
sudo apt install -y python3 python3-venv git bubblewrap debootstrap jq ripgrep
sudo useradd --system --home /opt/keikan --shell /usr/sbin/nologin keikan
sudo git clone https://github.com/thanhvd1403/keikan /opt/keikan
sudo chown -R keikan:keikan /opt/keikan
sudo install -d -o keikan -g keikan /var/lib/keikan

sudo -u keikan python3 -m venv /opt/keikan/.venv
sudo -u keikan /opt/keikan/.venv/bin/pip install -r /opt/keikan/requirements.txt
sudo -u keikan env KEIKAN_DB=/var/lib/keikan/state.db \
  /opt/keikan/.venv/bin/python -m keikan init

cd /opt/keikan && sudo ops/mkrootfs.sh   # one-time: sandbox base tree (~350 MB, root)

sudo install -d -m 700 /etc/keikan
sudo tee /etc/keikan/env >/dev/null <<'EOF'
# Both units read this file. Add the key, then restart:
#   OPENCODE_API_KEY=sk-...
# Optional:
#   KEIKAN_GITHUB_TOKEN=ghp_...      raises the GitHub search limit (10 -> 30/min)
#   KEIKAN_TELEGRAM_TOKEN=...
#   KEIKAN_NTFY_TOPIC=...
EOF
sudo chmod 600 /etc/keikan/env

sudo cp ops/keikan-web.service ops/keikan-worker.service \
        ops/keikan-update.service ops/keikan-update.path /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now keikan-web keikan-worker keikan-update.path
```

Existing VMs should also run `sudo apt install -y ripgrep` once: the worker prefers the
`rg` binary for the agent `grep` tool (falling back to the Python walker if it is absent),
and the self-update path does not run `apt install` for you. The `ast_grep` structural
search tool uses the ast-grep binary already installed with the worker.

Both services read `/etc/keikan/env` (`EnvironmentFile=`): the pump asks "is there a
usable LLM?" before it starts anything, so the web process needs the same key as the
worker. systemd reads the file as root; it never reaches the browser. Add the real key
with `sudoedit /etc/keikan/env` and `systemctl restart keikan-web keikan-worker`. Until
then the dashboard says **LLM STOPPED** and starts nothing — deliberately, so no scan is
run that could never be triaged.

### Verify

```bash
systemctl is-active keikan-web keikan-worker keikan-update.path
curl -fsS http://127.0.0.1:8765/healthz
curl -fsS http://127.0.0.1:8765/ | grep -o 'llm \(ready\|not configured\)' | head -1
sudo -u keikan env KEIKAN_DB=/var/lib/keikan/state.db \
  /opt/keikan/.venv/bin/python -m keikan doctor
```

- `database`, `ast-grep`, `sandbox`, `memory cap`, `disk` must be `ok`; `gitleaks` is
  optional. `memory cap` is `ok` because `keikan-worker.service`'s `MemoryMax=300M`
  covers the worker tree when `systemd-run --scope` is not available to a non-root
  service.
- `doctor`'s `llm` row reads the *calling shell's* environment, not the unit's: run it
  with the key exported if you want it green. The dashboard line above is the real
  check (`llm ready` means the deployed service has the key).
- `worker` must be `up` within a few seconds of `enable --now`. If it shows "last seen",
  read `journalctl -u keikan-worker -n 50`.

For any manual command, pass the database explicitly or export it in your shell:

```bash
export KEIKAN_DB=/var/lib/keikan/state.db
sudo -u keikan -E /opt/keikan/.venv/bin/python -m keikan doctor
```

### Installing with an agent

The block above is non-interactive apart from `sudo` and one secret. An installer should
ask the operator for `OPENCODE_API_KEY`; leaving a placeholder in `/etc/keikan/env` is
worse than leaving it empty, because the gate would see a key, start scans, and every
call would fail with 401.

- Assume a **fresh** box. If `/opt/keikan` already exists, inspect it instead of cloning
  over it, and do not overwrite `/var/lib/keikan/state.db`.
- Ubuntu 24.04 is the tested target; check `python3 -V` is 3.12+. Debian 12 is not.
- Never set `sandbox.backend=local` or `sandbox.allow_local=true` on the VM.
- Install is done when the three units are `active`, `/healthz` returns `"ok":true`, the
  dashboard says `llm ready`, and `doctor` reports `sandbox bwrap - rootfs ready`.
- A fresh database has **unlimited** spend windows (`llm.limit_*` = 0). Tell the operator
  to set `0.5 / 1 / 2` on `/config` before leaving it alone.

Add a 2 GB swapfile first. Without it the box will OOM-kill the dashboard the moment a
scanner misbehaves, and you will not be able to SSH in to find out why.

```bash
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

Reach it over Tailscale; the service binds loopback only on purpose.

```bash
# on the VM, publish the loopback port to your tailnet
sudo tailscale serve --bg 8765
# ...or from your laptop, without exposing anything:
ssh -N -L 8765:127.0.0.1:8765 root@<vm>
```

Three things about `serve` that are not obvious, and each of them fails in a way that
looks like keikan is broken:

- **`serve` is not `funnel`.** `serve` puts the port on your tailnet only; `funnel` is
  the one that publishes to the public internet. Never use `funnel` here — keikan has no
  login, so the tailnet is the entire access-control story.
- **`--bg 8765` needs HTTPS certificates.** It serves on `:443` and provisions a cert
  first. With MagicDNS or HTTPS certificates off in the admin console, `CertDomains` is
  empty in `tailscale status --json` and the command **hangs with no output** instead of
  failing. Either enable both, or serve plain HTTP over the tailnet:

  ```bash
  sudo tailscale serve --bg --http=80 8765
  ```

  This is still encrypted: it is HTTP *inside* the WireGuard tunnel, and the listener
  stays bound to `tailscale0`, so nothing appears on the public interface.
- **Reach it by MagicDNS name, not by IP.** `serve` routes on the `Host` header, so
  `http://100.x.y.z/` answers `404 page not found` while
  `http://<node>.<tailnet>.ts.net/` works. That 404 comes from `tailscaled`, not from
  keikan — the dashboard is fine.

The serve config lives in tailscaled's state, so it comes back on its own after a restart
with no unit file involved. Undo with `tailscale serve --http=80 off`.

### First run

1. Open the dashboard (`http://<node>.<tailnet>.ts.net/` — the MagicDNS name, not the
   tailnet IP — or `http://127.0.0.1:8765` over the tunnel).
   The top bar has two icon switches: **radar** is the recon agent, **file + magnifier**
   is the scan queue. Green is running, red is stopped, yellow means the LLM block stops
   it — hover for the reason (missing key or spent window).
2. **Config → LLM**: set `llm.limit_5h_usd`, `llm.limit_daily_usd`, `llm.limit_weekly_usd`
   to what you are willing to spend (a sane start is `0.5 / 1 / 2`; `0` means unlimited,
   and hitting one stops the whole pipeline rather than producing untriageable scans).
   Each window is a cycle that starts at its first call (daily = 24h from that call);
   hitting the cap holds only until that cycle ends, not for a fresh 24h from the limit
   hit. The Tokens page shows the same cycle spend the gate uses, with a relative reset
   time under the table, and its **reset limit** dropdown starts a fresh cycle for just
   the chosen 5-hour / daily / weekly row (call history is kept for audit).
3. **Config → Recon**: `recon.min_stars`, `recon.languages`, and `recon.instructions` —
   free text appended to the recon system prompt, e.g. *"prioritise lower-star repos
   that look like internal tooling; skip anything already popular"*. Hard limits
   (`recon.max_added`, allowed languages, github.com only) still win.
4. Either wait for the hourly recon pass when the queue is empty, or force one now with
   `sudo -u keikan -E /opt/keikan/.venv/bin/python -m keikan recon`, or paste
   `owner/repo` into the add bar on **Queue**. The pump starts the top item within 5 s
   and the worker picks it up (watch `journalctl -u keikan-worker -f`).
5. Before spending anything, you can burn in the deterministic half with
   **Config → `triage.enabled = false`**: ast-grep and gitleaks still run, no LLM call is
   made, and the queue is allowed to start even without a key.
6. **Config → Review**: `review.enabled` defaults on and runs the separate source-review
   pass after every scanner candidate has a verdict. It follows Cloudflare's
   unit-review workflow: a deterministic planner splits reviewable code and
   configuration files into non-overlapping units (`work/review-plan.json`). It excludes
   translation JSON under `lang/` directories, bundled third-party `libs/`, test/spec
   and fixture files, pure data tables, vendored/generated trees, docs and lockfiles;
   every exclusion is recorded with a reason. One independent reviewer reads each unit
   completely, with prompts that keep it inside its unit, prefer `read`/`grep`/`ast_grep`
   over shell exploration and stop once its two passes and notes are done. A coverage
   ledger (`work/review-coverage.md` / `review-coverage.json`) records every unit and
   reports files reviewed from `done` units only. After
   all units are done, a cross-unit pass resolves leads and checks cross-file defects;
   it reads `work/triage-results.json` / `work/review-findings.json` and the per-unit
   notes instead of repeating unit work. Review runs offline and resumes unfinished
   unit/cross-unit sessions after budget stops. `review.instructions` steers its risk
   priorities; `review.unit_max_files` / `review.unit_max_bytes` (default 12 / 96000)
   size the units as a partition, not a work cap; `agent.max_subagents` (default 2)
   sets concurrent reviewers (0 runs review units sequentially and disables triage
   delegation). Step and wall-clock limits default to 0 (unlimited) for recon,
   verification, review and subagents; set `agent.max_steps` / `agent.max_seconds` /
   `recon.max_steps` only if you want a per-session cap, and note the build resets
   old default-owned values to 0. Context compaction triggers at
   `agent.context_tokens` (default 600000; 0 = off) and keeps the newest
   `agent.compact_keep_tokens` (default 15000) verbatim. The dollar windows remain the
   real brake.

### Memory

`keikan-worker.service` is capped at `MemoryMax=300M`, which covers the worker **and**
every child it spawns (bwrap, ast-grep, the agent shell). If a `systemd-run --scope`
probe succeeds, the sandbox gets its own cap instead. Either way the worker refuses to
start a scan when `MemAvailable` drops below 220 MB.

Disk is the other half of the budget. The base rootfs is ~350 MB; every job copies it into
`worker.job_dir` and deletes it at the end (a job budget-parked at the triage or review
checkpoint keeps it until it resumes, so scans and copies are not repeated), and `scan.cache_dir` holds checkouts up to
`scan.cache_cap_mb`. Both are relative to the directory holding `state.db`, i.e.
`/var/lib/keikan/jobs` and `/var/lib/keikan/cache/repos` on the VM. The copy is refused
below `sandbox.min_free_mb` (1500 MB), so leave that much headroom on that partition — if
it ever runs out, triage loses its shell but keeps read/grep/ast_grep/write/edit and the
job still finishes.

## Updating

keikan updates itself. Every `update.interval_minutes` (default 60) the dashboard fetches
`origin/main` without touching the working tree; when HEAD is behind, every page grows a
banner with the two commits. **update & restart** writes
`/var/lib/keikan/update.request`, which `keikan-update.path` hands to the root unit
`keikan-update.service`. That unit:

1. stops the worker and the dashboard (nothing runs old code while files move),
2. runs `keikan update --apply` as `keikan`: refuses a dirty checkout, pulls
   fast-forward-only, reinstalls `requirements.txt` when it changed, applies migrations,
3. hands every in-flight job back to `queued` with its position and attempt count intact,
4. starts both services again — also when the update failed, so the old commit returns.

```bash
sudo systemctl status keikan-update.path     # enabled during the deploy step
sudo journalctl -u keikan-update -n 50       # why an update was refused
/opt/keikan/.venv/bin/python -m keikan update   # check without applying (JSON-ish)
```

`update.auto_apply=true` skips the click; `update.enabled=false` stops the check. The
request file is only a trigger: the updater re-resolves the branch from the remote, so a
forged request cannot install anything that is not already on GitHub. Local edits are
refused, never reset.

**Installing this on a box that predates it is a one-time manual step:** copy
`ops/keikan-update.{service,path}`, add the `ReadWritePaths=/opt/keikan/.git` line to
`keikan-web.service`, `daemon-reload`, then `systemctl enable --now keikan-update.path`.
From then on the banner can update the code that implements the banner.

The manual path is the same work without the path unit:

```bash
sudo systemctl stop keikan-web keikan-worker
sudo -u keikan env KEIKAN_DB=/var/lib/keikan/state.db \
  /opt/keikan/.venv/bin/python -m keikan update --apply
sudo systemctl start keikan-web keikan-worker
sudo journalctl -u keikan-worker -f
```

The web unit also runs `python -m keikan init` in `ExecStartPre`, so a plain
`git pull && systemctl restart` still applies pending migrations. Migrations are additive
and tracked in `schema_meta`.

**Upgrading from the 2026-12-09 build:** verdict values changed from
`reachable`/`unreachable` to `true`/`false`/`uncertain` and the initial schema was
edited in place rather than migrated. Recreate the state database and let keikan refill
it: stop both services, move `/var/lib/keikan/state.db*` aside (or delete them), keep
`/etc/keikan/env`, then `systemctl start keikan-web keikan-worker` (the web unit runs
`ExecStartPre` `init`; or run `keikan init` by hand). Old `var/` job dirs and the repo
cache can stay.

## What the dashboard does

| Page | State |
|---|---|
| Overview | counts, both lanes, runtime strip (worker / LLM / ast-grep / sandbox / disk), event feed |
| Queue | two boards, drag or arrow reorder, icon actions, `recon now` button; collapsed Finished (finding counts + one requeue) above Deferred and Removed |
| Target | jobs, findings, recon signals (advisory, bounty + bounty detail / "no bounty"), one timeline of scan + LLM + shell activity |
| Findings | filter by triage / severity / capability |
| Finding | severity, verdict, the agent's write-up, evidence citations, snippet, verdict history |
| Tokens | per-window spend/limits with a per-row reset dropdown and relative reset times, plus per-day and per-job spend |
| Config | edit any key as JSON, validated before it is stored |
| Extensions | register skills / tools / MCP servers, enable or disable |

Queue semantics: the **Prioritized Queue** owns the single scan slot, and the running item
is always its top row (`▶`). **Play** moves a target to the top and preempts; **pause** hands
the slot to the next item, leaving the paused one at `#1`; **pin** appends to the bottom of
the prioritized lane without starting anything; **archive** keeps a target as a candidate
without scheduling it. Global pause is the only state with nothing running.

## Not implemented yet

- `osv-scanner` (dependency CVEs) — the pipeline records a skipped scanner, so it is one
  branch in `worker/scanners.py`.
- Skills/tools content: the `extensions` table and UI exist, but skill markdown is not yet
  injected into agent prompts and MCP servers are not launched from that table.
- Backups, log rotation, metrics. See DESIGN.md §13.

## License

AGPL-3.0-only — see [LICENSE](LICENSE).

keikan runs as a network service, so the AGPL's §13 clause is the point: if you modify it
and let other people use it over a network, they are entitled to your modified source.

The bundled ast-grep rules under `keikan/rules/` are original to this project and carry the
same licence. Third-party components keep their own: ast-grep (MIT), Starlette (BSD-3),
uvicorn (BSD-3), Jinja2 (BSD-3), httpx (BSD-3), SQLite (public domain), Feather (MIT) and
Lucide (ISC) for the dashboard icons, and **OpenCode** (anomalyco/opencode, MIT) for the
background subagent/`task` tool design in `keikan/agent/subagents.py` and the
file/shell tool design in `keikan/agent/tools.py` — see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

`.opencode/skills/` vendors [Agent Skills](https://github.com/addyosmani/agent-skills) by
Addy Osmani (MIT) as process guides for coding agents. They are documentation, not part of
the running program; the licence and the exact upstream commit are recorded in
`.opencode/skills/UPSTREAM`. `AGENTS.md` is the project's working agreement for agents.
