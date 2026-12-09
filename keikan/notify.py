"""Push notifications: a summary on the phone, the details stay on the box.

Findings are sensitive. The notifier therefore sends *counts and names*, never
snippets, paths or secrets. The dashboard behind Tailscale is where the detail lives.

Delivery is an outbox (`notifications`), not a direct HTTP call from the worker: a
flaky phone network must not fail a scan, and a restart must not re-send the same
message. `dedupe_key` is unique, so enqueueing the same event twice is free.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time

from . import config as cfg

log = logging.getLogger("keikan.notify")


def enqueue(conn: sqlite3.Connection, kind: str, payload: dict, dedupe_key: str) -> bool:
    """Queue a message if this kind is enabled. Returns True when a row was added."""
    wanted = cfg.get(conn, "notify.on") or []
    if kind not in wanted:
        return False
    if str(cfg.get(conn, "notify.channel") or "none") == "none":
        return False
    cur = conn.execute(
        "INSERT INTO notifications (kind, dedupe_key, payload) VALUES (?, ?, ?) "
        "ON CONFLICT(dedupe_key) DO NOTHING",
        (kind, dedupe_key, json.dumps(payload, ensure_ascii=False)),
    )
    return cur.rowcount > 0


def job_done(conn: sqlite3.Connection, job, target, reachable: int, findings: int) -> None:
    key = f"done:{job['id']}:{job['commit_sha'][:12]}"
    body = f"{target['owner']}/{target['repo']} — {findings} finding(s), {reachable} reachable"
    enqueue(conn, "job_done_reachable" if reachable else "job_done", {
        "title": "scan finished", "body": body,
        "target_id": target["id"], "job_id": job["id"],
    }, key)


def job_failed(conn: sqlite3.Connection, job, target, error: str) -> None:
    enqueue(conn, "job_failed", {
        "title": "scan failed", "body": f"{target['owner']}/{target['repo']} — {error[:160]}",
        "target_id": target["id"], "job_id": job["id"],
    }, f"failed:{job['id']}:{job['attempts']}")


def recon_added(conn: sqlite3.Connection, added: list[str], summary: str) -> None:
    if not added:
        return
    enqueue(conn, "recon_added", {
        "title": f"recon added {len(added)} target(s)",
        "body": ", ".join(added[:6]) + (" …" if len(added) > 6 else ""),
        "summary": summary[:400],
    }, f"recon:{time.strftime('%Y-%m-%dT%H')}")


def _rate_ok(conn: sqlite3.Connection) -> bool:
    cap = int(cfg.get(conn, "notify.max_per_hour") or 12)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM notifications WHERE sent_at > unixepoch()*1000 - 3600000"
    ).fetchone()
    return int(row["n"] or 0) < cap


def flush(conn: sqlite3.Connection, limit: int = 5) -> int:
    """Send pending messages. Never raises: a notification failure is not a job failure."""
    channel = str(cfg.get(conn, "notify.channel") or "none")
    if channel == "none":
        return 0
    sent = 0
    rows = conn.execute(
        "SELECT * FROM notifications WHERE state = 'pending' ORDER BY id LIMIT ?", (limit,)
    ).fetchall()
    for row in rows:
        if not _rate_ok(conn):
            conn.execute("UPDATE notifications SET state = 'dropped' WHERE id = ?", (row["id"],))
            continue
        payload = json.loads(row["payload"])
        try:
            if channel == "telegram":
                _telegram(conn, payload)
            elif channel == "ntfy":
                _ntfy(conn, payload)
            else:
                conn.execute("UPDATE notifications SET state = 'dropped' WHERE id = ?",
                             (row["id"],))
                continue
        except Exception as exc:  # noqa: BLE001
            attempts = int(row["attempts"] or 0) + 1
            state = "failed" if attempts >= 3 else "pending"
            conn.execute(
                "UPDATE notifications SET state = ?, attempts = ? WHERE id = ?",
                (state, attempts, row["id"]),
            )
            log.warning("notify %s failed (%s/%s): %s", row["kind"], attempts, 3, exc)
            conn.commit()
            continue
        conn.execute(
            "UPDATE notifications SET state = 'sent', attempts = attempts + 1, "
            "sent_at = unixepoch()*1000 WHERE id = ?",
            (row["id"],),
        )
        conn.commit()
        sent += 1
    return sent


def _text(payload: dict) -> str:
    title = str(payload.get("title") or "keikan")
    body = str(payload.get("body") or "")
    return f"{title}\n{body}" if body else title


def _telegram(conn: sqlite3.Connection, payload: dict) -> None:
    import httpx

    token = os.environ.get(str(cfg.get(conn, "notify.telegram_token_env")
                               or "KEIKAN_TELEGRAM_TOKEN"), "")
    chat = str(cfg.get(conn, "notify.telegram_chat_id") or "")
    if not token or not chat:
        raise RuntimeError("telegram token or chat id missing")
    body = {"chat_id": chat, "text": _text(payload), "disable_web_page_preview": True}
    # Optional forum topic / thread. Empty or "none" means the chat's main thread.
    thread = str(cfg.get(conn, "notify.telegram_thread_id") or "").strip()
    if thread and thread.lower() != "none":
        body["message_thread_id"] = int(thread) if thread.isdigit() else thread
    resp = httpx.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json=body,
        timeout=15,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"telegram HTTP {resp.status_code}: {resp.text[:200]}")


def _ntfy(conn: sqlite3.Connection, payload: dict) -> None:
    import httpx

    base = str(cfg.get(conn, "notify.ntfy_url") or "https://ntfy.sh").rstrip("/")
    topic = os.environ.get(str(cfg.get(conn, "notify.ntfy_topic_env") or "KEIKAN_NTFY_TOPIC"), "")
    if not topic:
        raise RuntimeError("ntfy topic env is empty")
    resp = httpx.post(
        f"{base}/{topic}",
        content=_text(payload).encode(),
        headers={"Title": str(payload.get("title") or "keikan"),
                 "Tags": "shield", "Priority": "default"},
        timeout=15,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"ntfy HTTP {resp.status_code}: {resp.text[:200]}")
