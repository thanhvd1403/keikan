"""Recon prompt steers toward bounty repos; add_target stores bounty fields/tag data."""
import json
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.agent import Tools  # noqa: E402
from keikan.recon import agent as recon  # noqa: E402

conn = db.connect()
db.migrate(conn)

print("T1 migration and prompt")
cols = {r[1] for r in conn.execute("PRAGMA table_info(targets)")}
assert "bounty_detail" in cols, cols
prompt = recon.system_prompt(cfg.load(conn))
for needle in ("PAID bounty", "bounty_source", "bounty_detail", "bounty_max_usd",
               "no bounty"):
    assert needle.lower() in prompt.lower(), needle
assert "could not verify" in prompt.lower() and "rate-limited" in prompt.lower(), prompt
task = recon._task(conn, recon._snapshot(conn), cfg.load(conn))
for needle in ("bounty_source", "bounty_detail", "bounty_max_usd", "no bounty"):
    assert needle.lower() in task.lower(), needle
assert "rate-limited" in task.lower(), task
print("  prompt prioritises live paid bounty and tells the agent to fill the fields")

print("T2 add_target with and without bounty")
tools = Tools()
state = {"added": [], "seen": 0, "mcp": None}
recon._register(conn, tools, None, state, cfg.load(conn))

res = json.loads(tools.call("add_target", {
    "repo": "acme/widget", "reason": "parses untrusted archives", "score": 0.9,
    "bounty_source": "hackerone", "bounty_max_usd": 5000,
    "bounty_detail": "HackerOne: acme/widget in scope; max $5,000; verified live.",
}))
assert res.get("added") == "acme/widget" and res.get("bounty") is True, res
row = conn.execute("SELECT bounty_source, bounty_max_usd, bounty_detail, signal_json "
                   "FROM targets WHERE repo='widget'").fetchone()
assert row["bounty_source"] == "hackerone" and row["bounty_max_usd"] == 5000
assert "max $5,000" in row["bounty_detail"]
assert "hackerone" in row["signal_json"]

res2 = json.loads(tools.call("add_target", {
    "repo": "acme/plain", "reason": "handles HTTP input", "score": 0.4,
}))
assert res2.get("added") == "acme/plain" and res2.get("bounty") is False, res2
row2 = conn.execute("SELECT bounty_source, bounty_max_usd, bounty_detail "
                    "FROM targets WHERE repo='plain'").fetchone()
assert tuple(row2) == (None, None, None), tuple(row2)

print("T3 inconsistent bounty fields are rejected")
bad = json.loads(tools.call("add_target", {
    "repo": "acme/baddetail", "reason": "x", "bounty_detail": "some bounty info",
}))
assert "error" in bad and "bounty_source" in bad["error"], bad
assert conn.execute("SELECT COUNT(*) FROM targets WHERE repo='baddetail'").fetchone()[0] == 0
bad2 = json.loads(tools.call("add_target", {
    "repo": "acme/badmax", "reason": "x", "bounty_source": "hackerone",
    "bounty_max_usd": "lots",
}))
assert "error" in bad2 and "integer" in bad2["error"], bad2
print("\nOK")
conn.close()
