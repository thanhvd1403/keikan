"""Tokens page: per-window limit reset dropdown, relative reset time, and gate agreement."""
import asyncio
import json
import os
import pathlib
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

from starlette.requests import Request  # noqa: E402

from keikan import config as cfg, db, status  # noqa: E402
from keikan.llm.budget import reset_window, window_state  # noqa: E402
from keikan.web import app as webapp  # noqa: E402
from keikan.web.render import _countdown  # noqa: E402

conn = db.connect()
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


cfg.set_value(conn, "triage.enabled", True)
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
cfg.set_value(conn, "llm.limit_5h_usd", 0.10)
cfg.set_value(conn, "llm.limit_daily_usd", 0.20)
cfg.set_value(conn, "llm.limit_weekly_usd", 1.00)
conn.execute("DELETE FROM llm_calls")
conn.execute("DELETE FROM budget_cycles")
conn.execute("DELETE FROM budget_holds")
conn.execute(
    "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out, cost_usd, "
    "created_at) VALUES (NULL, 'review', 'm', 1, 1, 0.25, unixepoch()*1000)"
)
conn.commit()

print("T1 one call over 5h and daily limits creates holds without touching weekly")
block = status.scan_block(conn)
holds_before = {r["window_key"]: dict(r) for r in conn.execute("SELECT * FROM budget_holds")}
cycles_before = {r["window_key"]: dict(r)
                 for r in conn.execute("SELECT * FROM budget_cycles")}
check("gate blocks 5-hour and daily, not weekly",
      "5-hour" in block and "daily" in block and "weekly" not in block, block)
check("holds exist only for the hit windows",
      set(holds_before) == {"5-hour", "daily"}, holds_before)

print("T2 resetting one window starts only that cycle fresh and clears only its hold")
now_ms = int(time.time() * 1000) + 5
info = reset_window(conn, "daily", now_ms=now_ms, actor="web")
check("reset returns the new cycle bounds",
      info["label"] == "daily" and info["start_ms"] == now_ms
      and info["end_ms"] == now_ms + 24 * 3600 * 1000, info)
daily_cycle = dict(conn.execute(
    "SELECT * FROM budget_cycles WHERE window_key = 'daily'").fetchone())
check("daily cycle now starts at the reset time", daily_cycle["cycle_start_ms"] == now_ms
      and daily_cycle["cycle_end_ms"] == now_ms + 24 * 3600 * 1000, daily_cycle)
check("daily spend is zero after reset",
      window_state(conn, "daily", 24 * 3600, now_ms + 1, persist=False)["spent"] == 0.0)
check("5-hour and weekly cycles are unchanged",
      dict(conn.execute("SELECT * FROM budget_cycles WHERE window_key = '5-hour'").fetchone())
      == cycles_before["5-hour"]
      and dict(conn.execute(
          "SELECT * FROM budget_cycles WHERE window_key = 'weekly'").fetchone())
      == cycles_before["weekly"])
check("only daily hold was cleared, 5-hour hold remains",
      conn.execute("SELECT COUNT(*) FROM budget_holds WHERE window_key = '5-hour'").fetchone()[0]
      == 1
      and conn.execute(
          "SELECT COUNT(*) FROM budget_holds WHERE window_key = 'daily'").fetchone()[0] == 0)
