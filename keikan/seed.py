"""Demo data, so the dashboard can be shaped before the worker exists.

This is disposable: `python -m keikan seed-demo --reset` is safe to re-run.

The prioritised queue holds the running job on purpose: that is the invariant the
scheduler enforces in queue.enforce_priority, so the seed must not contradict it.
"""

from __future__ import annotations

import json
import random
import sqlite3
import time

from . import config as cfg

DAY = 86_400_000
NOW = int(time.time() * 1000)


def _target(host, owner, repo, language, stars, size_kb, lic, **kw) -> dict:
    return {
        "host": host,
        "owner": owner,
        "repo": repo,
        "url": f"https://{host}/{owner}/{repo}",
        "language": language,
        "stars": stars,
        "size_kb": size_kb,
        "license_spdx": lic,
        "default_branch": kw.pop("branch", "main"),
        **kw,
    }


TARGETS = [
    _target("github.com", "django", "django", "python", 79_000, 92_000, "BSD-3-Clause",
            lane="agent", score=172.4, has_advisory=1,
            advisory_ids=json.dumps(["GHSA-2024-9c3f", "CVE-2024-27351"]),
            signal_json=json.dumps({"source": "github_advisories", "matches": 2}),
            score_json=json.dumps({"bounty": 0, "advisory": 40, "freshness": 24.1,
                                   "reach": 20, "language": 15, "cost": -18.7, "repeat": 0},
                                  indent=1)),
    _target("github.com", "grafana", "grafana", "go", 63_000, 410_000, "AGPL-3.0",
            lane="user", score=151.8, has_advisory=1, bounty_source="hackerone",
            bounty_max_usd=5_000, bounty_detail="HackerOne programme for Grafana Labs. In scope: grafana/grafana (critical/high impact). Reward range depends on severity; verified via the public programme page.", advisory_ids=json.dumps(["CVE-2024-9264"]),
            score_json=json.dumps({"bounty": 100, "advisory": 40, "freshness": 18.2,
                                   "reach": 19, "language": 15, "cost": -40.4, "repeat": 0},
                                  indent=1)),
    _target("github.com", "nodejs", "undici", "javascript", 6_300, 14_200, "MIT",
            lane="agent", score=118.9, has_advisory=1,
            advisory_ids=json.dumps(["GHSA-2024-h2x8"]),
            score_json=json.dumps({"bounty": 0, "advisory": 40, "freshness": 25,
                                   "reach": 12, "language": 15, "cost": -5, "repeat": 0},
                                  indent=1)),
    _target("github.com", "strapi", "strapi", "javascript", 62_000, 260_000, "MIT",
            lane="agent", score=96.2, bounty_source="huntr", bounty_max_usd=1_200,
            bounty_detail="Huntr bug bounty for Strapi. In scope: Strapi core packages and plugins; rewards up to $1,200 for high-impact findings.",
            score_json=json.dumps({"bounty": 82, "advisory": 0, "freshness": 22,
                                   "reach": 19, "language": 15, "cost": -41.8, "repeat": 0},
                                  indent=1)),
    _target("github.com", "spring-projects", "spring-boot", "java", 74_000, 180_000, "Apache-2.0",
            lane="agent", score=88.5, bounty_source="hackerone", bounty_max_usd=2_000,
            bounty_detail="HackerOne programme for VMware Tanzu / Spring. In scope: spring-projects/spring-boot and Spring Framework; rewards up to $2,000 for verified reports.",
            score_json=json.dumps({"bounty": 88, "advisory": 0, "freshness": 16,
                                   "reach": 19, "language": 0, "cost": -34.5, "repeat": 0},
                                  indent=1)),
    _target("github.com", "gin-gonic", "gin", "go", 78_000, 22_000, "MIT",
            lane="agent", score=71.3, has_advisory=1,
            advisory_ids=json.dumps(["CVE-2023-26125"]),
            score_json=json.dumps({"bounty": 0, "advisory": 40, "freshness": 9,
                                   "reach": 20, "language": 15, "cost": -12.7, "repeat": 0},
                                  indent=1)),
    _target("github.com", "rust-lang", "cargo", "rust", 12_400, 78_000, "MIT OR Apache-2.0",
            lane="agent", score=54.0, bounty_source="hackerone", bounty_max_usd=800,
            bounty_detail="HackerOne programme for the Rust project. In scope: rust-lang/cargo and the Rust toolchain; rewards up to $800 for memory-safety/security bugs.",
            score_json=json.dumps({"bounty": 76, "advisory": 0, "freshness": 21,
                                   "reach": 14, "language": 0, "cost": -57, "repeat": 0},
                                  indent=1)),
    _target("github.com", "ansible", "ansible", "python", 62_000, 210_000, "GPL-3.0",
            lane="agent", score=61.1, has_advisory=1,
            advisory_ids=json.dumps(["CVE-2024-9902"]),
            deferred_at=NOW - 2 * DAY,
            score_json=json.dumps({"bounty": 0, "advisory": 40, "freshness": 12,
                                   "reach": 19, "language": 15, "cost": -24.9, "repeat": 0},
                                  indent=1)),
    _target("github.com", "caddyserver", "caddy", "go", 59_000, 31_000, "Apache-2.0",
            lane="agent", score=43.7,
            score_json=json.dumps({"bounty": 0, "advisory": 0, "freshness": 20,
                                   "reach": 19, "language": 15, "cost": -10.3, "repeat": 0},
                                  indent=1)),
    _target("github.com", "vercel", "next.js", "javascript", 128_000, 480_000, "MIT",
            lane="agent", score=38.2,
            score_json=json.dumps({"bounty": 0, "advisory": 0, "freshness": 25,
                                   "reach": 20, "language": 15, "cost": -21.8, "repeat": 0},
                                  indent=1)),
]

