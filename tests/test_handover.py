"""Dragging the running item below the top must hold it and run the new top."""
import pathlib
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

# The pump refuses to start anything without a usable LLM; this test is about
# scheduling, so give it a key and no dollar limits (no call is ever made).
os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

from keikan import db  # noqa: E402
from keikan.queue import move, play_target, pump, reorder  # noqa: E402
from keikan.queue.model import slot_holder  # noqa: E402
from keikan.web.queries import queue_positions  # noqa: E402

handover_db = pathlib.Path(__file__).resolve().parents[1] / "var" / "tmp" / "handover.db"
for suffix in ("", "-wal", "-shm"):
    pathlib.Path(str(handover_db) + suffix).unlink(missing_ok=True)
conn = db.connect(handover_db)
db.migrate(conn)
from keikan.seed import seed_demo  # noqa: E402

seed_demo(conn, reset=True)
from keikan import config as cfg  # noqa: E402

cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


ids = {r["repo"]: r["id"] for r in conn.execute("SELECT id, repo FROM targets")}
grafana, caddy = ids["grafana"], ids["caddy"]

# The seed leaves caddy paused from an earlier run; clear the hold so it can take the slot.
conn.execute("UPDATE jobs SET paused_at = NULL, paused_by = NULL WHERE target_id = ?", (caddy,))
pump(conn)
conn.commit()


def runner():
    row = slot_holder(conn)
    return row["target_id"] if row else None


def order(lane="user"):
    return [r["id"] for r in conn.execute(
        "SELECT id FROM targets WHERE state='active' AND deferred_at IS NULL AND lane=? "
        "ORDER BY position, id", (lane,))]


def job_pause(tid):
    return conn.execute("SELECT paused_at, paused_by FROM jobs WHERE target_id=? "
                        "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()


check("the seeded head is the runner", runner() == caddy, runner())
check("the queue has two prioritized targets", len(order()) == 2, order())

print("T1 drag the runner below #1")
play_target(conn, grafana)   # make grafana the head, caddy the next one up
conn.commit()
check("grafana is the runner before the drag", runner() == grafana, runner())
reorder(conn, "user", [caddy, grafana])
conn.commit()
check("grafana was held", bool(job_pause(grafana)["paused_at"])
      and job_pause(grafana)["paused_by"] == "user", dict(job_pause(grafana)))
check("caddy took the slot", runner() == caddy, runner())
check("caddy is now the head of the lane", order()[0] == caddy, order())
pos = queue_positions(conn)
check("the held item is #1 under the runner", pos.get(grafana) == 1, pos)
check("the runner has no number", caddy not in pos, pos)
ev = conn.execute("SELECT kind, data FROM events ORDER BY id DESC LIMIT 1").fetchone()
check("handover was logged", ev["kind"] in ("queue.handover", "queue.reorder"), ev["kind"])
logged = conn.execute("SELECT COUNT(*) FROM events WHERE kind='queue.handover'").fetchone()[0]
check("a queue.handover event exists", logged >= 1, logged)
print("   order:", [(r["id"], r["position"]) for r in conn.execute(
    "SELECT id, position FROM targets WHERE lane='user' ORDER BY position")])

print("T2 the arrow path behaves the same")
play_target(conn, grafana)   # grafana runs again, caddy preempted
conn.commit()
check("grafana runs again", runner() == grafana, runner())
move(conn, grafana, "down")
conn.commit()
check("grafana was held again", job_pause(grafana)["paused_by"] == "user",
      dict(job_pause(grafana)))
check("caddy took the slot again", runner() == caddy, runner())
check("numbering is still gapless", sorted(queue_positions(conn).values())
      == list(range(1, len(queue_positions(conn)) + 1)), queue_positions(conn))

print("T3 dragging a non-runner does not hold anything")
play_target(conn, grafana)
conn.commit()
agent = [r["id"] for r in conn.execute(
    "SELECT id FROM targets WHERE state='active' AND deferred_at IS NULL AND lane='agent' "
    "ORDER BY position, id")]
reorder(conn, "agent", list(reversed(agent)))
conn.commit()
check("runner unchanged", runner() == grafana, runner())
check("runner not held", not job_pause(grafana)["paused_at"], dict(job_pause(grafana)))

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
