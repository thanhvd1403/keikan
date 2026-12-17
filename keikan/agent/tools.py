"""File and shell tools, modelled on the ones an operator already knows.

The path contract is the important part. The job directory looks like this, both on
the host and inside the sandbox (where it is mounted at `/job`):

    <job>/repo/   the checkout, read-only evidence
    <job>/work/   writable scratch; bash starts here

Tools take paths relative to `<job>`, so `repo/src/app.js` and `work/patch.diff` mean
the same thing in the prompt, in `read`, and in `bash`. A bare path is repo-relative,
because that is what a finding cites.

`write` and `edit` refuse to touch `repo/`. Triage must not be able to alter the
evidence it is reasoning about — a scanner whose findings cannot be reproduced is
worthless.
"""

from __future__ import annotations

import os
import pathlib
import re
import sqlite3

from .. import sandbox

SKIP_DIRS = {".git", "node_modules", "vendor", "dist", "build", ".venv", "__pycache__"}
BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz", ".tgz",
    ".jar", ".war", ".class", ".so", ".dylib", ".dll", ".exe", ".bin", ".woff",
    ".woff2", ".ttf", ".otf", ".mp4", ".mp3", ".wasm", ".map",
}


class WorkspaceError(ValueError):
    pass


class Workspace:
    def __init__(self, conn: sqlite3.Connection, job_id: int, repo: pathlib.Path,
                 env: sandbox.Env):
        self.conn = conn
        self.job_id = job_id
        self.env = env
        self.root = env.root.resolve()
        self.work = env.work.resolve()
        self.repo = pathlib.Path(repo).resolve()
        # A symlink keeps the same relative layout on the host as the bind mounts
        # create inside the sandbox. Junctions are the Windows fallback: creating a
        # symlink needs a privilege a normal dev account does not have.
        link = self.root / "repo"
        if not link.exists() and not link.is_symlink():
            try:
                link.symlink_to(self.repo, target_is_directory=True)
            except OSError:
                if os.name == "nt":
                    import subprocess

                    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.repo)],
                                   capture_output=True, timeout=30)

    # ------------------------------------------------------------ paths
    def resolve(self, path: str, *, write: bool = False) -> pathlib.Path:
        raw = (path or "").strip().replace("\\", "/").lstrip("/")
        if raw.startswith("job/"):
            raw = raw[4:]
        if raw in ("", ".", "repo", "work"):
            raise WorkspaceError("expected a file path, not a directory")
        if raw.startswith("repo/"):
            base, rel = self.repo, raw[5:]
        elif raw.startswith("work/"):
            base, rel = self.work, raw[5:]
        else:
            base, rel = self.repo, raw
        target = (base / rel).resolve()
        if base != target and base not in target.parents:
            where = "repo" if base == self.repo else "work" if base == self.work else base.name
            raise WorkspaceError(f"{path!r} escapes {where}/")
        if write and (target == self.repo or self.repo in target.parents):
            raise WorkspaceError(
                "repo/ is read-only evidence; write to work/ instead "
                "(cp the file into work/ if you need to change it)")
        return target

    def display(self, path: pathlib.Path) -> str:
        """Always `repo/...` or `work/...`, never a host path.

        The model cites what it read; those citations have to match the paths in the
        findings table, which are repo-relative. Leaking `/var/lib/keikan/...` into a
        report would also make the report worthless to anyone else.
        """
        for base, label in ((self.repo, "repo"), (self.work, "work")):
            try:
                return f"{label}/{path.relative_to(base).as_posix()}"
            except ValueError:
                continue
        return path.name

    # ------------------------------------------------------------ read
    def read(self, path: str, offset: int = 1, limit: int = 400) -> str:
        target = self.resolve(path)
        if not target.is_file():
            raise WorkspaceError(f"not a file: {path}")
        if target.stat().st_size > 2 * 1024 * 1024:
            raise WorkspaceError("file is larger than 2 MB; grep it instead")
        if _looks_binary(target):
            raise WorkspaceError("binary file")
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        offset = max(1, int(offset or 1))
        limit = max(1, min(int(limit or 400), 1200))
        chunk = lines[offset - 1: offset - 1 + limit]
        header = f"# {self.display(target)} (lines {offset}-{offset + len(chunk) - 1} of {len(lines)})"
        return header + "\n" + "\n".join(chunk)

    def write(self, path: str, content: str) -> str:
        target = self.resolve(path, write=True)
        if target.suffix.lower() in BINARY_SUFFIXES:
            raise WorkspaceError("refusing to write a binary file")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} bytes to {self.display(target)}"

    def edit(self, path: str, old: str, new: str) -> str:
        target = self.resolve(path, write=True)
        if not target.is_file():
            raise WorkspaceError(f"not a file: {path}")
        text = target.read_text(encoding="utf-8", errors="replace")
        count = text.count(old)
        if count == 0:
            raise WorkspaceError("oldString not found; read the file first")
        if count > 1:
            raise WorkspaceError(f"oldString occurs {count} times; include more context")
        target.write_text(text.replace(old, new, 1), encoding="utf-8")
        line = text[: text.index(old)].count("\n") + 1
        return f"edited {self.display(target)} at line {line}"

    # ------------------------------------------------------------ grep
    def grep(self, pattern: str, path: str = "", max_hits: int = 60,
             ignore_case: bool = True) -> str:
        try:
            rx = re.compile(pattern, re.I if ignore_case else 0)
        except re.error as exc:
            raise WorkspaceError(f"bad regex: {exc}") from exc
        base = self.resolve(path) if path and path not in ("repo", "repo/") else self.repo
        if base.is_file():
            files = [base]
        else:
            files = list(_walk(base, self.repo))[:8000]
        hits: list[str] = []
        for file in files:
            if file.suffix.lower() in BINARY_SUFFIXES:
                continue
            try:
                if file.stat().st_size > 1024 * 1024:
                    continue
                with file.open("r", encoding="utf-8", errors="strict") as fh:
                    for number, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append(f"{self.display(file)}:{number}: {line.strip()[:220]}")
                            if len(hits) >= max_hits:
                                return "\n".join(hits) + f"\n… stopped at {max_hits} hits"
            except (UnicodeDecodeError, OSError):
                continue
        return "\n".join(hits) if hits else "no matches"

    # ------------------------------------------------------------ bash
    def bash(self, command: str, timeout_s: int | None = None) -> str:
        # Waiting inside a tool call holds the single slot and hides the turn from
        # background subagents; the harness already blocks on <subagent> reports.
        if re.match(r"^\s*(?:command\s+)?sleep(?:\s|$)", command or "") or re.search(
                r"(?:^|[;&|])\s*sleep\s", command or ""):
            return ("[exit 126]\nsleep/wait commands are not allowed; finish your turn "
                    "or continue other work — background subagent reports arrive "
                    "automatically.")
        result = sandbox.run_bash(self.conn, self.env, command, timeout_s=timeout_s)
        body = result.stdout
        if result.stderr:
            body += ("\n" if body else "") + "[stderr]\n" + result.stderr
        if not body.strip():
            body = "(no output)"
        note = f"[exit {result.exit_code}"
        if result.timed_out:
            note += ", timed out"
        if result.truncated:
            note += ", truncated"
        return f"{note}]\n{body}"