FINDINGS = [
    # (rule, capability, severity, path, line, message, triage)
    ("py-eval", "rce", "high",
     "django/db/models/expressions.py", 412, "eval() on a value derived from model metadata", "true"),
    ("py-subprocess-shell", "rce", "medium",
     "django/core/management/commands/dbshell.py", 61, "shell=True in subprocess call", "true"),
    ("py-sql-concat", "sqli", "critical",
     "django/db/backends/utils.py", 103, "SQL built with string concatenation", "true"),
    ("py-pickle-loads", "deserialization", "medium",
     "django/contrib/sessions/backends/base.py", 88, "unsafe deserialization of session payload", "uncertain"),
    ("py-hashlib-md5", "weak-crypto", "low",
     "django/utils/crypto.py", 44, "MD5 used for security-relevant hashing", "false"),
    ("py-tempfile-mktemp", "race", "info",
     "django/test/utils.py", 212, "tempfile.mktemp is racy; use NamedTemporaryFile", "false"),
]

SECRETS = [
    ("gitleaks.generic-api-key", "secret", "high", "tests/fixtures/settings.py", 27,
     "generic api key in test fixture", "false"),
    ("gitleaks.private-key", "secret", "critical", "docs/conf.py", 118,
     "RSA private key block committed", "true"),
]

OSV = [
    ("osv.GHSA-2024-9c3f", "dependency", "high", "requirements/pyproject.toml", 34,
     "sqlparse < 0.5.0 — SQL injection via crafted input", "true"),
    ("osv.CVE-2024-27351", "dependency", "medium", "requirements/pyproject.toml", 41,
     "Django 4.2.x — ReDoS in strip_tags()", "uncertain"),
]


def _wipe(conn: sqlite3.Connection) -> None:
    # Children before parents: shell_audit.job_id references jobs (no cascade), so it
    # must go before jobs or the delete fails on any DB that has run the agent.
    for table in (
        "triage_verdicts", "findings", "scan_runs", "llm_calls", "shell_audit", "jobs",
        "targets", "commands", "config", "extensions", "recon_runs", "rate_buckets",
        "notifications", "events", "repo_cache", "workers",
    ):
        conn.execute(f"DELETE FROM {table}")
    # A demo reset is not an update request: clear the banner state and the trigger
    # file, or the next `seed-demo` would leave the pump gated behind a phantom update.
    try:
        conn.execute(
            "UPDATE update_state SET checked_at = NULL, local_sha = NULL, remote_sha = NULL, "
            "behind = 0, phase = NULL, detail = NULL, error = NULL, requested_at = NULL, "
            "requested_by = NULL")
    except sqlite3.OperationalError:   # pre-migration database
        pass
    from . import update

    update.request_file(conn).unlink(missing_ok=True)


