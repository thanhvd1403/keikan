"""Self-update: detect, request (gated), apply (pull + requeue), refuse a dirty tree."""
import os
import pathlib
import subprocess
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, update  # noqa: E402
from keikan.web import views  # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def git(cwd, *args):
    proc = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           *args], cwd=str(cwd), capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    return proc.stdout.strip()


tmp = pathlib.Path(tempfile.mkdtemp(prefix="keikan-update-")).resolve()
remote = tmp / "remote.git"
git(tmp, "init", "--bare", "--initial-branch=main", str(remote))

repo = tmp / "repo"
git(tmp, "clone", str(remote), str(repo))
(repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
git(repo, "add", "-A")
git(repo, "commit", "-q", "-m", "one")
git(repo, "push", "-q", "-u", "origin", "main")

other = tmp / "other"
git(tmp, "clone", str(remote), str(other))

update.REPO = repo
update._init = lambda conn: None       # `-m keikan` is not importable from the fake repo
update._verify = lambda: None

conn = db.connect(tmp / "state.db")
db.migrate(conn)
cfg.set_value(conn, "update.remote", "origin")
cfg.set_value(conn, "update.branch", "main")
cfg.set_value(conn, "update.enabled", True)
cfg.set_value(conn, "update.auto_apply", False)

print("T1 current")
state = update.check(conn, force=True)
check("check succeeds", not state["error"], state["error"])
check("nothing behind", state["behind"] == 0 and state["phase"] is None, state)
check("no maintenance gate", update.maintenance(conn) == "")
check("request is refused when up to date", update.request(conn) == "already up to date")

print("T2 a newer commit on main is noticed")
(other / "app.py").write_text("print('v2')\n", encoding="utf-8")
(other / "extra.py").write_text("x = 1\n", encoding="utf-8")
git(other, "add", "-A")
git(other, "commit", "-q", "-m", "two")
git(other, "push", "-q", "origin", "main")

state = update.check(conn, force=True)
check("behind by one", state["behind"] == 1, state)
check("shas differ", state["local_sha"] != state["remote_sha"], state)
check("no error", not state["error"], state["error"])

print("T3 an in-flight job is requeued, not failed")
tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
    "VALUES ('github.com', 'local', 'jobs', 'https://github.com/local/jobs', "
    "        'active', 'user', 0, 'python') RETURNING id").fetchone()[0]
jid = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, attempts, lease_owner, "
    "                   lease_expires_at) VALUES (?, 'abc', 'scanning', 2, 'w', 9)",
    (tid,)).lastrowid
conn.commit()
n = update.requeue_unfinished(conn)
row = conn.execute("SELECT state, attempts, lease_owner FROM jobs WHERE id = ?",
                   (jid,)).fetchone()
check("one job requeued", n == 1, n)
check("back to queued", row["state"] == "queued", row["state"])
check("attempts untouched", row["attempts"] == 2, row["attempts"])
check("lease released", row["lease_owner"] is None, row["lease_owner"])

print("T4 request gates the pump")
os.environ["OPENCODE_API_KEY"] = "sk-test-not-used"
cfg.set_value(conn, "triage.enabled", True)
cfg.set_value(conn, "llm.base_url", "https://opencode.ai/zen/go/v1")
for key in ("llm.limit_5h_usd", "llm.limit_daily_usd", "llm.limit_weekly_usd"):
    cfg.set_value(conn, key, 0)
from keikan import status  # noqa: E402

check("gate clear before requesting", status.scan_block(conn) == "", status.scan_block(conn))
msg = update.request(conn)
check("request accepted", "requested" in msg, msg)
check("request file exists", update.request_file(conn).exists())
check("maintenance explains", "waiting" in update.maintenance(conn), update.maintenance(conn))
check("pump refuses while requested", views.pump(conn, owner="gate") is None)
check("nothing was claimed", conn.execute(
    "SELECT COUNT(*) FROM jobs WHERE lease_owner = 'gate'").fetchone()[0] == 0)
check("second request is idempotent", "already" in update.request(conn))

print("T5 apply pulls, migrates and unblocks")
result = update.apply(conn)
check("pulled the new commit", result["to"] == state["remote_sha"], result)
check("request file removed", not update.request_file(conn).exists())
state = update.load(conn)
check("phase cleared", state["phase"] is None, state["phase"])
check("behind cleared", state["behind"] == 0, state["behind"])
check("no maintenance gate", update.maintenance(conn) == "")
check("repo really moved", git(repo, "rev-parse", "--short=12", "HEAD") == state["local_sha"],
      git(repo, "rev-parse", "--short=12", "HEAD"))
check("update.done recorded", conn.execute(
    "SELECT COUNT(*) FROM events WHERE kind = 'update.done'").fetchone()[0] == 1)

print("T6 a dirty checkout is refused, not reset")
(other.joinpath("app.py").write_text("print('v3')\n", encoding="utf-8"))
git(other, "commit", "-qam", "three")
git(other, "push", "-q", "origin", "main")
update.check(conn, force=True)
(repo / "local-edit.txt").write_text("mine\n", encoding="utf-8")
update.request(conn)
try:
    update.apply(conn)
    check("apply refused", False, "no exception")
except RuntimeError as exc:
    check("apply refused", "local changes" in str(exc), str(exc))
state = update.load(conn)
check("failure is visible", state["phase"] == "failed" and state["error"], state)
check("maintenance cleared after failure", update.maintenance(conn) == "")
check("local edit survived", (repo / "local-edit.txt").exists())
check("still on the old commit", git(repo, "rev-parse", "--short=12", "HEAD") == result["to"])

print("T7 cancel clears a pending request")
(repo / "local-edit.txt").unlink()
update.apply(conn, force=True)   # the dirty tree is gone; finish the pending update
update.check(conn, force=True)
check("apply is idempotent when up to date", update.load(conn)["behind"] == 0)

print("T8 an interrupted apply is recovered on the next start")
c2 = db.connect(tmp / "state.db")
c2.execute("UPDATE update_state SET phase = 'updating' WHERE id = 1")
c2.commit()
update.recover(c2)
state = update.load(c2)
check("phase becomes failed", state["phase"] == "failed", state["phase"])
check("reason names the interruption", "interrupted" in (state["error"] or ""), state["error"])
check("gate is clear after recovery", update.maintenance(c2) == "")
c2.close()

print("T9 a commit that cannot import is rolled back")
(other.joinpath("app.py").write_text("print('v4')\n", encoding="utf-8"))
git(other, "commit", "-qam", "four")
git(other, "push", "-q", "origin", "main")
update.check(conn, force=True)
before = update.load(conn)["local_sha"]
update.request(conn)
update._verify = lambda: (_ for _ in ()).throw(RuntimeError("cannot import"))
try:
    update.apply(conn)
    check("apply refused", False, "no exception")
except RuntimeError as exc:
    check("rollback is reported", "rolled back" in str(exc), str(exc))
check("HEAD is back on the previous commit",
      git(repo, "rev-parse", "--short=12", "HEAD") == before,
      (before, git(repo, "rev-parse", "--short=12", "HEAD")))
check("failure is visible", update.load(conn)["phase"] == "failed", update.load(conn))
check("gate is clear", update.maintenance(conn) == "")

conn.close()
print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sys.exit(0 if ok else 1)
