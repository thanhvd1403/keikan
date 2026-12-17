"""The LLM gate: a spent window or a missing key stops the whole pipeline."""
import pathlib
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, status  # noqa: E402
from keikan.queue import pump  # noqa: E402
from keikan.worker import runner  # noqa: E402
from keikan.worker.job import budget_park, spend_stop  # noqa: E402

conn = db.connect()
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def reset(limit=0.0, spent=0.0):
    for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
        cfg.set_value(conn, key, 0)
    cfg.set_value(conn, "llm.limit_5h_usd", limit)
    conn.execute("DELETE FROM llm_calls")
    conn.execute("DELETE FROM budget_holds")
    if spent:
        conn.execute(
            "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out, "
            "cost_usd, created_at) VALUES (NULL, 'triage', 'm', 1, 1, ?, unixepoch()*1000)",
            (spent,))
    conn.commit()


cfg.set_value(conn, "triage.enabled", True)
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

print("T1 clear")
reset()
check("configured and unspent => no block", status.scan_block(conn) == "",
      status.scan_block(conn))

print("T2 a spent window blocks scans, not just calls")
reset(limit=0.10, spent=0.25)
block = status.scan_block(conn)
check("scan_block explains the window", "5-hour" in block and "spend limit" in block, block)
check("llm_block agrees", status.llm_block(conn) == block)
check("the pump refuses to start", pump(conn, owner="gate-test") is None)
check("nothing was claimed by it", conn.execute(
    "SELECT COUNT(*) FROM jobs WHERE lease_owner = 'gate-test'").fetchone()[0] == 0)
check("recon is not due", not runner.recon_due(conn))

print("T3 triage.enabled=false is an explicit decision, not a block")
cfg.set_value(conn, "triage.enabled", False)
check("deterministic-only mode is allowed", status.scan_block(conn) == "")
check("but the LLM itself is still unavailable", "limit" in status.llm_block(conn))
cfg.set_value(conn, "triage.enabled", True)

print("T4 the window freeing lifts the lock by itself")
reset(limit=0.10, spent=0.05)
check("under the limit => clear", status.scan_block(conn) == "")

print("T4b a hit window holds until reset instead of retrying on tiny roll-offs")
reset(limit=0.10)
conn.execute(
    "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out, cost_usd, "
    "created_at) VALUES (NULL, 'review', 'm', 1, 1, 0.05, unixepoch()*1000 - ?)",
    (4 * 3600 * 1000,))
conn.execute(
    "INSERT INTO llm_calls (job_id, purpose, model, tokens_in, tokens_out, cost_usd, "
    "created_at) VALUES (NULL, 'review', 'm', 1, 1, 0.06, unixepoch()*1000 - ?)",
    (60 * 1000,))
conn.commit()
block1 = status.scan_block(conn)
hold = conn.execute("SELECT * FROM budget_holds WHERE window_key = '5-hour'").fetchone()
check("hit window blocks with a reset time",
      "5-hour" in block1 and "waiting for reset" in block1 and hold is not None,
      (block1, dict(hold) if hold else None))
check("pump refuses while the hold is active", pump(conn, owner="gate-test") is None)
check("hold survives status checks", conn.execute(
    "SELECT COUNT(*) FROM budget_holds WHERE window_key = '5-hour'").fetchone()[0] == 1)
# Simulate the older call rolling off: spend is now 0.06 < 0.10, but the
# window that was hit has not reset, so the hold must still block.
conn.execute(
    "UPDATE llm_calls SET created_at = unixepoch()*1000 - ? WHERE cost_usd = 0.05",
    (5 * 3600 * 1000 + 1000,))
conn.commit()
block2 = status.scan_block(conn)
check("partial roll-off does not reopen the gate",
      "waiting for reset" in block2, block2)
conn.execute("UPDATE budget_holds SET until_ms = unixepoch()*1000 - 1")
conn.commit()
check("after reset the gate clears", status.scan_block(conn) == "")

print("T5 a missing key blocks the same way")
reset()
del os.environ["OPENCODE_API_KEY"]
block = status.scan_block(conn)
check("scan_block names the key", "API key" in block or "key" in block, block)
check("the pump refuses", pump(conn, owner="gate-test") is None)
os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

print("T6 a parked job keeps its place and its attempt count")
job = conn.execute(
    "SELECT j.id, j.attempts, j.state FROM jobs j WHERE j.state = 'queued' LIMIT 1").fetchone()
if job is None:
    tid = conn.execute("SELECT id FROM targets LIMIT 1").fetchone()[0]
    cur = conn.execute(
        "INSERT INTO jobs (target_id, commit_sha, state, attempts) VALUES (?, '', 'scanning', 1)",
        (tid,))
    job_id = cur.lastrowid
    attempts = 1
else:
    job_id, attempts = job["id"], job["attempts"]
    conn.execute("UPDATE jobs SET state = 'scanning', lease_owner = 'gate-test' WHERE id = ?",
                 (job_id,))
conn.commit()
report = {"job_id": job_id}
out = budget_park(conn, report, job_id, "5-hour spend limit reached (test)")
row = conn.execute("SELECT state, attempts, last_error FROM jobs WHERE id = ?",
                   (job_id,)).fetchone()
check("job goes back to queued", row["state"] == "queued", row["state"])
check("attempt count untouched", row["attempts"] == attempts, (attempts, row["attempts"]))
check("reason recorded", (row["last_error"] or "").startswith("budget: 5-hour"),
      row["last_error"])
check("an event explains it", conn.execute(
    "SELECT COUNT(*) FROM events WHERE kind = 'job.budget' AND job_id = ?",
    (job_id,)).fetchone()[0] >= 1)
check("return value names the state", out["state"] == "parked", out["state"])

print("T7 a per-job token stop is not a global stop")
check("token budget messages do not match", spend_stop(
    {"stopped": "budget", "error": "token budget: need ~100, 10 left of 40000"}) == "")
check("dollar messages do", "5-hour" in spend_stop(
    {"stopped": "budget", "error": "5-hour spend limit reached ($0.50 of $0.50)"}))

# leave the shared test DB usable
reset()
cfg.set_value(conn, "triage.enabled", True)
conn.close()
print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