def _walk(base: pathlib.Path, repo: pathlib.Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            yield pathlib.Path(dirpath) / name


def _looks_binary(path: pathlib.Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"\x00" in fh.read(4096)
    except OSError:
        return True


def register(workspace: Workspace, tools) -> None:
    """Attach the four file/shell tools to a registry."""

    def read(args: dict) -> str:
        return workspace.read(args.get("path", ""), args.get("offset", 1),
                              args.get("limit", 400))

    def write(args: dict) -> str:
        return workspace.write(args.get("path", ""), args.get("content", ""))

    def edit(args: dict) -> str:
        return workspace.edit(args.get("path", ""), args.get("old", ""), args.get("new", ""))

    def grep(args: dict) -> str:
        return workspace.grep(args.get("pattern", ""), args.get("path", ""),
                              int(args.get("max_hits") or 60))

    def bash(args: dict) -> str:
        return workspace.bash(args.get("command", ""), args.get("timeout_s"))

    tools.add("read", "Read a file from the checkout. Paths are relative to the job: "
                      "`repo/src/app.js` (a bare path is repo-relative) or `work/notes.md`. "
                      "Returns numbered-prefix-free content with a line-range header.",
              {"path": {"type": "string", "description": "repo/… or work/… path"},
               "offset": {"type": "integer", "description": "first line (1-based)"},
               "limit": {"type": "integer", "description": "max lines, default 400"}},
              read, ["path"])
    tools.add("grep", "Search the checkout with a regular expression. Use it to find "
                      "callers, imports, sanitizers and route handlers before judging "
                      "reachability. Returns `path:line: text`.",
              {"pattern": {"type": "string", "description": "Python regex"},
               "path": {"type": "string", "description": "limit to a file or directory"},
               "max_hits": {"type": "integer"}},
              grep, ["pattern"])
    tools.add("bash", "Run a shell command inside an isolated environment that has "
                      "apt, python and node/npm. The shell starts in the job root: "
                      "`repo/` is the read-only checkout and `work/` is writable. "
                      "Network access depends on agent.bash_net (default on). "
                      "Commands are audited and time-limited.",
              {"command": {"type": "string", "description": "shell command (sh -lc)"},
               "timeout_s": {"type": "integer", "description": "default 120, max 600"}},
              bash, ["command"])
    tools.add("write", "Create or overwrite a file under `work/`. `repo/` is read-only "
                       "evidence and will be refused.",
              {"path": {"type": "string", "description": "work/… path"},
               "content": {"type": "string"}},
              write, ["path", "content"])
    tools.add("edit", "Replace an exact string in a file under `work/`. The old string "
                      "must occur exactly once.",
              {"path": {"type": "string", "description": "work/… path"},
               "old": {"type": "string"}, "new": {"type": "string"}},
              edit, ["path", "old", "new"])
