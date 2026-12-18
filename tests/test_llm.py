"""LLM adapter: headers, usage classes, cost, and the dollar windows."""
import pathlib
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.llm import BudgetStop, LLM, LLMError  # noqa: E402
from keikan.llm.adapter import opencode_host  # noqa: E402

conn = db.connect()
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def reset_budget():
    conn.execute("UPDATE jobs SET tokens_used = 0, token_budget = 1000000 WHERE id = 2")
    conn.execute("DELETE FROM budget_holds")
    conn.execute("DELETE FROM budget_cycles")
    conn.commit()


print("T1 OpenCode Go headers")
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
cfg.set_value(conn, "llm.model", "opencode-go/deepseek-v4.1-flash")
os.environ["OPENCODE_API_KEY"] = "sk-test-key"
llm = LLM(conn, "triage", job_id=2)
hdrs = llm._http().headers
check("configured", llm.configured)
check("wire model strips the provider prefix", llm.model == "deepseek-v4.1-flash", llm.model)
check("user agent identifies the client", hdrs["user-agent"] == "keikan/0.1.0", hdrs["user-agent"])
check("session header is a ses_ id", hdrs["x-opencode-session"].startswith("ses_")
      and len(hdrs["x-opencode-session"]) == 30, hdrs["x-opencode-session"])
check("session id mirrors to -id", hdrs["x-opencode-session-id"] == hdrs["x-opencode-session"])
check("bearer auth", hdrs["authorization"] == "Bearer sk-test-key")
second = LLM(conn, "triage", job_id=2)
check("a new conversation gets a new id", second.session_id != llm.session_id)
second.close()

print("T2 host gating")
check("opencode.ai", opencode_host("https://opencode.ai/zen/go/v1"))
check("other gateway", not opencode_host("https://api.example.com/v1"))
cfg.set_value(conn, "llm.base_url", "http://127.0.0.1:9/v1")
llm3 = LLM(conn, "triage", job_id=2)
check("no session header off opencode.ai", "x-opencode-session" not in llm3._http().headers)
llm3.close()

print("T3 usage classes and reported cost (OpenCode Go shape)")
RESPONSES = [
    # exactly what OpenCode Go documents: input excludes cache; list_cost is the price
    {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
     "usage": {"prompt_tokens": 9200, "completion_tokens": 300, "cost": 0.0,
               "opencode": {"billing_source": "go", "list_cost": 0.00412,
                            "tokens": {"input": 1200, "output": 300, "reasoning": 120,
                                       "cache_read": 8000, "cache_write_5m": 0,
                                       "cache_write_1h": 0}}}},
    # a plain OpenAI-compatible gateway: prompt_tokens includes the cached part
    {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
     "usage": {"prompt_tokens": 2000, "completion_tokens": 100,
               "prompt_tokens_details": {"cached_tokens": 1500}}},
    {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
     "usage": {"prompt_tokens": 10, "completion_tokens": 5,
               "opencode": {"tokens": {"input": 10, "output": 5, "cache_read": 0,
                                       "cache_write_5m": 100, "cache_write_1h": 50}}}},
]
state = {"i": 0, "payloads": []}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        state["payloads"].append(json.loads(body.decode() or "{}"))
        payload = json.dumps(RESPONSES[min(state["i"], len(RESPONSES) - 1)]).encode()
        state["i"] += 1
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
cfg.set_value(conn, "llm.base_url", f"http://127.0.0.1:{port}/v1")
cfg.set_value(conn, "llm.pricing", [
    {"model": "*", "in": 1.0, "out": 2.0, "cache_read": 0.5, "cache_write": 1.0}])
# a previous run may have left spend or limits behind; this test owns its state
conn.execute("DELETE FROM llm_calls")
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)
conn.commit()
reset_budget()
cfg.set_value(conn, "llm.max_output_tokens", 0)
llm4 = LLM(conn, "triage", job_id=2)

r1 = llm4.chat([{"role": "user", "content": "hi"}])
c1 = conn.execute("SELECT * FROM llm_calls ORDER BY id DESC LIMIT 1").fetchone()
check("max_tokens omitted when uncapped", "max_tokens" not in state["payloads"][-1])
check("input excludes cache", c1["tokens_in"] == 1200, c1["tokens_in"])
check("cache read", c1["tokens_cached"] == 8000, c1["tokens_cached"])
check("cache write", c1["tokens_cached_write"] == 0, c1["tokens_cached_write"])
check("list_cost is the cost we budget", abs(c1["cost_usd"] - 0.00412) < 1e-9, c1["cost_usd"])
check("usage carries the same", r1.usage.total == 9500, r1.usage.total)

