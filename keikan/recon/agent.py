"""The recon agent.

The recon pass runs on its configured interval (default hourly) only when the scan
queue is empty, so it never competes with scanning for the single slot.

Two properties matter more than the model's taste:

* **Bounded.** `recon.max_added` caps growth per run. A recon agent that adds fifty
  targets a night builds a queue that will never drain, and an undrainable queue is
  indistinguishable from a broken one.
* **Explainable.** Every target carries `signal_json.reason` and a score. Six weeks
  later, "why is this repo here?" must have an answer that is not "the model said so".

The agent does not decide *when* to scan, and it never touches the prioritized lane.
It proposes; the operator and the pump dispose.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time

from .. import config as cfg
from .. import db, notify
from ..agent import Tools
from ..agent import loop as agent_loop
from ..agent.session import SessionStore
from ..events import log_event
from ..llm import BudgetStop, LLM, LLMError
from ..overview import overview
from ..queue import parse_repo
from . import github
from .mcp import McpClient, McpError

log = logging.getLogger("keikan.recon")

SYSTEM = """You are keikan's recon agent. keikan scans public repositories for \
vulnerabilities. You run every few hours to keep the agent queue supplied with \
repositories worth scanning. You never scan anything yourself and you never reorder \
the operator's prioritized queue.

What makes a repository worth scanning, in priority order:
1. **A live PAID bounty programme that covers this repository** - HackerOne, Bugcrowd, \
Immunefi, Intigriti, YesWeHack, Open Bug Bounty, Huntr, a paid vulnerability \
disclosure programme, or GitHub Security Advisories with rewards. Verify with \
`exa_search` and the programme/github pages that it is live and this repository is \
actually in scope. Bounty repositories come before everything else.
2. It handles untrusted input at a boundary: HTTP handlers, auth/session code, file or \
archive parsers, deserialisers, template engines, proxies, image/document converters, \
smart-contract external functions.
3. It is widely deployed or is a dependency of many projects (stars are a proxy).
4. It is actively maintained and pushed to recently.

What to avoid: awesome-lists, tutorials, books, dotfiles, mirrors and forks, archived \
repos, generated SDK stubs, infrastructure that is not code, and anything already in \
the queue. Do not add five repositories that are variants of the same project. If a \
repository has a confirmed live bounty, add it with the bounty fields. If it has no \
bounty programme, do not add it unless a specific advisory/exploit write-up names it. \
If you could not verify the bounty programme because exa_search failed or was \
rate-limited, you may still add a high-value attack-surface repository without any \
bounty fields, and must state the verification gap in the reason and summary. Prefer \
fewer high-value paid-bounty repos over padding the queue.

Bounty fields (this is how the bounty tag is added and the bounty detail is shown on \
the repo page):
- If the repository has a live bounty, you MUST pass `bounty_source` and \
`bounty_detail` to `add_target` (and `bounty_max_usd` when the reward cap is known). \
`bounty_detail` must contain the programme/platform, URL, in-scope assets or versions, \
reward range/notes, and how you verified it is live and in scope.
- If the repository has no bounty, omit all three bounty fields. Never invent a \
`bounty_source`; an expired or out-of-scope programme is not a bounty (put that \
context in the reason instead).
- Give live paid-bounty repositories a high `score` (0.8-1.0); lower-scored additions \
should be exceptional.

Method:
- Use `github_search` with precise queries. One good query beats five broad ones.
- Use `exa_search` for live bounty programmes, recent advisories, breach write-ups or \
"X vulnerability" news that names a project; then verify the project with `github_repo` \
before adding it.
- Record a concrete reason with every addition. "Popular" is not a reason. \
"Parses user-supplied ZIP archives" is.
- When the budget or the candidate list is exhausted, call `finish`.
"""

# Appended after the defaults so the operator can steer taste (which repos, which
# regions, which advisories) without a deploy. Hard limits — max_added, the star floor,
# languages, github.com only — stay in code and are stated again in the task.
STEERING = """

