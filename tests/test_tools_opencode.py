"""Agent file/shell tools follow OpenCode's tool design and output caps."""
import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from keikan import config as cfg, db, sandbox  # noqa: E402
from keikan.agent import Tools, loop  # noqa: E402
from keikan.agent import tools as agent_tools  # noqa: E402
from keikan.agent.tools import Workspace, WorkspaceError, register  # noqa: E402
from keikan.llm import Reply, ToolCall  # noqa: E402

fixture = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fixture"
conn = db.connect()
cfg.set_value(conn, "sandbox.backend", "local")
cfg.set_value(conn, "sandbox.allow_local", True)
cfg.set_value(conn, "agent.bash_net", False)
with db.tx(conn):
    tid = conn.execute(
        "INSERT INTO targets (host, owner, repo, url, state, lane, position, language) "
        "VALUES ('github.com', 'local', 'fixture-tools', "
        "'https://github.com/local/fixture-tools', 'active', 'user', 0, 'python') "
        "RETURNING id").fetchone()[0]
    jid = conn.execute(
        "INSERT INTO jobs (target_id, commit_sha, state, token_budget) "
        "VALUES (?, ?, 'scanning', 0) RETURNING id", (tid, "t" * 40)).fetchone()[0]
conn.commit()

env = sandbox.create_env(conn, jid, fixture)
ws = Workspace(conn, jid, fixture, env)
ok = True


def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("  PASS " if cond else "  FAIL ") + label + (f"  {extra}" if extra else ""))


def raises(fn, needle):
    try:
        fn()
    except WorkspaceError as exc:
        return needle.lower() in str(exc).lower(), str(exc)
    return False, "no error"


print("R1 read: OpenCode numbered output, 2000-line default, offsets and errors")
ws.write("work/many.txt", "".join(f"line {i}\n" for i in range(1, 2101)))
out = ws.read("work/many.txt")
check("read has OpenCode XML-ish wrapper",
      out.startswith("<path>work/many.txt</path>\n<type>file</type>\n<content>\n")
      and out.endswith("</content>"), out[:120])
check("read numbers lines with default 2000-line limit",
      "1: line 1" in out and "2000: line 2000" in out
      and "2001: line 2001" not in out)
check("read reports continuation offset",
      "(Showing lines 1-2000 of 2100. Use offset=2001 to continue.)" in out,
      out.splitlines()[-3:])
out2 = ws.read("work/many.txt", 2001, 100)
check("read offset continues to end of file",
      "2001: line 2001" in out2 and "2100: line 2100" in out2
      and "(End of file - total 2100 lines)" in out2)
ok_off, msg = raises(lambda: ws.read("work/many.txt", 0, 1), "offset")
check("read rejects offset < 1", ok_off, msg)
ok_off, msg = raises(lambda: ws.read("work/many.txt", 99999, 1), "out of range")
check("read rejects offset beyond EOF", ok_off and "2100 lines" in msg, msg)
ok_lim, msg = raises(lambda: ws.read("work/many.txt", 1, 0), "limit")
check("read rejects limit < 1", ok_lim, msg)

print("R2 read: line width, 50 KB byte cap, huge files, directories")
ws.write("work/wide.txt", "a" * 2500 + "\n")
wout = ws.read("work/wide.txt")
check("long line truncated at 2000 chars with OpenCode suffix",
      ("a" * 2000) + "... (line truncated to 2000 chars)" in wout
      and ("a" * 2001) not in wout)
ws.write("work/big.txt",
         "".join(f"{i:04d}-" + "x" * 295 + "\n" for i in range(400)))
bout = ws.read("work/big.txt")
check("read caps output at 50 KB with continuation footer",
      "(Output capped at 50 KB. Showing lines 1-" in bout
      and "Use offset=" in bout, bout.splitlines()[-3:])
next_off = int(bout.split("Use offset=")[1].split(" ")[0])
bout2 = ws.read("work/big.txt", next_off, 1)
check("read offset resumes after 50 KB cap",
      f"{next_off}: {next_off - 1:04d}-" in bout2, bout2[:120])
huge = ws.work / "huge.txt"
huge.write_text("first\n" + ("z" * 3_000_000) + "\nlast\n", encoding="utf-8")
hout = ws.read("work/huge.txt", 1, 1)
check("read streams sparse slices of files over 2 MB", "1: first" in hout)
dout = ws.read("work")
check("read lists directories OpenCode-style",
      "<type>directory</type>" in dout and "<entries>" in dout
      and "many.txt" in dout and "</entries>" in dout, dout[:120])
