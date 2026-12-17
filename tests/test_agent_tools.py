import json
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, sandbox  # noqa: E402
from keikan.agent import Tools  # noqa: E402
from keikan.agent.tools import Workspace, WorkspaceError, register  # noqa: E402

repo = (pathlib.Path(__file__).resolve().parents[1]
        / "var/cache/repos/github.com/expressjs/express/43fca52d28a422c8")
if not repo.is_dir():
    print("SKIP: cached express checkout missing (populate var/cache/repos first)")
    raise SystemExit(77)

conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "agent.bash_net", False)

env = sandbox.create_env(conn, 2, repo)
print("env:", env.as_dict())
ws = Workspace(conn, 2, repo, env)
print("layout:", sorted(p.name for p in env.root.iterdir()))

print("\nread:", ws.read("package.json", 1, 3).replace("\n", " | ")[:150])
print("grep:", ws.grep("createServer", limit=3).splitlines()[:2])
print("grep repo/: ", ws.grep("express", "repo/lib/express.js", limit=2).splitlines()[:1])

print("\nwrite:", ws.write("work/notes.md", "hello\nworld\n"))
print("edit:", ws.edit("work/notes.md", "world", "there"))
print("read work:", ws.read("work/notes.md").replace("\n", " | "))

print("\nbash:", ws.bash("pwd && ls repo | head -3 && echo $((6*7))").replace("\n", " | "))

for label, fn in [
    ("write into repo/", lambda: ws.write("repo/package.json", "x")),
    ("path escape", lambda: ws.read("../../etc/passwd")),
]:
    try:
        fn()
        print(f"  {label}: NO ERROR (bad)")
    except WorkspaceError as exc:
        print(f"  {label}: refused -> {exc}")

# the registry end-to-end
tools = Tools()
register(ws, tools)
print("\ntools:", tools.names())
print("registry read:", json.loads(json.dumps(tools.call("read", {"filePath": "work/notes.md"})))[:60])
print("registry unknown:", tools.call("nope", {})[:40])

sandbox.destroy(conn, env)
print("\nremoved:", not env.root.exists())
conn.close()
