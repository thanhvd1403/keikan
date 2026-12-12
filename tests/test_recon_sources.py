import os
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import db  # noqa: E402
from keikan.recon import github  # noqa: E402
from keikan.recon.mcp import McpClient  # noqa: E402

if os.environ.get("KEIKAN_TEST_NETWORK") != "1":
    print("SKIP: live GitHub/Exa; set KEIKAN_TEST_NETWORK=1 to run")
    raise SystemExit(77)

conn = db.connect()
print("search budget before:", round(github.remaining(conn), 1))
data = github.search(conn, "language:go http server stars:>5000 pushed:>2026-06-01", 8)
items = github.summarise(data, 8)
print(f"total_count={data.get('total_count')} shown={len(items)}")
for i in items:
    print(f"  {i['repo']:40} {i['stars']:>7}  {i['language']}  {i['pushed_at']}  {(i['description'] or '')[:50]}")
print("search budget after:", round(github.remaining(conn), 1))

print("\nexa mcp:")
client = McpClient("https://mcp.exa.ai/mcp", name="exa")
try:
    tools = client.list_tools()
    print("  tools:", [t["name"] for t in tools])
    text = client.call("web_search_exa", {
        "query": "recent GitHub repository path traversal vulnerability advisory 2026",
        "objective": "find repositories with public security advisories worth scanning",
        "numResults": 3,
    })
    print("  result chars:", len(text))
    print("  ", text[:400].replace("\n", " | "))
finally:
    client.close()
conn.close()