def seed_demo(conn: sqlite3.Connection, reset: bool = False) -> dict:
    random.seed(7)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if reset:
            _wipe(conn)
        elif conn.execute("SELECT COUNT(*) AS n FROM targets").fetchone()["n"]:
            conn.execute("ROLLBACK")
            return {"skipped": "database already has targets; use --reset"}

        positions = {"user": 0, "agent": 0}
        for t in TARGETS:
            conn.execute(
                """
                INSERT INTO targets (host, owner, repo, url, default_branch, language, size_kb,
                                     stars, license_spdx, has_advisory, advisory_ids, bounty_source,
                                     bounty_max_usd, bounty_detail, signal_json, state, lane, position,
                                     deferred_at, score, score_json, first_seen, last_seen, pushed_at)
                VALUES (:host, :owner, :repo, :url, :default_branch, :language, :size_kb,
                        :stars, :license_spdx, :has_advisory, :advisory_ids, :bounty_source,
                        :bounty_max_usd, :bounty_detail, :signal_json, 'active', :lane, :position,
                        :deferred_at, :score, :score_json, :first_seen, :last_seen, :pushed_at)
                """,
                {
                    "host": t["host"], "owner": t["owner"], "repo": t["repo"], "url": t["url"],
                    "default_branch": t["default_branch"], "language": t["language"],
                    "size_kb": t["size_kb"], "stars": t["stars"], "license_spdx": t["license_spdx"],
                    "has_advisory": t.get("has_advisory", 0),
                    "advisory_ids": t.get("advisory_ids"),
                    "bounty_source": t.get("bounty_source"),
                    "bounty_max_usd": t.get("bounty_max_usd"),
                    "bounty_detail": t.get("bounty_detail"),
                    "signal_json": t.get("signal_json"),
                    "lane": t["lane"],
                    "position": positions[t["lane"]],
                    "deferred_at": t.get("deferred_at"),
                    "score": t["score"],
                    "score_json": t.get("score_json"),
                    "first_seen": NOW - random.randint(2, 40) * DAY,
                    "last_seen": NOW - random.randint(1, 90) * 60_000,
                    "pushed_at": NOW - random.randint(1, 40) * DAY,
                },
            )
            positions[t["lane"]] += 1

        ids = {r["repo"]: r["id"] for r in conn.execute("SELECT id, repo FROM targets")}

        # A paused run belongs at the head of the prioritized queue (same rule as
        # queue.pause_target), so the demo state matches what the UI would produce.
        conn.execute(
            "UPDATE targets SET lane = 'user', position = "
            "(SELECT COALESCE(MIN(position), 1) - 1 FROM targets "
            " WHERE lane = 'user' AND state = 'active') "
            "WHERE id = ?",
            (ids["caddy"],),
        )

        # --- a completed django scan -------------------------------------
        cur = conn.execute(
            """
            INSERT INTO jobs (target_id, commit_sha, state, priority, attempts, branch,
                              committed_at, token_budget, tokens_used, created_at, started_at, finished_at)
            VALUES (?, ?, 'done', 172.4, 1, 'main', ?, 0, 18422, ?, ?, ?)
            """,
            (ids["django"], "b7e4f11c9a2d", NOW - 3 * DAY,
             NOW - 30 * DAY, NOW - 30 * DAY + 60_000, NOW - 30 * DAY + 640_000),
        )
        job_django = cur.lastrowid

        for tool, version, exit_code, dur, rss in (
            ("ast-grep", "0.38.1", 0, 41_000, 78_400),
            ("gitleaks", "8.21.2", 0, 12_400, 54_100),
            ("osv-scanner", "1.9.1", 0, 9_900, 61_800),
        ):
            conn.execute(
                """
                INSERT INTO scan_runs (job_id, tool, tool_version, exit_code, duration_ms,
                                       peak_rss_kb, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_django, tool, version, exit_code, dur, rss,
                 NOW - 2 * DAY + 120_000, NOW - 2 * DAY + 120_000 + dur),
            )

        for rule, cap, sev, path, line, msg, triage in FINDINGS:
            conn.execute(
                """
                INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line,
                                      message, fingerprint, triage_state, created_at)
                VALUES (?, 'ast-grep', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_django, rule, cap, sev, path, line, msg,
                 f"ast-grep:{rule}:{path}:{line}", triage, NOW - 2 * DAY + 200_000),
            )
        for rule, cap, sev, path, line, msg, triage in SECRETS:
            conn.execute(
                """
                INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line,
                                      message, fingerprint, triage_state, created_at)
                VALUES (?, 'gitleaks', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_django, rule, cap, sev, path, line, msg,
                 f"gitleaks:{rule}:{path}", triage, NOW - 2 * DAY + 210_000),
            )
        for rule, cap, sev, path, line, msg, triage in OSV:
            conn.execute(
                """
                INSERT INTO findings (job_id, tool, rule_id, capability, severity, path, line,
                                      message, fingerprint, triage_state, created_at)
                VALUES (?, 'osv-scanner', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (job_django, rule, cap, sev, path, line, msg,
                 f"osv:{rule}", triage, NOW - 2 * DAY + 220_000),
            )

        conn.execute(
            "UPDATE findings SET scan_severity = severity WHERE job_id = ?",
            (job_django,),
        )

        # stage-2 verdict on the most interesting finding
        confirmed = conn.execute(
            "SELECT id FROM findings WHERE triage_state = 'true' ORDER BY id LIMIT 1"
        ).fetchone()
        if confirmed:
            conn.execute(
                """
                INSERT INTO triage_verdicts (finding_id, stage, model, verdict, confidence,
                                             reason, evidence, created_at)
                VALUES (?, 2, 'opencode-go/deepseek-v4.1-flash', 'true', 0.82, ?, ?, ?)
                """,
                (confirmed["id"],
                 "Value reaches eval() from the expression resolver, which is called on "
                 "queryset annotations built from user-supplied dict keys.",
                 json.dumps([{"path": "django/db/models/query.py", "line": 1240,
                              "note": "annotation kwargs come from the request"},
                             {"path": "django/db/models/expressions.py", "line": 412,
                              "note": "eval() sink"}]),
                 NOW - 2 * DAY + 235_000),
            )
            conn.execute(
                """
                UPDATE findings SET confidence = 0.82, cwe = 'CWE-95',
                       confirmed_at = ?,
                       snippet = ?,
                       detail = ?,
                       repro = ?,
                       evidence = ?
                WHERE id = ?
                """,
                (NOW - 2 * DAY + 230_000,
                 "                    return eval(node, {}, self._expr_cache)\n",
                 "## Attack path\n\n"
                 "1. `QuerySet.annotate(**kwargs)` accepts the caller's keyword names and "
                 "forwards them to `Expression.resolve()`.\n"
                 "2. Any view passing `request.GET` through as annotation kwargs makes the "
                 "key attacker-controlled.\n"
                 "3. `resolve()` falls back to `eval()` for non-identifier lookups.\n\n"
                 "A request such as `?x=__import__('os').system('id')` reaches the sink with "
                 "no sanitizer in between. The `assert` guard two frames up is compiled out "
                 "under `python -O`, which is how the production image runs.\n\n"
                 "## Fix\n\n"
                 "Reject annotation keys that are not valid identifiers before resolving "
                 "them, and replace the `eval` fallback with an explicit lookup table.\n",
                 json.dumps([
                     "Start the app with `python manage.py runserver`.",
                     "Add a view that forwards the query string: "
                     "`Model.objects.annotate(**request.GET.dict())`.",
                     "Request `/?x=__import__('os').system('id')` and evaluate the queryset.",
                     "Expected: the response contains the output of `id` (e.g. `uid=0(root)`) "
                     "instead of a FieldError.",
                 ]),
                 json.dumps([{"path": "django/db/models/query.py", "line": 1240,
                              "note": "annotation kwargs come from the request"},
                             {"path": "django/db/models/expressions.py", "line": 412,
                              "note": "eval() sink"}]),
                 confirmed["id"]),
            )

        # --- a running grafana scan --------------------------------------
        # --- the prioritized target's job: queued, the pump claims it on startup ---
        job_grafana = conn.execute(
            """
            INSERT INTO jobs (target_id, commit_sha, state, priority, attempts,
                              branch, committed_at, token_budget, tokens_used, created_at)
            VALUES (?, ?, 'queued', 151.8, 1, 'dev', ?, 0, 3100, ?)
            """,
            (ids["grafana"], "9f21ab04e7c1", NOW - 1 * DAY, NOW - 4 * 60_000),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO scan_runs (job_id, tool, tool_version, exit_code, duration_ms,
                                   peak_rss_kb, started_at, finished_at)
            VALUES (?, 'ast-grep', '0.38.1', 0, 128_000, 86_200, ?, ?)
            """,
            (job_grafana, NOW - 150_000, NOW - 22_000),
        )

        # --- a failed undici scan ----------------------------------------
        conn.execute(
            """
            INSERT INTO jobs (target_id, commit_sha, state, priority, attempts, branch,
                              committed_at, token_budget, created_at, started_at, finished_at, last_error)
            VALUES (?, ?, 'failed', 118.9, 3, 'main', ?, 0, ?, ?, ?, ?)
            """,
            (ids["undici"], "1c88d0ab912f", NOW - 5 * DAY, NOW - 3 * DAY, NOW - 3 * DAY + 5_000,
             NOW - 3 * DAY + 42_000, "fetch: HTTP 404 for tarball (branch renamed to main)"),
        )

        # A failed run parks the target in Deferred instead of leaving a retry-less row
        # in the queue (DESIGN §6: failed after N attempts -> deferred, not ignored).
        conn.execute(
            "UPDATE targets SET deferred_at = ? WHERE id = ?",
            (NOW - 3 * DAY, ids["undici"]),
        )

        # --- a paused scan, to show play/pause + commit metadata ---------
        conn.execute(
            """
            INSERT INTO jobs (target_id, commit_sha, state, priority, attempts, branch,
                              committed_at, paused_at, paused_by, token_budget, created_at, started_at)
            VALUES (?, ?, 'scanning', 43.7, 1, 'main', ?, ?, 'user', 0, ?, ?)
            """,
            (ids["caddy"], "4a1f9c07e3b2", NOW - 6 * DAY, NOW - 40 * 60_000,
             NOW - 3 * 3_600_000, NOW - 2 * 3_600_000),
        )

        # --- queued strapi job, commit not yet resolved -------------------
        conn.execute(
            """
            INSERT INTO jobs (target_id, commit_sha, state, priority, token_budget, created_at)
            VALUES (?, '', 'queued', 96.2, 0, ?)
            """,
            (ids["strapi"], NOW - 30 * 60_000),
        )

        # --- token usage across three days -------------------------------
        for day_offset, model, purpose, count in ((2, "deepseek-v4.1-flash", "triage-l1", 11),
                                                  (2, "deepseek-v4.1-flash", "triage-l2", 3),
                                                  (1, "deepseek-v4.1-flash", "triage-l1", 6),
                                                  (0, "deepseek-v4.1-flash", "triage-l1", 4)):
            for _ in range(count):
                tin = random.randint(900, 2_400) if purpose == "triage-l1" else random.randint(7_000, 16_000)
                tout = random.randint(90, 260) if purpose == "triage-l1" else random.randint(400, 1_100)
                cache_read = random.randint(0, tin // 2)
                cache_write = random.randint(0, tin // 8)
                conn.execute(
                    """
                    INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out,
                                           tokens_cached, tokens_cached_write, cost_usd,
                                           latency_ms, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (job_django, purpose, model, tin, tout, cache_read, cache_write,
                     round((tin * 0.14 + tout * 0.28 + cache_read * 0.03
                            + cache_write * 0.14) / 1_000_000, 6),
                     random.randint(700, 4_800),
                     NOW - day_offset * DAY - random.randint(0, 8) * 3_600_000),
                )

        # Demo spend limits, so the tokens page has something to show a bar against.
        for key, value in (("llm.limit_5h_usd", 0.50),
                           ("llm.limit_daily_usd", 1.00),
                           ("llm.limit_weekly_usd", 2.00)):
            conn.execute(
                "INSERT INTO config (key, value, updated_by) VALUES (?, ?, 'demo') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

        # --- events -------------------------------------------------------
        for kind, actor, data, minutes in (
            ("recon.run", "recon", {"source": "github_advisories", "found": 14, "added": 3}, 42),
            ("job.enqueued", "user", {"target_id": ids["strapi"]}, 30),
            ("scan.finished", "worker", {"job_id": job_grafana, "tool": "ast-grep", "findings": 0}, 1),
            ("triage.budget", "worker", {"job_id": job_django, "tokens_used": 18_422}, 300),
            ("job.failed", "worker", {"job_id": 3, "error": "HTTP 404 for tarball"}, 4_300),
            ("target.deferred", "user", {"target_id": ids["ansible"], "days": 5}, 5_000),
            ("target.added", "recon", {"repo": "caddy/caddy"}, 6_000),
        ):
            conn.execute(
                "INSERT INTO events (kind, actor, level, data, ts) VALUES (?, ?, ?, ?, ?)",
                (kind, actor, "info", json.dumps(data), NOW - minutes * 60_000),
            )

        for kind, name, spec in (
            ("skill", "cve-report", json.dumps({
                "description": "Draft a CVE-style advisory from a true finding.",
                "file": "agent/skills/cve-report.md", "tools": ["findings_query"],
            })),
            ("tool", "cve-lookup", json.dumps({
                "description": "Look up a CVE or GHSA id.",
                "entrypoint": "keikan.agent.tools.cve:lookup",
                "schema": {"type": "object", "properties": {"id": {"type": "string"}},
                           "required": ["id"]},
            })),
            ("mcp", "github", json.dumps({
                "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                "env": {"GITHUB_TOKEN": "from-file:/etc/keikan/github.token"},
                "allowlist": True,
            })),
            ("skill", "triage-strict", json.dumps({
                "description": "Extra rules for judging reachability.",
                "file": "agent/skills/triage-strict.md", "tools": [],
            })),
        ):
            conn.execute("INSERT INTO extensions (kind, name, spec) VALUES (?, ?, ?)", (kind, name, spec))

        conn.execute(
            "INSERT INTO recon_runs (source, started_at, finished_at, found, added) VALUES (?, ?, ?, ?, ?)",
            ("github_advisories", NOW - 45 * 60_000, NOW - 42 * 60_000, 14, 3),
        )
        conn.execute("INSERT INTO rate_buckets (key, tokens) VALUES ('github.search', 11.0)")

        # A live worker row: the dashboard strip is the first thing you look at, and a
        # demo that always says "worker never started" teaches you to ignore it.
        conn.execute(
            "INSERT INTO workers (id, hostname, pid, version, started_at, last_seen, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("worker@demo:1", "keikan-demo", 1, "0.1.0", NOW - 3 * 3600_000,
             NOW - 4_000, "demo"),
        )

        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise

    cfg.seed_defaults(conn)
    # Report what actually committed, per lane. A silent no-op here once cost me a
    # confusing screenshot; the write is cheap to verify, the guessing is not.
    lanes = {
        r["lane"]: r["n"]
        for r in conn.execute(
            "SELECT lane, COUNT(*) AS n FROM targets "
            "WHERE state = 'active' AND deferred_at IS NULL GROUP BY lane"
        )
    }
    return {
        "targets": conn.execute("SELECT COUNT(*) AS n FROM targets").fetchone()["n"],
        "jobs": conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"],
        "findings": conn.execute("SELECT COUNT(*) AS n FROM findings").fetchone()["n"],
        "llm_calls": conn.execute("SELECT COUNT(*) AS n FROM llm_calls").fetchone()["n"],
        "user_lane": lanes.get("user", 0),
        "agent_lane": lanes.get("agent", 0),
        "deferred": conn.execute(
            "SELECT COUNT(*) AS n FROM targets WHERE deferred_at IS NOT NULL"
        ).fetchone()["n"],
    }
