"""Review pass is offline source-reading only; sleep/wait commands are refused."""
import dataclasses
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, sandbox  # noqa: E402
from keikan.agent.tools import Workspace  # noqa: E402
from keikan.worker import review  # noqa: E402

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "agent.bash_net", True)
with db.tx(conn):
    tid = conn.execute(
        "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
        "VALUES ('github.com','local','fixture-policy',"
        "'https://github.com/local/fixture-policy','active','user',0,'python') "
        "RETURNING id").fetchone()[0]
    jid = conn.execute(
        "INSERT INTO jobs (target_id, commit_sha, state, token_budget) "
        "VALUES (?, ?, 'scanning', 0) RETURNING id", (tid, "p" * 40)).fetchone()[0]
conn.execute("DELETE FROM shell_audit")
conn.commit()

ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


env = sandbox.create_env(conn, jid, fixture)
res = sandbox.run_bash(conn, dataclasses.replace(env, bash_net=False),
                       "echo review", timeout_s=15)
policy = conn.execute("SELECT net_policy FROM shell_audit ORDER BY id DESC LIMIT 1").fetchone()[0]
check("review env forces network off even when agent.bash_net is on",
      policy == "off" and res.exit_code == 0, (policy, res.exit_code))
sandbox.run_bash(conn, env, "echo normal", timeout_s=15)
policy = conn.execute("SELECT net_policy FROM shell_audit ORDER BY id DESC LIMIT 1").fetchone()[0]
check("normal env still follows agent.bash_net", policy == "allow", policy)

ws = Workspace(conn, jid, fixture, env)
before = conn.execute("SELECT COUNT(*) FROM shell_audit").fetchone()[0]
out = ws.bash("sleep 5; echo done")
after = conn.execute("SELECT COUNT(*) FROM shell_audit").fetchone()[0]
check("sleep command refused without running", "not allowed" in out and after == before,
      (out, before, after))
out2 = ws.bash("echo hi && sleep 2")
check("chained sleep refused too", "not allowed" in out2, out2)

for label, text in [("review system", review.SYSTEM),
                    ("reviewer system", review.REVIEWER_SYSTEM),
                    ("explorer system", review.EXPLORER_SYSTEM)]:
    check(f"{label} forbids network side quests",
          "network" in text and "repo/" in text, label[:80])
check("review system forbids sleep/provenance/PDF side quests",
      "do not sleep" in review.SYSTEM and "audit PDFs" in review.SYSTEM
      and "upstream repositories" in review.SYSTEM)
check("unit reviewer prompt keeps work in-unit and prefers dedicated tools",
      "do not audit other units or chase unrelated callers" in review.REVIEWER_SYSTEM
      and "Prefer `read`, `grep` and `ast_grep` over shell commands" in review.REVIEWER_SYSTEM
      and "Stop exploring once the two passes" in review.REVIEWER_SYSTEM)

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sandbox.destroy(conn, env)
conn.close()
sys.exit(0 if ok else 1)