rout = ws.read("repo")
check("read lists repo root", "<type>directory</type>" in rout and "app/" in rout)

print("R3 grep: OpenCode grouping, include glob, case sensitivity, 100 cap")
ws.write("work/g1.js", "const needle = 1;\nNEEDLE\n")
ws.write("work/g2.py", "needle = 2\n")
gout = ws.grep("needle", "work", include="*.js")
check("grep groups by path with Found header",
      "Found 1 matches" in gout and "work/g1.js:" in gout
      and "  Line 1: const needle = 1;" in gout, gout)
check("grep include filters files", "g2.py" not in gout, gout)
gcase = ws.grep("NEEDLE", "work", include="*.js")
check("grep is case-sensitive by default",
      "Found 1 matches" in gcase and "Line 2: NEEDLE" in gcase
      and "Line 1:" not in gcase, gcase)
gnone = ws.grep("no-such-symbol-xyz", "work")
check("grep empty result matches OpenCode message", gnone == "No files found", gnone)
ws.write("work/many_matches.txt", "hit\n" * 150)
gcap = ws.grep("^hit$", "work", include="many_matches.txt")
check("grep caps at 100 matches with truncation notice",
      "Found 100 matches (more matches available)" in gcap
      and "(Results truncated. Consider using a more specific path or pattern.)" in gcap,
      gcap.splitlines()[:2])

print("R3b ripgrep backend, fallback parity, and ast-grep structural search")
ws.write("work/.github/hidden.js", "needle\n")
ws.write("work/node_modules/skipped.js", "needle\n")
rg_bin = agent_tools._find_binary("rg")
if rg_bin:
    calls = {"rg": 0}
    original_run = agent_tools.run_proc

    def spy_run(*args, **kwargs):
        calls["rg"] += 1
        return original_run(*args, **kwargs)

    agent_tools.run_proc = spy_run
    try:
        rgout = ws.grep("needle", "work", include="*.js")
    finally:
        agent_tools.run_proc = original_run
    check("grep uses the ripgrep backend when installed", calls["rg"] >= 1,
          (rg_bin, calls))
else:
    rgout = ""
    print("  note: ripgrep not installed here; exercising Python fallback only")
    rgout = ws.grep("needle", "work", include="*.js")
check("ripgrep finds hidden files and skips node_modules",
      "Found 2 matches" in rgout and "work/.github/hidden.js:" in rgout
      and "work/g1.js:" in rgout and "node_modules" not in rgout, rgout)

original_find = agent_tools._find_binary
agent_tools._find_binary = lambda name: None if name == "rg" else original_find(name)
try:
    pyout = ws.grep("needle", "work", include="*.js")
finally:
    agent_tools._find_binary = original_find
check("Python fallback matches ripgrep behavior",
      "Found 2 matches" in pyout and "work/.github/hidden.js:" in pyout
      and "work/g1.js:" in pyout and "node_modules" not in pyout, pyout)

ws.write("work/look.txt", "abc\n")
lookout = ws.grep(r"(?<=a)b", "work", include="look.txt")
check("lookbehind regex still works when ripgrep rejects it",
      "Found 1 matches" in lookout and "Line 1: abc" in lookout, lookout)

ws.write("work/struct.py", "eval(name)\neval( name )\nsafe(name)\n")
aout = ws.ast_grep("eval($X)", "python", "work", include="struct.py")
check("ast_grep returns structural matches grouped by path",
      "Found 2 matches" in aout and "work/struct.py:" in aout
      and "Line 1: eval(name)" in aout and "Line 2: eval( name )" in aout, aout)
aone = ws.ast_grep("eval($X)", "python", "work/struct.py")
check("ast_grep accepts a file path and include filter",
      "Found 2 matches" in aone, aone)
anone = ws.ast_grep("nomatch($X)", "python", "work", include="struct.py")
check("ast_grep empty result matches grep message", anone == "No files found", anone)
ok_pat, msg_pat = raises(lambda: ws.ast_grep("", "python"), "pattern")
check("ast_grep requires pattern", ok_pat, msg_pat)
ok_lang, msg_lang = raises(lambda: ws.ast_grep("eval($X)", "", "work"), "lang")
check("ast_grep requires lang", ok_lang, msg_lang)
ok_bad, msg_bad = raises(lambda: ws.ast_grep("eval($X)", "not-a-lang", "work"),
                         "lang")
check("ast_grep reports unsupported language clearly", ok_bad, msg_bad)
agent_tools._find_binary = lambda name: None if name in ("ast-grep", "sg") else original_find(name)
try:
    ok_missing, msg_missing = raises(lambda: ws.ast_grep("eval($X)", "python", "work"),
                                     "not installed")