r2 = llm4.chat([{"role": "user", "content": "hi"}])
c2 = conn.execute("SELECT * FROM llm_calls ORDER BY id DESC LIMIT 1").fetchone()
check("openai prompt_tokens normalised to uncached", c2["tokens_in"] == 500, c2["tokens_in"])
check("openai cached read", c2["tokens_cached"] == 1500, c2["tokens_cached"])
check("priced from llm.pricing",
      abs(c2["cost_usd"] - (500 * 1.0 + 100 * 2.0 + 1500 * 0.5) / 1_000_000) < 1e-12,
      c2["cost_usd"])

r3 = llm4.chat([{"role": "user", "content": "hi"}])
c3 = conn.execute("SELECT * FROM llm_calls ORDER BY id DESC LIMIT 1").fetchone()
check("cache write classes sum", c3["tokens_cached_write"] == 150, c3["tokens_cached_write"])
check("job tokens count billable classes", conn.execute(
    "SELECT tokens_used FROM jobs WHERE id=2").fetchone()[0]
    == r1.usage.billable + r2.usage.billable + r3.usage.billable)

cfg.set_value(conn, "llm.max_output_tokens", 123)
llm_cap = LLM(conn, "triage", job_id=2)
llm_cap.chat([{"role": "user", "content": "hi"}])
check("positive cap sends max_tokens", state["payloads"][-1].get("max_tokens") == 123,
      state["payloads"][-1].get("max_tokens"))
llm_cap.close()
cfg.set_value(conn, "llm.max_output_tokens", 0)

print("T4 per-job token budget")
reset_budget()
conn.execute("UPDATE jobs SET tokens_used = 999990, token_budget = 1000000 WHERE id = 2")
conn.commit()
try:
    llm4.chat([{"role": "user", "content": "x" * 5000}])
    check("BudgetStop raised", False)
except BudgetStop as exc:
    check("BudgetStop raised", True, str(exc)[:60])
row = conn.execute("SELECT status FROM llm_calls ORDER BY id DESC LIMIT 1").fetchone()
check("budget_stop recorded", row["status"] == "budget_stop")

# 0 is the default now: no token cap at all, the dollar windows do the limiting.
conn.execute("UPDATE jobs SET tokens_used = 999999999, token_budget = 0 WHERE id = 2")
conn.commit()
check("token_budget=0 is unlimited", llm4._check_budget(50_000_000) is None)

print("T5 dollar windows")
reset_budget()
conn.execute("DELETE FROM llm_calls")
conn.execute("DELETE FROM budget_holds")
conn.execute("DELETE FROM budget_cycles")
conn.commit()


def add_call(cost, seconds_ago):
    conn.execute(
        "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out, cost_usd, "
        "created_at) VALUES (2, 'triage', 'm', 1, 1, ?, unixepoch()*1000 - ?)",
        (cost, seconds_ago * 1000))
    # Direct inserts bypass Budget.record, so let the next check replay the cycles.
    conn.execute("DELETE FROM budget_cycles")
    conn.commit()


cfg.set_value(conn, "llm.pricing", [{"model": "*", "in": 0, "out": 0,
                                     "cache_read": 0, "cache_write": 0}])
cfg.set_value(conn, "llm.limit_5h_usd", 0.005)
cfg.set_value(conn, "llm.limit_daily_usd", 0)
cfg.set_value(conn, "llm.limit_weekly_usd", 0)
add_call(0.004, 3600)          # inside 5h
w = LLM(conn, "triage", job_id=2)
check("under the 5h limit passes", w._check_budget(100) is None)
add_call(0.002, 60)            # now 0.006 spent in the window
try:
    w._check_budget(100)
    check("5h limit stops", False)
except BudgetStop as exc:
    check("5h limit stops", "5-hour" in str(exc), str(exc)[:70])

cfg.set_value(conn, "llm.limit_5h_usd", 0.012)
cfg.set_value(conn, "llm.limit_daily_usd", 0.02)
add_call(0.001, 0)             # 0.007 in 5h, 0.007 today
w2 = LLM(conn, "triage", job_id=2)
check("5h now passes", w2._check_budget(100) is None)
add_call(0.020, 20 * 3600)     # outside 5h, inside 24h
try:
    w2._check_budget(100)
    check("daily limit stops", False)
except BudgetStop as exc:
    check("daily limit stops", "daily" in str(exc), str(exc)[:70])

cfg.set_value(conn, "llm.limit_5h_usd", 0)
cfg.set_value(conn, "llm.limit_daily_usd", 0)
cfg.set_value(conn, "llm.limit_weekly_usd", 0.02)
conn.execute("DELETE FROM llm_calls")
conn.execute("DELETE FROM budget_holds")
conn.execute("DELETE FROM budget_cycles")
conn.commit()
add_call(0.5, 8 * 86400)       # outside 7 days: must not count
w3 = LLM(conn, "triage", job_id=2)
check("weekly ignores calls older than 7d", w3._check_budget(100) is None)

