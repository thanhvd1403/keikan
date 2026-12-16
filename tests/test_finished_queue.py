"""Finished scans: separate collapsed list, finding counts, one requeue button."""
import os
import pathlib
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"

from keikan import buildinfo, config as cfg, db, update  # noqa: E402
from keikan.queue import play_target  # noqa: E402
from keikan.web import queries  # noqa: E402
from keikan.web.render import render  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


conn = db.connect()
now = int(time.time() * 1000)
cfg.set_value(conn, "queue.global_paused", True)
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)
conn.execute("DELETE FROM findings")
conn.execute("DELETE FROM jobs")
conn.execute("DELETE FROM targets")
conn.commit()


def target(owner, lane, position, deferred_at=None):
    cur = conn.execute(
        "INSERT INTO targets (host, owner, repo, url, state, lane, position, deferred_at) "
        "VALUES ('github.com', ?, ?, ?, 'active', ?, ?, ?)",
        (owner, "repo", f"https://github.com/{owner}/repo", lane, position, deferred_at),
    )
    return cur.lastrowid


def job(target_id, state, finished_at=None, created_at=None):
    cur = conn.execute(
        "INSERT INTO jobs (target_id, commit_sha, state, priority, created_at, started_at, "
        "finished_at) VALUES (?, 'abc123', ?, 0, ?, ?, ?)",
        (target_id, state, created_at or finished_at or now, finished_at, finished_at),
    )
    return cur.lastrowid


def finding(job_id, state, n):
    conn.execute(
        "INSERT INTO findings (job_id, tool, rule_id, severity, path, line, message, "
        "fingerprint, triage_state, created_at) "
        "VALUES (?, 'ast-grep', 'rule', 'medium', 'a.py', ?, 'msg', ?, ?, ?)",
        (job_id, n, f"fp-{job_id}-{n}", state, now),
    )


print("T1 done-inside-rescan-window targets move to Finished")
fin_recent = target("recent", "user", 0)
fin_job = job(fin_recent, "done", now - 3600_000)
finding(fin_job, "true", 1)
finding(fin_job, "true", 2)
finding(fin_job, "false", 3)
fin_agent = target("recent-agent", "agent", 0)
job(fin_agent, "done", now - 7200_000)
due = target("due", "user", 1)
due_job = job(due, "done", now - 30 * 86_400_000)
active = target("active", "user", 2)
job(active, "queued", created_at=now)
deferred = target("archived", "agent", 1, deferred_at=now - 60_000)
job(deferred, "failed", now - 60_000)
conn.commit()

lanes = queries.boards(conn)
finished_ids = [r["id"] for r in lanes["finished"]]
check("finished contains both recent done targets",
      finished_ids == [fin_recent, fin_agent], finished_ids)
check("finished excluded from prioritized lane", fin_recent not in [r["id"] for r in lanes["user"]])
check("finished excluded from agent lane", fin_agent not in [r["id"] for r in lanes["agent"]])
check("due-for-rescan target stays in queue board",
      due in [r["id"] for r in lanes["user"]], [r["id"] for r in lanes["user"]])
check("active queued target stays in queue board", active in [r["id"] for r in lanes["user"]])
check("deferred target stays in Deferred", deferred in [r["id"] for r in lanes["deferred"]])
row = next(r for r in lanes["finished"] if r["id"] == fin_recent)
check("last_findings counts the finished job", row["last_findings"] == 3, row["last_findings"])
check("last_true_count counts true findings", row["last_true_count"] == 2, row["last_true_count"])
pos = queries.queue_positions(conn)
check("finished targets have no queue number", fin_recent not in pos and fin_agent not in pos, pos)
check("remaining queue numbers stay gapless",
      sorted(pos.values()) == list(range(1, len(pos) + 1)), pos)

print("T2 template: collapsed Finished above Deferred, compact item")
body = render(
    "queue.html", page="queue", build=buildinfo.current(), global_paused=True,
    llm_block="", recon_enabled=True, update=update.load(conn), recon_pending=False,
    msg="", err="", **lanes)
check("finished section exists", 'id="finished"' in body)
check("finished is collapsed by default", '<details class="fold finished-fold" id="finished">' in body)
check("finished appears above deferred", body.index('id="finished"') < body.index('id="deferred"'))
check("finished tag is rendered", "state-finished" in body and ">finished</span>" in body)
check("scanned tag is gone", 'state-scanned' not in body and ">scanned<" not in body)
check("finding count shown", "3 findings" in body)
check("true count badge shown", "2 true" in body)
item = body[body.index('class="qitem finished"'):]
item = item[:item.index("</li>")]
check("finished item has exactly one action form", item.count('action="/queue/action"') == 1,
      item.count('action="/queue/action"'))
check("the one action is requeue/play", 'name="op" value="play"' in item)
check("finished item omits host/stars metadata", "stars" not in item and "github.com" not in item)

print("T3 the requeue button updates the lists")
state = play_target(conn, fin_recent)
check("play returns a queue message", "running" in state or "queued" in state, state)
after = queries.boards(conn)
check("requeued target left Finished", fin_recent not in [r["id"] for r in after["finished"]])
user_ids = [r["id"] for r in after["user"]]
check("requeued target is at the top of Prioritized Queue",
      user_ids and user_ids[0] == fin_recent, user_ids)
check("new job is queued", conn.execute(
    "SELECT state FROM jobs WHERE target_id = ? ORDER BY id DESC LIMIT 1",
    (fin_recent,)).fetchone()["state"] == "queued")

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
conn.close()
sys.exit(0 if ok else 1)