finally:
    agent_tools._find_binary = original_find
check("ast_grep asks for installation when binary is missing", ok_missing, msg_missing)

print("R4 write/edit: OpenCode parameters, replaceAll, errors, CRLF")
wres = ws.write("work/notes.md", "hello\nworld\n")
check("write returns OpenCode success text", wres == "Wrote file successfully.", wres)
eres = ws.edit("work/notes.md", "world", "there")
check("edit returns OpenCode success text", eres == "Edit applied successfully.", eres)
check("edit applied", ws.read("work/notes.md").count("there") == 1)
ws.write("work/all.txt", "a a a\n")
ws.edit("work/all.txt", "a", "b", True)
all_out = ws.read("work/all.txt")
check("edit replaceAll replaces every occurrence",
      "1: b b b" in all_out, all_out)
ok_eq, msg = raises(lambda: ws.edit("work/all.txt", "b", "b"), "identical")
check("edit rejects identical old/new", ok_eq, msg)
ok_nf, msg = raises(lambda: ws.edit("work/all.txt", "missing", "x"), "could not find")
check("edit reports not found", ok_nf, msg)
(ws.work / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
ws.edit("work/crlf.txt", "two", "three")
raw = (ws.work / "crlf.txt").read_bytes()
check("edit preserves CRLF line endings", raw == b"one\r\nthree\r\n", raw)

print("R5 bash: OpenCode command/timeout/workdir and schemas")
tools = Tools()
register(ws, tools)
schemas = {s["function"]["name"]: s["function"]["parameters"]["properties"]
           for s in tools.openai()}
required = {s["function"]["name"]: set(s["function"]["parameters"]["required"])
            for s in tools.openai()}
check("read schema uses OpenCode parameters",
      set(schemas["read"]) >= {"filePath", "offset", "limit"}, schemas["read"])
check("grep schema uses OpenCode parameters",
      set(schemas["grep"]) >= {"pattern", "path", "include"}, schemas["grep"])
check("write schema uses OpenCode parameters",
      set(schemas["write"]) >= {"filePath", "content"}, schemas["write"])
check("edit schema uses OpenCode parameters",
      set(schemas["edit"]) >= {"filePath", "oldString", "newString", "replaceAll"},
      schemas["edit"])
check("bash schema uses OpenCode parameters",
      set(schemas["bash"]) >= {"command", "timeout", "workdir"}, schemas["bash"])
check("ast_grep schema exposes pattern/lang/path/include",
      set(schemas["ast_grep"]) >= {"pattern", "lang", "path", "include"}
      and required["ast_grep"] >= {"pattern", "lang"}, schemas["ast_grep"])
check("ast_grep is callable through the registry",
      "Found 2 matches" in tools.call("ast_grep", {
          "pattern": "eval($X)", "lang": "python", "path": "work",
          "include": "struct.py"}))
bout = tools.call("bash", {"command": "pwd", "workdir": "repo", "timeout": 5000})
check("bash runs in requested workdir", "repo" in bout and "exit" not in bout, bout)
check("bash default output is plain text",
      tools.call("bash", {"command": "echo hello"}) .strip() == "hello")
check("sleep is still refused",
      "not allowed" in tools.call("bash", {"command": "sleep 1"}))

print("R6 loop cap preserves OpenCode read output")
big = ws.work / "loopbig.txt"
big.write_text("".join(("y" * 190) + "\n" for _ in range(600)), encoding="utf-8")
captured = {}


class LoopStub:
    conf = {}

    def __init__(self):
        self.step = 0

    def chat(self, messages, tools=None, model=None):
        self.step += 1
        if self.step == 1:
            return Reply(text="", tool_calls=[
                ToolCall(id="r", name="read",
                         arguments={"filePath": "work/loopbig.txt"},
                         raw_arguments="")], finish_reason="tool_calls")
        captured["tool"] = messages[-1]["content"]
        return Reply(text="done", tool_calls=[], finish_reason="stop")


ltools = Tools()
register(ws, ltools)
loop.run(LoopStub(), ltools, "system", "task", finish_tool=None)
tool_msg = captured.get("tool", "")
check("50 KB read result is not truncated again by the loop",
      len(tool_msg) > 24_000 and tool_msg.endswith("</content>")
      and ". truncated (" not in tool_msg, (len(tool_msg), tool_msg[-80:]))

print("\nRESULT:", "all checks passed" if ok else "FAILURES ABOVE")
sandbox.destroy(conn, env)
conn.close()
sys.exit(0 if ok else 1)