check("call history is preserved", conn.execute(
    "SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 1)
check("still blocked by the untouched 5-hour row",
      "5-hour" in status.scan_block(conn) and "daily" not in status.scan_block(conn),
      status.scan_block(conn))
ev = conn.execute(
    "SELECT kind, actor, data FROM events WHERE kind = 'budget.reset' ORDER BY id DESC LIMIT 1"
).fetchone()
check("reset is logged with the chosen window",
      ev is not None and ev["actor"] == "web"
      and json.loads(ev["data"]).get("window_key") == "daily", dict(ev) if ev else None)

print("T3 resetting the last hit window unblocks the gate")
reset_window(conn, "5-hour", now_ms=now_ms + 10, actor="web")
check("gate is clear after both hit rows are reset", status.scan_block(conn) == "",
      status.scan_block(conn))
check("no holds remain",
      conn.execute("SELECT COUNT(*) FROM budget_holds").fetchone()[0] == 0)
try:
    reset_window(conn, "monthly")
    check("unknown window is refused", False)
except ValueError as exc:
    check("unknown window is refused", "unknown spend window" in str(exc), str(exc))

print("T4 relative countdown formatting")
check("days and hours", _countdown(2 * 86400_000 + 3 * 3600_000, now_ms=0) == "2d 3h",
      _countdown(2 * 86400_000 + 3 * 3600_000, now_ms=0))
check("hours and minutes",
      _countdown(3600_000 + 60_000 + 1000, now_ms=0) == "1h 1m",
      _countdown(3600_000 + 60_000 + 1000, now_ms=0))
check("minutes and seconds", _countdown(61_000, now_ms=0) == "1m 1s",
      _countdown(61_000, now_ms=0))
check("sub-second rounds up to 1s", _countdown(500, now_ms=0) == "1s",
      _countdown(500, now_ms=0))
check("expired shows now", _countdown(0, now_ms=0) == "now")
check("missing shows dash", _countdown(None) == "—")

print("T5 tokens page renders the dropdown and relative reset line under the rows")
scope = {"type": "http", "method": "GET", "path": "/tokens", "headers": [], "query_string": b""}
response = webapp.tokens_page(Request(scope))
body = response.body.decode("utf-8")
check("page is 200", response.status_code == 200, response.status_code)
check("reset controls post each window to /tokens/reset",
      body.count('action="/tokens/reset"') == 3
      and all(f'name="window" value="{label}"' in body
              for label in ("5-hour", "daily", "weekly")))
check("dropdown trigger and options are present",
      'class="reset-menu' in body and "reset limit" in body
      and "reset 5-hour" in body and "reset daily" in body and "reset weekly" in body)
check("cycle end date is gone from the table",
      "ends 20" not in body and "ends_label" not in body)
check("relative reset line is under the table rows",
      'class="reset-line ' in body and "next reset" in body
      and body.index("reset-line") > body.index("</tbody>"),
      body[body.find("reset-line") - 80:body.find("reset-line") + 260])

print("T6 POST /tokens/reset resets only the submitted window")
async def call_reset(window):
    payload = f"window={window}".encode("ascii")
    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}
    req = Request({
        "type": "http", "method": "POST", "path": "/tokens/reset",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "query_string": b"",
    }, receive)
    return await webapp.tokens_reset(req)

# Make weekly active and hit again, then reset only weekly through the web handler.
conn.execute("DELETE FROM llm_calls")
conn.execute("DELETE FROM budget_cycles")
conn.execute("DELETE FROM budget_holds")
conn.execute(
    "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out, cost_usd, "
    "created_at) VALUES (NULL, 'review', 'm', 1, 1, 1.5, unixepoch()*1000)"
)
conn.commit()
status.scan_block(conn)
check("all three windows are hit before POST", {
    r[0] for r in conn.execute("SELECT window_key FROM budget_holds")} == {
        "5-hour", "daily", "weekly"})
resp = asyncio.run(call_reset("weekly"))
check("POST redirects back to tokens with a message",
      resp.status_code == 303 and resp.headers["location"].startswith("/tokens?msg="),
      (resp.status_code, resp.headers.get("location")))
check("only weekly hold was cleared by the POST handler",
      {r[0] for r in conn.execute("SELECT window_key FROM budget_holds")} == {
          "5-hour", "daily"})
resp_bad = asyncio.run(call_reset("monthly"))
check("POST rejects an unknown window with an error redirect",
      resp_bad.status_code == 303 and "err=" in resp_bad.headers["location"]
      and "unknown" in resp_bad.headers["location"].lower(),
      resp_bad.headers.get("location"))

conn.close()
print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
