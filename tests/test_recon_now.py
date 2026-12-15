"""recon now: a command the worker drains, and the 4h timer resets when it runs."""
import json
import os
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.queue import request_recon_now  # noqa: E402
from keikan.worker import runner  # noqa: E402

conn = db.connect()
os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)
cfg.set_value(conn, "recon.enabled", True)
cfg.set_value(conn, "queue.global_paused", False)
conn.execute("DELETE FROM commands")
conn.execute("DELETE FROM recon_runs")
conn.commit()

print("T1 request lands in commands and dedupes")
msg = request_recon_now(conn)
assert "requested" in msg, msg
rows = conn.execute("SELECT id, kind, state, payload FROM commands").fetchall()
assert len(rows) == 1 and rows[0]["kind"] == "recon_now" and rows[0]["state"] == "new"
assert json.loads(rows[0]["payload"]) == {}
msg2 = request_recon_now(conn)
assert "already requested" in msg2, msg2
assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 1

print("T2 disabled recon and blocked LLM reject the request")
cfg.set_value(conn, "recon.enabled", False)
try:
    request_recon_now(conn)
    raise AssertionError("disabled recon accepted")
except ValueError as exc:
    assert "recon is off" in str(exc), exc
cfg.set_value(conn, "recon.enabled", True)
cfg.set_value(conn, "llm.limit_daily_usd", 0.01)
conn.execute("INSERT INTO llm_calls (purpose, model, tokens_in, tokens_out, cost_usd) "
             "VALUES ('triage', 'm', 1, 1, 1.0)")
conn.commit()
try:
    request_recon_now(conn)
    raise AssertionError("spent window accepted")
except ValueError as exc:
    assert "spend limit" in str(exc), exc
conn.execute("DELETE FROM llm_calls")
cfg.set_value(conn, "llm.limit_daily_usd", 0)
conn.commit()

print("T3 worker drains it, records a run, resets the 4h timer")
old_ms = int((runner.time.time() - 300 * 60) * 1000)
conn.execute("INSERT INTO recon_runs (source, started_at) VALUES ('agent', ?)", (old_ms,))
conn.commit()
assert runner.recon_due(conn) is True
calls = {"n": 0}


def fake_recon(conn_, wid):
    calls["n"] += 1
    conn_.execute("INSERT INTO recon_runs (source, started_at) VALUES ('agent', ?)",
                  (int(runner.time.time() * 1000),))
    conn_.commit()
    return {"added": ["acme/widget"], "steps": 2, "stopped": "done", "summary": "ok"}


real_recon = runner._recon
runner._recon = fake_recon  # type: ignore[assignment]
try:
    assert runner.service_commands(conn, "test-worker") is True
    assert runner.service_commands(conn, "test-worker") is False
finally:
    runner._recon = real_recon  # type: ignore[assignment]
row = conn.execute("SELECT state, result FROM commands ORDER BY id DESC LIMIT 1").fetchone()
assert row["state"] == "done", dict(row)
assert json.loads(row["result"])["added"] == ["acme/widget"]
assert calls["n"] == 1
assert runner.recon_due(conn) is False
assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'recon.now'").fetchone()[0] == 1

print("T4 a failed run is recorded as failed, not pretend-done")
msg3 = request_recon_now(conn)
assert "requested" in msg3, msg3
runner._recon = lambda c, w: {"error": "boom"}  # type: ignore[assignment]
try:
    assert runner.service_commands(conn, "test-worker") is True
finally:
    runner._recon = real_recon  # type: ignore[assignment]
row = conn.execute("SELECT state, result FROM commands ORDER BY id DESC LIMIT 1").fetchone()
assert row["state"] == "failed" and "boom" in json.loads(row["result"])["error"], dict(row)
print("\nOK")
conn.close()
del os.environ["OPENCODE_API_KEY"]
