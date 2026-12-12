import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from keikan import db  # noqa: E402
from keikan.worker import scanners  # noqa: E402

root = pathlib.Path(__file__).resolve().parents[1] / "var" / "tmp" / "scan-fixture"
(root / "app").mkdir(parents=True, exist_ok=True)
(root / "app" / "danger.py").write_text(
    "import os\n"
    "import subprocess\n"
    "import pickle\n"
    "import yaml\n"
    "\n"
    "def handler(request):\n"
    "    name = request.args['name']\n"
    "    os.system('ping ' + name)\n"
    "    subprocess.run('ls ' + name, shell=True)\n"
    "    eval(name)\n"
    "    pickle.loads(request.data)\n"
    "    yaml.load(request.data)\n"
    "    return name\n",
    encoding="utf-8",
)
(root / "app" / "web.js").write_text(
    "const cp = require('child_process');\n"
    "function handle(req, res, el) {\n"
    "  cp.exec('ls ' + req.query.dir);\n"
    "  el.innerHTML = req.query.html;\n"
    "  eval(req.query.code);\n"
    "  const agent = new https.Agent({ rejectUnauthorized: false });\n"
    "}\n",
    encoding="utf-8",
)
(root / "app" / "safe.py").write_text(
    "def ok(x):\n"
    "    return len(x)\n",
    encoding="utf-8",
)

conn = db.connect()
db.migrate(conn)
tid = conn.execute(
    "INSERT INTO targets (host, owner, repo, url, state, lane, position) "
    "VALUES ('github.com','demo','fixture','https://github.com/demo/fixture','active','user',0)"
    " ON CONFLICT(host, owner, repo) DO UPDATE SET last_seen = unixepoch()*1000"
    " RETURNING id").fetchone()["id"]
jid = conn.execute(
    "INSERT INTO jobs (target_id, commit_sha, state, token_budget) VALUES (?, 'deadbeef', 'scanning', 1000)"
    " ON CONFLICT(target_id, commit_sha) DO UPDATE SET state = 'scanning'"
    " RETURNING id", (tid,)).fetchone()["id"]
conn.commit()

print("inventory:", scanners.inventory())
found = scanners.run(conn, jid, root)
print(f"\n{len(found)} candidates")
for c in found:
    print(f"  {c.severity:8} {c.tool:9} {c.rule_id:24} {c.path}:{c.line}  cap={c.capability}")
rows = conn.execute("SELECT rule_id, severity, path, line, triage_state FROM findings "
                    "WHERE job_id=? ORDER BY id", (jid,)).fetchall()
print(f"\n{len(rows)} rows stored, all pending:", {r["triage_state"] for r in rows})
runs = conn.execute("SELECT tool, tool_version, exit_code, error FROM scan_runs WHERE job_id=?",
                    (jid,)).fetchall()
for r in runs:
    print("  run:", dict(r))
conn.close()
