"""Starlette app: routes only. Queries live in queries.py, formatting in render.py.

Binds to 127.0.0.1 and is reached over Tailscale. No auth layer by design —
adding a login screen to a single-user box that already requires a WireGuard
identity is a liability, not a feature.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import urllib.parse
from typing import Iterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import __version__, buildinfo, config as cfg, db, status as statusmod, update
from .. import extensions, settings
from ..overview import overview
from ..queue import (
    add_target,
    enqueue_job,
    is_globally_paused,
    move,
    pause_target,
    play_target,
    pump,
    reorder,
    request_recon_now,
    set_deferred,
    set_global_paused,
    set_ignored,
    set_lane,
    set_recon_enabled,
)
from . import queries
from .render import render

STATIC = __import__("pathlib").Path(__file__).with_name("static")
log = logging.getLogger("keikan.web")


@contextlib.contextmanager
def conn_ctx() -> Iterator[sqlite3.Connection]:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def html(name: str, status: int = 200, **ctx) -> HTMLResponse:
    with conn_ctx() as conn:
        paused = is_globally_paused(conn)
        # Why scanning cannot start (spent window, no key); "" when it can. Shown in the
        # top bar so "running" never claims work that the pump will refuse.
        blocked = statusmod.scan_block(conn)
        update_info = update.load(conn)
        # The top bar's second switch is recon-only; it must be on every page, so it
        # is read here rather than taking the dashboard's `conf` for granted.
        recon_on = bool(cfg.get(conn, "recon.enabled", True))
    body = render(name, build=buildinfo.current(), global_paused=paused,
                  llm_block=blocked, recon_enabled=recon_on, update=update_info, **ctx)
    return HTMLResponse(body, status_code=status)


def _safe_path(path: str) -> bool:
    """Only same-origin absolute paths. '//evil.com' is protocol-relative, not a path."""
    return bool(path) and path.startswith("/") and not path.startswith("//")


def back(request: Request, form: dict, path: str = "/queue", **params) -> RedirectResponse:
    """Redirect to a form-supplied path, but never off-site.

    Validates the *final* target: an unsafe `next` must not survive by being
    spliced into a fallback string.
    """
    base = form.get("next") or path
    if not _safe_path(base):
        base = path
    if not _safe_path(base):
        base = "/queue"
    if params:
        sep = "&" if "?" in base else "?"
        base = f"{base}{sep}{urllib.parse.urlencode(params)}"
    return RedirectResponse(base, status_code=303)


async def read_form(request: Request) -> dict:
    body = await request.body()
    if not body:
        return {}
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            data = json.loads(body)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
    parsed = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
    return {k: v[0] for k, v in parsed.items()}


def truthy(value: str | None) -> bool:
    return (value or "").lower() in ("1", "on", "true", "yes")


# ---------------------------------------------------------------- pages
def dashboard(request: Request) -> HTMLResponse:
    with conn_ctx() as conn:
        data = overview(conn)
        lanes = queries.boards(conn)
        events = queries.recent_events(conn, 12)
        conf = cfg.load(conn)
        runtime = statusmod.runtime(conn)
    return html("dashboard.html", page="dashboard", data=data,
                user_lane=lanes["user"][:6], agent_lane=lanes["agent"][:6],
                deferred_count=len(lanes["deferred"]),
                events=events, conf=conf, runtime=runtime,
                msg=request.query_params.get("msg", ""))


def queue_page(request: Request) -> HTMLResponse:
    with conn_ctx() as conn:
        lanes = queries.boards(conn)
        recon_pending = bool(conn.execute(
            "SELECT 1 FROM commands WHERE kind = 'recon_now' "
            "AND state IN ('new', 'taken') LIMIT 1"
        ).fetchone())
    return html("queue.html", page="queue", **lanes,
                recon_pending=recon_pending,
                msg=request.query_params.get("msg", ""),
                err=request.query_params.get("err", ""))


def target_page(request: Request) -> HTMLResponse:
    try:
        target_id = int(request.path_params["target_id"])
    except (TypeError, ValueError):
        return html("404.html", status=400, page="")
    with conn_ctx() as conn:
        detail = queries.target_detail(conn, target_id)
        logs = queries.logs_for_target(conn, target_id) if detail else []
    if detail is None:
        return html("404.html", status=404, page="")
    return html("target.html", page="queue", msg=request.query_params.get("msg", ""),
                err=request.query_params.get("err", ""), logs=logs, **detail)


def findings_page(request: Request) -> HTMLResponse:
    params = request.query_params
    sort = params.get("sort", "severity")
    if sort not in queries.SORTS:
        sort = "severity"

    # A hidden input per group means "submitted with nothing checked" is different
    # from "no filter in the URL": [] is a real choice ("any"), absent is the default.
    def picked(key: str) -> list[str]:
        return [v for v in params.getlist(key) if v]

    triage = picked("triage") if "triage" in params else ["open"]
    severity = picked("severity")
    capability = picked("capability")

    with conn_ctx() as conn:
        rows = queries.findings_list(conn, triage=triage, severity=severity,
                                   capability=capability, sort=sort)
        caps = [r["capability"] for r in conn.execute(
            "SELECT DISTINCT capability FROM findings WHERE capability IS NOT NULL ORDER BY 1"
        )]
    return html("findings.html", page="findings", rows=rows, caps=caps, sort=sort,
                triage=triage, severity=severity, capability=capability)


def finding_page(request: Request) -> HTMLResponse:
    try:
        finding_id = int(request.path_params["finding_id"])
    except (TypeError, ValueError):
        return html("404.html", status=400, page="")
    with conn_ctx() as conn:
        detail = queries.finding_detail(conn, finding_id)
    if detail is None:
        return html("404.html", status=404, page="")
    return html("finding.html", page="findings", **detail)


def tokens_page(request: Request) -> HTMLResponse:
    with conn_ctx() as conn:
        report = queries.token_report(conn)
        conf = cfg.load(conn)
    return html("tokens.html", page="tokens", conf=conf, **report,
                msg=request.query_params.get("msg", ""),
                err=request.query_params.get("err", ""))


def config_page(request: Request) -> HTMLResponse:
    with conn_ctx() as conn:
        sections = settings.config_sections(conn)
    return html("config.html", page="config", sections=sections,
                open_group=request.query_params.get("open", ""),
                msg=request.query_params.get("msg", ""),
                err=request.query_params.get("err", ""))


def extensions_page(request: Request) -> HTMLResponse:
    with conn_ctx() as conn:
        rows = extensions.extension_rows(conn)
    return html("extensions.html", page="extensions", rows=rows,
                msg=request.query_params.get("msg", ""),
                err=request.query_params.get("err", ""))


def health(request: Request) -> JSONResponse:
    with conn_ctx() as conn:
        info = db.health(conn)
    build = buildinfo.current()
    info["version"] = __version__
    info["commit"] = build.sha or None
    info["commit_date"] = build.date or None
    info["ref"] = build.ref or None
    return JSONResponse(info)


# ---------------------------------------------------------------- actions
async def queue_add(request: Request) -> RedirectResponse:
    form = await read_form(request)
    try:
        with conn_ctx() as conn:
            target_id = add_target(conn, form.get("repo", ""))
        return back(request, form, f"/targets/{target_id}", msg="target added")
    except ValueError as exc:
        return RedirectResponse(f"/queue?err={urllib.parse.quote(str(exc))}", status_code=303)


async def queue_action(request: Request) -> RedirectResponse:
    form = await read_form(request)
    op = form.get("op", "")
    try:
        target_id = int(form.get("id", "0"))
    except ValueError:
        return RedirectResponse("/queue?err=bad+target+id", status_code=303)
    try:
        with conn_ctx() as conn:
            if op == "scan":
                ok = enqueue_job(conn, target_id)
                return back(request, form, msg="job queued" if ok else "job already pending")
            elif op == "play":
                msg = play_target(conn, target_id)
            elif op == "pause":
                msg = pause_target(conn, target_id)
            elif op == "pin":
                msg = set_lane(conn, target_id, "user")
            elif op == "unpin":
                msg = set_lane(conn, target_id, "agent")
            elif op == "defer":
                msg = set_deferred(conn, target_id, True)
            elif op == "undefer":
                msg = set_deferred(conn, target_id, False)
            elif op == "remove":
                msg = set_ignored(conn, target_id, True)
            elif op == "restore":
                msg = set_ignored(conn, target_id, False)
            elif op in ("up", "down"):
                msg = move(conn, target_id, op)
            else:
                raise ValueError(f"unknown action {op!r}")
        return back(request, form, msg=msg)
    except ValueError as exc:
        return RedirectResponse(f"/queue?err={urllib.parse.quote(str(exc))}", status_code=303)


async def queue_reorder(request: Request) -> JSONResponse:
    """Drag-and-drop result. Full id list for the lane, so the server can verify it."""
    try:
        payload = json.loads(await request.body() or b"{}")
    except json.JSONDecodeError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)

    lane = payload.get("lane")
    ids = payload.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        return JSONResponse({"ok": False, "error": "ids must be a list of integers"},
                            status_code=400)
    try:
        with conn_ctx() as conn:
            reorder(conn, lane, ids)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return JSONResponse({"ok": True})


async def config_set(request: Request) -> RedirectResponse:
    form = await read_form(request)
    # Keep the group the operator was editing open across the save + redirect.
    open_group = form.get("open", "")
    back = "/config?msg=saved" + (f"&open={urllib.parse.quote(open_group)}" if open_group else "")
    try:
        with conn_ctx() as conn:
            settings.set_config(conn, form.get("key", ""), form.get("value", ""),
                             text=form.get("kind") == "text")
        return RedirectResponse(back, status_code=303)
    except ValueError as exc:
        return RedirectResponse(
            f"/config?err={urllib.parse.quote(str(exc))}"
            + (f"&open={urllib.parse.quote(open_group)}" if open_group else ""),
            status_code=303)


async def extension_add(request: Request) -> RedirectResponse:
    form = await read_form(request)
    try:
        with conn_ctx() as conn:
            extensions.add_extension(conn, form.get("kind", ""), form.get("name", ""),
                                form.get("spec", ""))
        return RedirectResponse("/extensions?msg=saved", status_code=303)
    except ValueError as exc:
        return RedirectResponse(f"/extensions?err={urllib.parse.quote(str(exc))}", status_code=303)


async def extension_toggle(request: Request) -> RedirectResponse:
    form = await read_form(request)
    try:
        with conn_ctx() as conn:
            extensions.toggle_extension(conn, int(form.get("id", "0")))
        return RedirectResponse("/extensions?msg=toggled", status_code=303)
    except ValueError:
        return RedirectResponse("/extensions?err=bad+id", status_code=303)


async def global_toggle(request: Request) -> RedirectResponse:
    """Top-bar switch: stop or start everything."""
    try:
        with conn_ctx() as conn:
            now_paused = not is_globally_paused(conn)
            set_global_paused(conn, now_paused)
    except ValueError as exc:
        return RedirectResponse(f"/?err={urllib.parse.quote(str(exc))}", status_code=303)

    referer = request.headers.get("referer", "")
    path = urllib.parse.urlparse(referer).path or "/queue"
    if not _safe_path(path):
        path = "/queue"
    return RedirectResponse(path, status_code=303)


def _back_path(request: Request) -> str:
    path = urllib.parse.urlparse(request.headers.get("referer", "")).path or "/"
    return path if _safe_path(path) else "/"


async def tokens_reset(request: Request) -> RedirectResponse:
    """Start a fresh cycle for one chosen spend-limit row and clear its hold."""
    from ..llm.budget import reset_window

    form = await read_form(request)
    window = str(form.get("window", "")).strip()
    try:
        with conn_ctx() as conn:
            info = reset_window(conn, window, actor="web")
    except ValueError as exc:
        return RedirectResponse(f"/tokens?err={urllib.parse.quote(str(exc))}", status_code=303)
    msg = f"{info['label']} limit reset — a fresh cycle starts now"
    return RedirectResponse(f"/tokens?msg={urllib.parse.quote(msg)}", status_code=303)


async def recon_toggle(request: Request) -> RedirectResponse:
    """Recon-only switch: discovery off, the scan queue untouched."""
    try:
        with conn_ctx() as conn:
            enabled = not bool(cfg.get(conn, "recon.enabled", True))
            msg = set_recon_enabled(conn, enabled)
    except ValueError as exc:
        return RedirectResponse(f"{_back_path(request)}?err={urllib.parse.quote(str(exc))}",
                                status_code=303)
    return RedirectResponse(f"{_back_path(request)}?msg={urllib.parse.quote(msg)}",
                            status_code=303)


async def recon_now(request: Request) -> RedirectResponse:
    """Queue one recon pass now; the worker runs it and resets the 4h timer."""
    try:
        with conn_ctx() as conn:
            msg = request_recon_now(conn)
    except ValueError as exc:
        return RedirectResponse(f"/queue?err={urllib.parse.quote(str(exc))}", status_code=303)
    return RedirectResponse(f"/queue?msg={urllib.parse.quote(msg)}", status_code=303)


async def update_request(request: Request) -> RedirectResponse:
    """Ask the host to pull and restart. Re-checks first: the banner can be stale."""
    form = await read_form(request)

    def work() -> str:
        with conn_ctx() as conn:
            update.check(conn, force=True)
            return update.request(conn, "web")

    try:
        # `git fetch` is blocking; the async handler must not stall the event loop.
        msg = await asyncio.to_thread(work)
    except Exception as exc:  # noqa: BLE001 - a failed check is a message, not a 500
        return back(request, form, _back_path(request), err=str(exc)[:300])
    return back(request, form, _back_path(request), msg=msg)


async def update_cancel(request: Request) -> RedirectResponse:
    form = await read_form(request)
    try:
        with conn_ctx() as conn:
            msg = update.cancel(conn, "web")
    except Exception as exc:  # noqa: BLE001
        return back(request, form, _back_path(request), err=str(exc)[:300])
    return back(request, form, _back_path(request), msg=msg)


# ---------------------------------------------------------------- idle fill
def _pump_once() -> int:
    """One scheduling tick: refill the scan slot if it is empty."""
    with conn_ctx() as conn:
        with db.tx(conn):
            pump(conn)
        return max(1, int(cfg.get(conn, "queue.pump_seconds", 5) or 5))


async def _pump_loop() -> None:
    while True:
        interval = 5
        try:
            interval = await asyncio.to_thread(_pump_once)
        except Exception:
            log.exception("pump tick failed")
        await asyncio.sleep(interval)


def _update_once() -> int:
    """One hourly-ish check; returns how long to sleep next. Never blocks the loop."""
    with conn_ctx() as conn:
        interval = max(5, int(cfg.get(conn, "update.interval_minutes", 60) or 60))
        update.check(conn)
        return interval * 60


async def _update_loop() -> None:
    while True:
        interval = 3600
        try:
            interval = await asyncio.to_thread(_update_once)
        except Exception:
            log.exception("update check failed")
        await asyncio.sleep(interval)


@contextlib.asynccontextmanager
async def lifespan(app):
    # An apply that was killed between "updating" and "done" must not gate the pump
    # forever. A *requested* update is legitimate and stays until the host acts.
    with conn_ctx() as conn:
        update.recover(conn)

    task = None
    update_task = None
    if os.environ.get("KEIKAN_PUMP", "1") != "0":
        task = asyncio.create_task(_pump_loop())
    if os.environ.get("KEIKAN_UPDATE", "1") != "0":
        update_task = asyncio.create_task(_update_loop())
    try:
        yield
    finally:
        for running in (task, update_task):
            if running is None:
                continue
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await running


routes = [
    Route("/", dashboard),
    Route("/queue", queue_page),
    Route("/queue/add", queue_add, methods=["POST"]),
    Route("/queue/action", queue_action, methods=["POST"]),
    Route("/queue/reorder", queue_reorder, methods=["POST"]),
    Route("/queue/global", global_toggle, methods=["POST"]),
    Route("/recon/toggle", recon_toggle, methods=["POST"]),
    Route("/recon/now", recon_now, methods=["POST"]),
    Route("/update", update_request, methods=["POST"]),
    Route("/update/cancel", update_cancel, methods=["POST"]),
    Route("/targets/{target_id:int}", target_page),
    Route("/findings", findings_page),
    Route("/findings/{finding_id:int}", finding_page),
    Route("/tokens", tokens_page),
    Route("/tokens/reset", tokens_reset, methods=["POST"]),
    Route("/config", config_page),
    Route("/config/set", config_set, methods=["POST"]),
    Route("/extensions", extensions_page),
    Route("/extensions/add", extension_add, methods=["POST"]),
    Route("/extensions/toggle", extension_toggle, methods=["POST"]),
    Route("/healthz", health),
    Mount("/static", app=StaticFiles(directory=str(STATIC)), name="static"),
]

app = Starlette(routes=routes, debug=False, lifespan=lifespan)
