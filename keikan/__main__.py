"""CLI entrypoint: python -m keikan <command>."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import buildinfo, db


def cmd_init(args: argparse.Namespace) -> int:
    from . import config as cfg

    conn = db.connect(args.db)
    try:
        ran = db.migrate(conn)
        added = cfg.seed_defaults(conn)
    finally:
        conn.close()
    print(f"db        {db.db_path(args.db).resolve()}")
    print(f"migrated  {', '.join(ran) if ran else 'up to date'}")
    print(f"config    {added} default key(s) written")
    return 0


def _prepare(db_path: str | None) -> None:
    """Migrate + fill missing config keys before any long-running process starts."""
    from . import config as cfg

    conn = db.connect(db_path)
    try:
        db.migrate(conn)
        cfg.seed_defaults(conn)
    finally:
        conn.close()


def cmd_web(args: argparse.Namespace) -> int:
    import uvicorn

    if args.db:
        os.environ["KEIKAN_DB"] = str(args.db)
    _prepare(args.db)
    print(f"keikan {buildinfo.current().label} — http://{args.host}:{args.port}")
    uvicorn.run(
        "keikan.web.app:app",
        host=args.host,
        port=args.port,
        workers=1,           # 0.5 vCPU: one process, no worker pool
        log_level=args.log_level,
        access_log=False,
        # bound the upload path; nothing here should ever receive a large body
        h11_max_incomplete_event_size=16384,
    )
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    from .worker import runner

    return runner.main(args.db, once=args.once)


def cmd_recon(args: argparse.Namespace) -> int:
    from .recon import agent

    _prepare(args.db)
    conn = db.connect(args.db)
    try:
        result = agent.run(conn)
    finally:
        conn.close()
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0 if not result.get("error") else 1


def cmd_scan(args: argparse.Namespace) -> int:
    """Run one target through the pipeline right now, bypassing the queue order."""
    from . import config as cfg
    from .queue import ensure_job
    from .worker import runner

    _prepare(args.db)
    conn = db.connect(args.db)
    wid = runner.worker_id()
    try:
        runner.register(conn, wid)
        target = conn.execute("SELECT * FROM targets WHERE id = ?", (args.target,)).fetchone()
        if target is None:
            print(f"no target {args.target}", file=sys.stderr)
            return 1
        budget = int(cfg.get(conn, "triage.budget_per_target", 0) or 0)
        with db.tx(conn):
            job_id = ensure_job(conn, args.target, budget)
            conn.execute(
                "UPDATE jobs SET state = 'claimed', paused_at = NULL, paused_by = NULL, "
                "                lease_owner = ?, lease_expires_at = unixepoch()*1000 + ?, "
                "                attempts = 0, next_attempt_at = NULL WHERE id = ?",
                (wid, 30 * 60_000, job_id),
            )
        result = runner.run_job(conn, wid, job_id)
    finally:
        conn.close()
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0 if result.get("state") in ("done", "cancelled") else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    from .status import doctor

    _prepare(args.db)
    conn = db.connect(args.db)
    try:
        rows = doctor(conn)
    finally:
        conn.close()
    width = max(len(label) for label, _, _ in rows)
    bad = 0
    for label, ok, detail in rows:
        bad += 0 if ok else 1
        print(f"  {'ok  ' if ok else 'FAIL'}  {label:<{width}}  {detail}")
    print()
    print("ready" if not bad else f"{bad} item(s) need attention")
    return 0 if not bad else 1


def cmd_seed_demo(args: argparse.Namespace) -> int:
    from .seed import seed_demo

    conn = db.connect(args.db)
    try:
        db.migrate(conn)
        stats = seed_demo(conn, reset=args.reset)
    finally:
        conn.close()
    print("demo data:", stats)
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    from . import update

    _prepare(args.db)
    conn = db.connect(args.db)
    try:
        if args.apply:
            try:
                result = update.apply(conn, force=args.force)
            except Exception as exc:  # noqa: BLE001 - the caller wants a message, not a trace
                print(f"update failed: {exc}", file=sys.stderr)
                return 1
            print("updated", result["from"], "->", result["to"],
                  f"({result['files']} file(s), {result['requeued']} job(s) requeued)")
            print("restart keikan-web and keikan-worker to load the new code")
            return 0
        info = update.check(conn, force=True)
    finally:
        conn.close()
    for key in ("local_sha", "remote_sha", "behind", "phase", "error", "checked_at"):
        print(f"{key:11} {info.get(key)}")
    return 1 if info.get("error") else 0


def cmd_health(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        info = db.health(conn)
    finally:
        conn.close()
    for k, v in info.items():
        print(f"{k:10} {v}")
    return 0 if info.get("ok") else 1


def _clip_session_text(value, limit: int = 4000) -> str:
    text = str(value if value is not None else "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… ({len(text) - limit} more chars; use --json for full)"


def cmd_sessions(args: argparse.Namespace) -> int:
    """List persisted agent sessions or print one session's transcript/log."""
    from .agent.session import SessionStore

    _prepare(args.db)
    conn = db.connect(args.db)
    try:
        store = SessionStore(conn)
        if args.session_id:
            rec = store.get(args.session_id)
            if rec is None:
                print(f"session not found: {args.session_id}", file=sys.stderr)
                return 1
            entries = store.log(rec.id)
            children = store.children(rec.id)
            payload = {
                "session": {**rec.__dict__, "message_count": len(entries)},
                "messages": entries,
                "children": [c.id for c in children],
            }
            if args.json:
                print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
                return 0
            print(f"session {rec.id}  {rec.purpose}/{rec.agent or '-'}  status={rec.status}"
                  f"  job={rec.job_id if rec.job_id is not None else '-'}"
                  f"  resumes={rec.resume_count}")
            if rec.title:
                print(f"title {rec.title}")
            print(f"model {rec.model or '-'}  messages={len(entries)}"
                  f"  tokens={rec.tokens_in}+{rec.tokens_out}+{rec.tokens_cached}"
                  f"  cost=${rec.cost_usd:.4f}")
            if rec.last_error:
                print(f"error {rec.last_error}")
            if children:
                print("children " + ", ".join(c.id for c in children))
            for entry in entries:
                seq = entry["seq"]
                role = entry["role"]
                data = entry["data"]
                meta = entry.get("meta") or {}
                tag = ""
                if meta.get("compaction"):
                    tag = " [compaction checkpoint]"
                elif meta.get("interrupted"):
                    tag = " [interrupted]"
                print(f"\n--- #{seq} {role}{tag} ---")
                content = data.get("content")
                if content not in (None, ""):
                    print(_clip_session_text(content))
                for call in data.get("tool_calls") or []:
                    fn = call.get("function") or {}
                    args_text = fn.get("arguments") or ""
                    print(f"[tool_call {call.get('id')}] {fn.get('name')}"
                          f"({_clip_session_text(args_text, 1200)})")
                if role == "tool" and data.get("tool_call_id"):
                    print(f"[tool_result {data.get('tool_call_id')}]")
            return 0

        rows = store.list(job_id=args.job, limit=args.limit)
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
            return 0
        if not rows:
            print("no sessions")
            return 0
        print(f"{'id':32s} {'status':11s} {'purpose/agent':20s} {'job':>4s} "
              f"{'msgs':>5s} {'resume':>6s} {'tokens':>10s} {'cost':>8s}  title")
        for r in rows:
            kind = f"{r['purpose']}/{r['agent'] or '-'}"[:20]
            job = str(r["job_id"]) if r["job_id"] is not None else "-"
            tokens = (int(r["tokens_in"] or 0) + int(r["tokens_out"] or 0)
                      + int(r["tokens_cached"] or 0))
            print(f"{r['id']:32s} {r['status']:11s} {kind:20s} {job:>4s} "
                  f"{int(r['message_count']):5d} {int(r['resume_count']):6d} "
                  f"{tokens:10d} {float(r['cost_usd'] or 0):8.4f}  {r['title'][:48]}")
        return 0
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="keikan", description=__doc__)
    p.add_argument("--db", default=None, help="path to state.db (default: $KEIKAN_DB or var/keikan.db)")
    p.add_argument("--version", action="version",
                   version=f"keikan {buildinfo.current().label}")
    sub = p.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create/migrate the database and load default config")
    init.set_defaults(func=cmd_init)

    web = sub.add_parser("web", help="run the dashboard")
    web.add_argument("--host", default="127.0.0.1", help="bind address (default: loopback only)")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--log-level", default="info")
    web.set_defaults(func=cmd_web)

    demo = sub.add_parser("seed-demo", help="fill the dashboard with sample data")
    demo.add_argument("--reset", action="store_true", help="delete existing rows first")
    demo.set_defaults(func=cmd_seed_demo)

    worker = sub.add_parser("worker", help="run the scan worker")
    worker.add_argument("--once", action="store_true",
                        help="run one iteration and exit (tests, debugging)")
    worker.set_defaults(func=cmd_worker)

    recon = sub.add_parser("recon", help="run one recon agent pass now")
    recon.set_defaults(func=cmd_recon)

    scan = sub.add_parser("scan", help="scan one target now, bypassing queue order")
    scan.add_argument("target", type=int, help="target id")
    scan.set_defaults(func=cmd_scan)

    doctor = sub.add_parser("doctor", help="check the worker's dependencies and limits")
    doctor.set_defaults(func=cmd_doctor)

    upd = sub.add_parser("update", help="check for a newer commit, or apply one")
    upd.add_argument("--apply", action="store_true",
                     help="pull, reinstall dependencies and migrate (services must be stopped)")
    upd.add_argument("--force", action="store_true",
                     help="apply even when no update was requested")
    upd.set_defaults(func=cmd_update)

    health = sub.add_parser("health", help="print database health as key/value pairs")
    health.set_defaults(func=cmd_health)

    sessions = sub.add_parser("sessions", help="list persisted agent sessions or print one transcript")
    sessions.add_argument("session_id", nargs="?", default=None,
                          help="session id (ses_...) to print; omit to list sessions")
    sessions.add_argument("--job", type=int, default=None, help="filter list by job id")
    sessions.add_argument("--limit", type=int, default=50, help="maximum rows to list")
    sessions.add_argument("--json", action="store_true", help="machine-readable output")
    sessions.set_defaults(func=cmd_sessions)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