## Operator steering

The operator wrote the following for every recon pass. It takes precedence over the
general guidance above where the two disagree; the hard limits in the task (maximum
additions, star floor, languages, github.com only) still apply.
"""


def system_prompt(conf: dict) -> str:
    extra = str(conf.get("recon.instructions") or "").strip()[:4000]
    if not extra:
        return SYSTEM
    return f"{SYSTEM}{STEERING}\n\n{extra}"


def run(conn: sqlite3.Connection, worker: str | None = None, *,
        force: bool = False) -> dict:
    """Run one recon pass. ``force=True`` is the operator's `recon now`: it ignores
    ``recon.enabled`` for this single pass, so the radar switch can stay off."""
    started = time.time()
    conf = cfg.load(conn)
    model = str(conf.get("recon.model") or conf.get("llm.model") or "")
    run_id = conn.execute(
        "INSERT INTO recon_runs (source, model, started_at) VALUES ('agent', ?, ?)",
        (model, int(started * 1000)),
    ).lastrowid
    conn.commit()

    state = {"added": [], "seen": 0, "mcp": None}
    llm = LLM(conn, "recon", model=model)
    if not llm.configured:
        _finish(conn, run_id, started, state, error=llm.why_unavailable())
        return {"skipped": llm.why_unavailable()}

    try:
        tools = Tools()
        _register(conn, tools, llm, state, conf)
        snapshot = _snapshot(conn)
        task = _task(conn, snapshot, conf)
        system = system_prompt(conf)
        store = SessionStore(conn)
        session = store.create(
            purpose="recon", agent="recon", title=f"recon run {run_id}",
            model=getattr(llm, "model", model), system=system, task=task,
            metadata={"recon_run_id": run_id, "force": bool(force)},
        )
        result = agent_loop.run(
            llm, tools, system, task,
            max_steps=int(conf.get("recon.max_steps") or 0) or None,
            max_seconds=int(conf.get("agent.max_seconds") or 0) or None,
            finish_tool="finish",
            # The operator's recon switch is live: flipping it stops the pass at the
            # next step boundary, without waiting for the interval to come round.
            # An explicit `recon now` (force=True) is allowed while the switch is off.
            should_stop=None if force else (
                lambda: (None if bool(cfg.get(conn, "recon.enabled", True))
                         else "recon stopped by the operator")),
            session_store=store, session_id=session.id,
        )
        _finish(conn, run_id, started, state, summary=result.summary,
                error=result.error if result.stopped in ("error", "cancelled") else "")
        if state["added"]:
            notify.recon_added(conn, state["added"], result.summary)
            log_event(conn, "recon.added", "agent",
                            {"count": len(state["added"]), "repos": state["added"]})
        conn.commit()
        return {"added": state["added"], "steps": result.steps,
                "stopped": result.stopped, "summary": result.summary}
    except (LLMError, BudgetStop) as exc:
        _finish(conn, run_id, started, state, error=str(exc))
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - recon must never kill the worker
        log.exception("recon failed")
        _finish(conn, run_id, started, state, error=f"{type(exc).__name__}: {exc}")
        return {"error": str(exc)}
    finally:
        if state["mcp"] is not None:
            state["mcp"].close()
        llm.close()


def _finish(conn: sqlite3.Connection, run_id: int, started: float, state: dict, *,
            summary: str = "", error: str = "") -> None:
    # created_at is unixepoch()*1000, i.e. floored to the second; floor here too or a
    # call made in the same second as the start looks older than the run.
    since_ms = int(started) * 1000
    tokens = conn.execute(
        "SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS n FROM llm_calls "
        "WHERE purpose = 'recon' AND created_at >= ?", (since_ms,),
    ).fetchone()["n"]
    conn.execute(
        "UPDATE recon_runs SET finished_at = ?, found = ?, added = ?, tokens = ?, "
        "                      summary = ?, error = ? WHERE id = ?",
        (int(time.time() * 1000), int(state.get("seen") or 0), len(state.get("added") or []),
         int(tokens or 0), (summary or "")[:4000] or None, error[:1000] or None, run_id),
    )
    conn.commit()


# ---------------------------------------------------------------- context
def _snapshot(conn: sqlite3.Connection) -> dict:
    counts = overview(conn)
    def rows(lane: str) -> list[dict]:
        return [
            {"repo": f"{r['owner']}/{r['repo']}", "score": round(float(r["score"] or 0), 2),
             "language": r["language"]}
            for r in conn.execute(
                "SELECT owner, repo, score, language FROM targets "
                "WHERE state = 'active' AND lane = ? AND deferred_at IS NULL "
                "ORDER BY position, id LIMIT 12", (lane,))
        ]

    recent = [
        {"repo": f"{r['owner']}/{r['repo']}", "findings": r["n"], "true": r["true_count"],
         "when": r["finished_at"]}
        for r in conn.execute(
            """
            SELECT t.owner, t.repo, j.finished_at,
                   (SELECT COUNT(*) FROM findings f WHERE f.job_id = j.id) AS n,
                   (SELECT COUNT(*) FROM findings f WHERE f.job_id = j.id
                      AND f.triage_state = 'true') AS true_count
            FROM jobs j JOIN targets t ON t.id = j.target_id
            WHERE j.state = 'done' AND j.finished_at > unixepoch()*1000 - 3*86400000
            ORDER BY j.finished_at DESC LIMIT 10
            """
        )
    ]
    known = [f"{r['owner']}/{r['repo']}" for r in conn.execute(
        "SELECT owner, repo FROM targets WHERE state != 'ignored' ORDER BY id LIMIT 400")]
    return {
        "counts": {
            "prioritized": counts["user_lane"], "agent": counts["agent_lane"],
            "deferred": counts["deferred"], "scannable": counts["scannable"],
            "open_findings": counts["findings_open"],
            "true": counts["findings_true"],
        },
        "prioritized": rows("user"),
        "agent_queue": rows("agent"),
        "recent_finished": recent,
        "known": known,
        "github_search_budget": round(github.remaining(conn), 1),
    }


def _task(conn: sqlite3.Connection, snapshot: dict, conf: dict) -> str:
    languages = conf.get("recon.languages") or []
    lines = [
        "Current state:",
        json.dumps({k: snapshot[k] for k in ("counts", "prioritized", "agent_queue",
                                            "recent_finished", "github_search_budget")},
                   ensure_ascii=False, indent=1),
        "",
        "Repositories already known (never add these):",
        ", ".join(snapshot["known"][:300]) or "(none)",
        "",
        "Constraints for this run:",
        f"- add at most {int(conf.get('recon.max_added') or 8)} repositories",
        "- priority: live paid-bounty repositories where this repo is in scope come first; "
        "add a no-bounty repository when a specific advisory or exploit write-up names it, "
        "or when exa_search was unavailable/rate-limited so bounty status could not be "
        "verified (omit bounty fields and record the verification gap)",
        f"- minimum {int(conf.get('recon.min_stars') or 50)} stars unless there is a "
        "specific advisory or exploit write-up naming the project",
        f"- languages: {', '.join(languages) if languages else 'any'}",
        "- github.com only",
        "- the prioritized queue is the operator's; you only append to the agent queue",
        "",
        "Bounty bookkeeping on every `add_target` call:",
        "- has a live bounty -> MUST pass `bounty_source`, `bounty_detail` and (if known) "
        "`bounty_max_usd`; this adds the bounty tag and shows the detail on the repo page",
        "- no bounty -> omit all three bounty fields; the repo page will say 'no bounty' "
        "and no bounty tag is added",
        "",
        "Add targets with `add_target`, then `finish` with a summary.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- tools
def _register(conn: sqlite3.Connection, tools: Tools, llm: LLM, state: dict,
              conf: dict) -> None:
    min_stars = int(conf.get("recon.min_stars") or 0)
    max_added = int(conf.get("recon.max_added") or 8)
    languages = [str(x).lower() for x in (conf.get("recon.languages") or [])]

    def search(args: dict) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return json.dumps({"error": "query is required"})
        try:
            data = github.search(conn, query, int(args.get("per_page") or 15))
        except github.RateLimited as exc:
            return json.dumps({"error": str(exc), "remaining": round(github.remaining(conn), 1)})
        results = []
        known = _known(conn)
        for item in github.summarise(data, 30):
            state["seen"] += 1
            if item["archived"]:
                continue
            if min_stars and (item["stars"] or 0) < min_stars:
                continue
            if languages and (item["language"] or "").lower() not in languages:
                continue
            if item["repo"] in known:
                continue
            results.append(item)
        return json.dumps({"remaining": round(github.remaining(conn), 1),
                           "results": results[:20]}, ensure_ascii=False)

    def repo_info(args: dict) -> str:
        name = str(args.get("repo") or "").strip()
        try:
            data = github.repo(conn, name)
        except github.RateLimited as exc:
            return json.dumps({"error": str(exc)})
        shaped = github.shape_repo(data)
        shaped["already_known"] = shaped.get("repo") in _known(conn)
        return json.dumps(shaped, ensure_ascii=False)

    def exa(args: dict) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return json.dumps({"error": "query is required"})
        url = str(conf.get("recon.exa_mcp_url") or "")
        if not url:
            return json.dumps({"error": "recon.exa_mcp_url is not set"})
        try:
            if state["mcp"] is None:
                state["mcp"] = McpClient(url, name="exa")
            client: McpClient = state["mcp"]
            text = client.call("web_search_exa", {
                "query": query,
                "numResults": max(1, min(int(args.get("num_results") or 5), 10)),
                "objective": str(args.get("objective") or
                                 "find public GitHub repositories worth a security audit"),
            })
        except McpError as exc:
            state["mcp"] = None
            return json.dumps({"error": str(exc)})
        return text[:7000] or "(no content)"

    def add(args: dict) -> str:
        repo = str(args.get("repo") or "").strip()
        reason = str(args.get("reason") or "").strip()
        if not repo or not reason:
            return json.dumps({"error": "repo and reason are required"})
        if len(state["added"]) >= max_added:
            return json.dumps({"error": f"recon.max_added={max_added} reached for this run"})
        try:
            host, owner, name, url = parse_repo(repo)
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        if host != "github.com":
            return json.dumps({"error": "only github.com repositories are accepted"})
        existing = conn.execute(
            "SELECT id FROM targets WHERE host = ? AND owner = ? AND repo = ?",
            (host, owner, name)).fetchone()
        if existing:
            return json.dumps({"error": "already known", "target_id": existing["id"]})
        try:
            score = max(0.0, min(1.0, float(args.get("score") or 0.5)))
        except (TypeError, ValueError):
            score = 0.5
        bounty_source = str(args.get("bounty_source") or "").strip()[:80] or None
        bounty_detail = str(args.get("bounty_detail") or "").strip()[:4000] or None
        bounty_max: int | None = None
        raw_max = args.get("bounty_max_usd")
        if raw_max not in (None, ""):
            try:
                bounty_max = int(raw_max)
            except (TypeError, ValueError):
                return json.dumps({"error": "bounty_max_usd must be an integer (USD)"})
            if bounty_max <= 0:
                bounty_max = None
        if (bounty_max is not None or bounty_detail) and not bounty_source:
            return json.dumps({"error": "bounty_source is required when bounty_max_usd or "
                                        "bounty_detail is provided; omit all bounty fields "
                                        "when the repository has no bounty"})
        if not bounty_source:
            bounty_max = None
            bounty_detail = None
        signal = {"source": "recon", "reason": reason, "score": score,
                  "at": int(time.time() * 1000), "run": "agent"}
        if bounty_source:
            signal["bounty_source"] = bounty_source
        with db.tx(conn):
            position = conn.execute(
                "SELECT COUNT(*) AS n FROM targets WHERE lane = 'agent' AND state = 'active' "
                "AND deferred_at IS NULL AND score >= ?", (score,)).fetchone()["n"]
            conn.execute(
                "UPDATE targets SET position = position + 1 WHERE lane = 'agent' "
                "AND state = 'active' AND position >= ? AND deferred_at IS NULL", (position,))
            conn.execute(
                """
                INSERT INTO targets (host, owner, repo, url, state, lane, position, score,
                                     signal_json, language, stars, size_kb, default_branch,
                                     bounty_source, bounty_max_usd, bounty_detail)
                VALUES (?, ?, ?, ?, 'active', 'agent', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (host, owner, name, url, position, score, json.dumps(signal),
                 args.get("language"), args.get("stars"), args.get("size_kb"), None,
                 bounty_source, bounty_max, bounty_detail),
            )
            log_event(conn, "recon.target", "agent",
                      {"repo": f"{owner}/{name}", "reason": reason, "score": score,
                       "bounty": bool(bounty_source)})
        state["added"].append(f"{owner}/{name}")
        return json.dumps({"added": f"{owner}/{name}", "position": position,
                           "bounty": bool(bounty_source),
                           "remaining_slots": max_added - len(state["added"])})

    def finish(args: dict) -> str:
        return json.dumps({"ok": True, "summary": str(args.get("summary") or "")[:2000]})

    tools.add("github_search",
              "Search GitHub repositories. Announced budget is spent per call (10/min "
              "unauthenticated). Archived repos and repos below the configured star "
              "floor are filtered out before you see them.",
              {"query": {"type": "string",
                         "description": "GitHub search syntax, e.g. 'language:go http server stars:>500'"},
               "per_page": {"type": "integer"}},
              search, ["query"])
    tools.add("github_repo",
              "Fetch one repository's metadata to verify it exists, is maintained and "
              "not archived.",
              {"repo": {"type": "string", "description": "owner/repo"}},
              repo_info, ["repo"])
    tools.add("exa_search",
              "Search the web for advisories, incident write-ups and vulnerability "
              "news. Returns page content. Use it to find projects with a security "
              "history, then verify them with github_repo.",
              {"query": {"type": "string"},
               "objective": {"type": "string"},
               "num_results": {"type": "integer"}},
              exa, ["query"])
    tools.add("add_target",
              "Append a repository to the agent queue, ordered by score. Requires a "
              "concrete reason that will be visible on the target page. For a repo "
              "with a live paid bounty, pass bounty_source + bounty_detail (and "
              "bounty_max_usd if known); this adds the bounty tag. Omit all three "
              "bounty fields when the repo has no bounty.",
              {"repo": {"type": "string", "description": "owner/repo"},
               "reason": {"type": "string", "description": "why this is worth scanning"},
               "score": {"type": "number", "description": "0..1 priority; 0.8-1.0 for "
                                                          "live paid-bounty repos"},
               "language": {"type": "string"},
               "stars": {"type": "integer"},
               "size_kb": {"type": "integer"},
               "bounty_source": {"type": "string",
                                 "description": "programme/platform if in scope, e.g. "
                                                "hackerone, bugcrowd, immunefi, huntr; "
                                                "omit when there is no bounty"},
               "bounty_max_usd": {"type": "integer",
                                  "description": "maximum reward in USD if known"},
               "bounty_detail": {"type": "string",
                                 "description": "human-readable bounty details: programme "
                                                "and URL, in-scope assets, reward range, "
                                                "verification source/date"}},
              add, ["repo", "reason"])
    tools.add("finish", "End the recon pass with a summary.",
              {"summary": {"type": "string"}}, finish, ["summary"])


def _known(conn: sqlite3.Connection) -> set[str]:
    """Every repo we already track. A few hundred rows; query it, do not cache it —
    a cached set goes stale the moment the agent adds something."""
    return {
        f"{r['owner']}/{r['repo']}"
        for r in conn.execute("SELECT owner, repo FROM targets WHERE state != 'ignored'")
    }