add_call(0.03, 60)             # now 0.03 inside the week
w4 = LLM(conn, "triage", job_id=2)
try:
    w4._check_budget(100)
    check("weekly stops", False)
except BudgetStop as exc:
    check("weekly stops", "weekly" in str(exc), str(exc)[:70])

print("T6 remaining cents can be used; a crossed limit holds until that cycle's end")
reset_budget()
conn.execute("DELETE FROM llm_calls")
conn.execute("DELETE FROM budget_holds")
conn.execute("DELETE FROM budget_cycles")
conn.commit()
add_call(0.004, 60)
cfg.set_value(conn, "llm.limit_5h_usd", 0.02)
cfg.set_value(conn, "llm.limit_daily_usd", 0)
cfg.set_value(conn, "llm.limit_weekly_usd", 0)
cfg.set_value(conn, "llm.pricing", [{"model": "*", "in": 1000.0, "out": 1000.0,
                                     "cache_read": 0, "cache_write": 0}])
w5 = LLM(conn, "triage", job_id=2)
check("call allowed under limit even if estimate would cross",
      w5._check_budget(4000) is None)
# The cycle is anchored at the first call (~60s ago), so its end is ~4h59m away,
# not a fresh 5 hours from the call that crossed the limit.
cycle = conn.execute("SELECT * FROM budget_cycles WHERE window_key = '5-hour'").fetchone()
first_ms = cycle["cycle_start_ms"] if cycle else 0
add_call(0.020, 0)             # the call actually crossed the 0.02 limit
try:
    w5._check_budget(100)
    check("next call blocked after crossing", False)
except BudgetStop as exc:
    check("next call blocked after crossing",
          "5-hour" in str(exc) and "waiting for reset" in str(exc), str(exc)[:80])
hold = conn.execute("SELECT * FROM budget_holds WHERE window_key = '5-hour'").fetchone()
check("hold records this cycle's end, not latest call + 5h",
      hold is not None and first_ms > 0
      and hold["until_ms"] == first_ms + 5 * 3600 * 1000
      and hold["until_ms"] < conn.execute(
          "SELECT unixepoch()*1000").fetchone()[0] + 5 * 3600 * 1000 - 30_000,
      dict(hold) if hold else None)

print("T6b a cycle resets at its first call + window; stale holds never outlive it")
reset_budget()
conn.execute("DELETE FROM llm_calls")
conn.execute("DELETE FROM budget_holds")
conn.execute("DELETE FROM budget_cycles")
conn.commit()
cfg.set_value(conn, "llm.limit_5h_usd", 0.02)
add_call(0.004, 60)
add_call(0.020, 4 * 3600)      # earlier call anchors the same 5h cycle
w6 = LLM(conn, "triage", job_id=2)
try:
    w6._check_budget(100)
    check("limit hit creates hold", False)
except BudgetStop:
    check("limit hit creates hold", True)
cycle = conn.execute("SELECT * FROM budget_cycles WHERE window_key = '5-hour'").fetchone()
check("5h cycle spans exactly 5h from its first call",
      cycle is not None
      and cycle["cycle_end_ms"] - cycle["cycle_start_ms"] == 5 * 3600 * 1000)
# Simulate the cycle's end passing: spend enters the next cycle as zero and the
# old hold is stale, so the gate must clear immediately.
conn.execute(
    "UPDATE llm_calls SET created_at = created_at - 5*3600*1000")
conn.execute(
    "UPDATE budget_cycles SET cycle_start_ms = cycle_start_ms - 5*3600*1000, "
    "cycle_end_ms = cycle_end_ms - 5*3600*1000 WHERE window_key = '5-hour'")
conn.commit()
check("after cycle end the gate clears", w6._check_budget(100) is None)
hold_after = conn.execute(
    "SELECT * FROM budget_holds WHERE window_key = '5-hour'").fetchone()
check("expired hold removed", hold_after is None)
state = conn.execute("SELECT * FROM budget_cycles WHERE window_key = '5-hour'").fetchone()
check("expired cycle reports zero spend", state is not None
      and w6.spent(5 * 3600) == 0.0)

print("T7 unconfigured reports why")
cfg.set_value(conn, "llm.base_url", "")
llm5 = LLM(conn, "triage")
check("not configured", not llm5.configured)
check("reason mentions base_url", "base_url" in llm5.why_unavailable())
try:
    llm5.chat([{"role": "user", "content": "x"}])
    check("raises", False)
except LLMError:
    check("raises", True)

srv.shutdown()
llm.close(); llm4.close()
conn.close()
print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
