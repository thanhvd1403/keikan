"""Recon orchestration with a scripted model: live GitHub search, no LLM tokens."""
import json
import os
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db  # noqa: E402
from keikan.llm import Reply, ToolCall  # noqa: E402
from keikan.recon import agent as recon  # noqa: E402
from keikan.web import views  # noqa: E402

if os.environ.get("KEIKAN_TEST_NETWORK") != "1":
    print("SKIP: live GitHub search; set KEIKAN_TEST_NETWORK=1 to run")
    raise SystemExit(77)

conn = db.connect()
conn.execute("DELETE FROM targets WHERE owner IN ('screego','drakkan')")
conn.execute("DELETE FROM recon_runs")
conn.commit()

STEERING = "- prefer small, low-star repos with a security history\n- skip JS monorepos"
cfg.set_value(conn, "recon.instructions", STEERING)
SEEN = []

SCRIPT = [
    ToolCall(id="r1", name="github_search",
             arguments={"query": "language:go sftp server stars:>5000", "per_page": 5},
             raw_arguments=""),
    ToolCall(id="r2", name="add_target",
             arguments={"repo": "drakkan/sftpgo", "score": 0.8,
                        "reason": "SFTP/HTTP file server parsing untrusted paths and uploads",
                        "language": "Go", "stars": 12871},
             raw_arguments=""),
    ToolCall(id="r3", name="add_target",
             arguments={"repo": "drakkan/sftpgo", "score": 0.8,
                        "reason": "duplicate by design"},
             raw_arguments=""),
    ToolCall(id="r4", name="finish", arguments={"summary": "added one target"}, raw_arguments=""),
]


class StubLLM:
    configured = True
    session_id = "ses_recon"
    model = "stub-model"
    conf = {}

    def __init__(self, *a, **k):
        self.step = 0

    def why_unavailable(self):
        return ""

    def close(self):
        pass

    def chat(self, messages, tools=None, model=None):
        if not SEEN:
            SEEN.append(messages[0]["content"])
        call = SCRIPT[self.step]
        self.step += 1
        conn.execute("INSERT INTO llm_calls (purpose, model, tokens_in, tokens_out) "
                     "VALUES ('recon', 'stub-model', 900, 100)")
        conn.commit()
        return Reply(text="", tool_calls=[call], finish_reason="tool_calls")


recon.LLM = StubLLM  # type: ignore[assignment]
result = recon.run(conn)
print("result:", json.dumps(result, indent=1)[:600])

run = conn.execute("SELECT source, model, found, added, tokens, summary, error "
                   "FROM recon_runs ORDER BY id DESC LIMIT 1").fetchone()
print("recon_runs:", dict(run))
print("target:", dict(conn.execute(
    "SELECT owner, repo, lane, position, score, signal_json FROM targets "
    "WHERE repo = 'sftpgo'").fetchone() or {}))
print("events:", [r["kind"] for r in conn.execute(
    "SELECT kind FROM events ORDER BY id DESC LIMIT 3")])

assert result["added"] == ["drakkan/sftpgo"], result
assert run["added"] == 1 and run["tokens"] == 4000 and not run["error"]
row = conn.execute("SELECT lane, signal_json FROM targets WHERE repo='sftpgo'").fetchone()
assert row["lane"] == "agent" and "untrusted paths" in row["signal_json"]

print("\nsteering")
print("system prompt head:", SEEN[0][:60].replace("\n", " "))
assert "Operator steering" in SEEN[0], "steering section missing"
assert STEERING in SEEN[0], "operator text not appended verbatim"
assert SEEN[0].index("Operator steering") > SEEN[0].index("keikan's recon agent")
# clearing the field must fall back to the stock prompt, not leave an empty section
views.set_config(conn, "recon.instructions", "", text=True)
assert cfg.get(conn, "recon.instructions") == ""
assert recon.system_prompt(cfg.load(conn)) == recon.SYSTEM
# plain text posts as text: no JSON quoting to escape
views.set_config(conn, "recon.instructions", "- line one\n- line two", text=True)
assert cfg.get(conn, "recon.instructions") == "- line one\n- line two"
assert "- line one\n- line two" in recon.system_prompt(cfg.load(conn))
try:
    views.set_config(conn, "recon.instructions", "x" * 4001, text=True)
    raise AssertionError("over-long text was accepted")
except ValueError as exc:
    assert "4000" in str(exc), exc
views.set_config(conn, "recon.instructions", "", text=True)
print("steering round-trip OK")

print("\nOK")
conn.close()
