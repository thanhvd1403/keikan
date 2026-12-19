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

The tool shapes, parameter names, success messages, pagination and output limits
follow OpenCode's file/shell tools (anomalyco/opencode, MIT; reference files
`packages/opencode/src/tool/read.ts`, `grep.ts`, `write.ts`, `edit.ts`, `shell.ts` and
`truncate.ts` at tag `v1.19.4`; see `THIRD_PARTY_NOTICES.md`). The one deliberate
difference is the job-relative path contract above instead of absolute host paths:
the agent must cite `repo/...` and must not see host paths.
"""

from __future__ import annotations

import fnmatch
import json
import os
import pathlib
import re
import sqlite3
import sys
import uuid

from .. import config as cfg
from .. import sandbox
from ..proc import run as run_proc, which

# OpenCode read/truncate limits (packages/opencode/src/tool/read.ts and truncate.ts).
READ_DEFAULT_LIMIT = 2000
MAX_LINE_LENGTH = 2000
MAX_LINE_SUFFIX = f"... (line truncated to {MAX_LINE_LENGTH} chars)"
MAX_OUTPUT_BYTES = 50 * 1024
MAX_OUTPUT_LABEL = f"{MAX_OUTPUT_BYTES // 1024} KB"
MAX_OUTPUT_LINES = 2000
GREP_LIMIT = 100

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
    def resolve(self, path: str, *, write: bool = False,
                allow_root: bool = False) -> pathlib.Path:
        raw = (path or "").strip().replace("\\", "/").lstrip("/")
        if raw.startswith("job/"):
            raw = raw[4:]
        if raw in ("", "."):
            if allow_root:
                return self.repo
            raise WorkspaceError("expected a file path, not a directory")
        if raw in ("repo", "repo/"):
            if allow_root:
                return self.repo
            raise WorkspaceError("expected a file path, not a directory")
        if raw in ("work", "work/"):
            if allow_root:
                return self.work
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
        path = pathlib.Path(path)
        for base, label in ((self.repo, "repo"), (self.work, "work")):
            try:
                rel = path.relative_to(base).as_posix()
            except ValueError:
                continue
            return label if rel in ("", ".") else f"{label}/{rel}"
        return path.name

    # ------------------------------------------------------------ read
    @staticmethod
    def _positive_int(value, default: int, name: str) -> int:
        if value is None:
            return default
        if isinstance(value, bool):
            raise WorkspaceError(f"{name} must be an integer")
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise WorkspaceError(f"{name} must be an integer") from exc
        if number < 1:
            raise WorkspaceError(f"{name} must be greater than or equal to 1")
        return number

    def read(self, path: str, offset: int | None = 1,
             limit: int | None = READ_DEFAULT_LIMIT) -> str:
        target = self.resolve(path, allow_root=True)
        off = self._positive_int(offset, 1, "offset")
        lim = self._positive_int(limit, READ_DEFAULT_LIMIT, "limit")
        if not target.exists():
            raise WorkspaceError(f"File not found: {self.display(target)}")
        if target.is_dir():
            return self._list_dir(target, off, lim)
        if not target.is_file():
            raise WorkspaceError(f"not a file: {self.display(target)}")
        if target.suffix.lower() in BINARY_SUFFIXES or _looks_binary(target):
            raise WorkspaceError(f"Cannot read binary file: {self.display(target)}")

        raw, count, cut, more = self._read_lines(target, off, lim)
        if count < off and not (count == 0 and off == 1):
            raise WorkspaceError(
                f"Offset {off} is out of range for this file ({count} lines)")
        last = off + len(raw) - 1
        nxt = last + 1
        output = "\n".join([
            f"<path>{self.display(target)}</path>",
            "<type>file</type>",
            "<content>",
            "",
        ])
        output += "\n".join(f"{i + off}: {line}" for i, line in enumerate(raw))
        if cut:
            output += (f"\n\n(Output capped at {MAX_OUTPUT_LABEL}. Showing lines "
                       f"{off}-{last}. Use offset={nxt} to continue.)")
        elif more:
            output += (f"\n\n(Showing lines {off}-{last} of {count}. "
                       f"Use offset={nxt} to continue.)")
        else:
            output += f"\n\n(End of file - total {count} lines)"
        output += "\n</content>"
        return output

    def _read_lines(self, target: pathlib.Path, offset: int, limit: int
                    ) -> tuple[list[str], int, bool, bool]:
        raw: list[str] = []
        bytes_used = 0
        count = 0
        cut = False
        more = False
        with target.open("r", encoding="utf-8", errors="replace", newline=None) as fh:
            for text in fh:
                text = text.rstrip("\n")
                count += 1
                if count < offset:
                    continue
                if len(raw) >= limit:
                    more = True
                    continue
                line = (text if len(text) <= MAX_LINE_LENGTH else
                        text[:MAX_LINE_LENGTH] + MAX_LINE_SUFFIX)
                size = len(line.encode("utf-8")) + (1 if raw else 0)
                if bytes_used + size > MAX_OUTPUT_BYTES:
                    cut = True
                    more = True
                    break
                raw.append(line)
                bytes_used += size
        return raw, count, cut, more

    def _list_dir(self, target: pathlib.Path, offset: int, limit: int) -> str:
        try:
            entries = sorted(target.iterdir(),
                             key=lambda p: (not p.is_dir(), p.name.lower(), p.name))
        except OSError as exc:
            raise WorkspaceError(str(exc)) from exc
        names = [p.name + ("/" if p.is_dir() else "") for p in entries]
        start = offset - 1
        sliced = names[start:start + limit]
        truncated = start + len(sliced) < len(names)
        output = [
            f"<path>{self.display(target)}</path>",
            "<type>directory</type>",
            "<entries>",
            "\n".join(sliced),
        ]
        if truncated:
            output.append(
                f"(Showing {len(sliced)} of {len(names)} entries. Use 'offset' "
                f"parameter to read beyond entry {offset + len(sliced)})")
        else:
            output.append(f"({len(names)} entries)")
        output.append("</entries>")
        return "\n".join(output)

    # ------------------------------------------------------------ write/edit
    def write(self, file_path: str, content: str) -> str:
        target = self.resolve(file_path, write=True)
        if target.suffix.lower() in BINARY_SUFFIXES:
            raise WorkspaceError("refusing to write a binary file")
        text = "" if content is None else str(content)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        return "Wrote file successfully."

    def edit(self, file_path: str, old_string: str, new_string: str,
             replace_all: bool = False) -> str:
        target = self.resolve(file_path, write=True)
        old_string = "" if old_string is None else str(old_string)
        new_string = "" if new_string is None else str(new_string)
        if old_string == new_string:
            raise WorkspaceError("No changes to apply: oldString and newString are identical.")
        if old_string == "":
            if target.exists():
                raise WorkspaceError(
                    "oldString cannot be empty when editing an existing file. Provide the "
                    "exact text to replace, or use write for an intentional full-file "
                    "replacement.")
            if target.suffix.lower() in BINARY_SUFFIXES:
                raise WorkspaceError("refusing to write a binary file")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8", newline="") as fh:
                fh.write(new_string)
            return "Edit applied successfully."
        if not target.exists():
            raise WorkspaceError(f"File {self.display(target)} not found")
        if target.is_dir():
            raise WorkspaceError(f"Path is a directory, not a file: {self.display(target)}")
        with target.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            content = fh.read()

        ending = "\r\n" if "\r\n" in content else "\n"

        def normalize(text: str) -> str:
            return text.replace("\r\n", "\n")

        def convert(text: str) -> str:
            text = normalize(text)
            return text.replace("\n", "\r\n") if ending == "\r\n" else text

        old = convert(old_string)
        new = convert(new_string)
        count = content.count(old)
        if count == 0:
            raise WorkspaceError(
                "Could not find oldString in the file. It must match exactly, including "
                "whitespace, indentation, and line endings.")
        if count > 1 and not replace_all:
            raise WorkspaceError(
                "Found multiple matches for oldString. Provide more surrounding context "
                "to make the match unique.")
        updated = content.replace(old, new) if replace_all else content.replace(old, new, 1)
        with target.open("w", encoding="utf-8", newline="") as fh:
            fh.write(updated)
        return "Edit applied successfully."

    # ------------------------------------------------------------ search
    def _search_base(self, path: str) -> pathlib.Path:
        raw_path = (path or "").strip()
        if raw_path in ("", ".", "repo", "repo/", "work", "work/"):
            base = self.repo if raw_path in ("", ".", "repo", "repo/") else self.work
        else:
            base = self.resolve(raw_path, allow_root=True)
        if not base.exists():
            raise WorkspaceError(f"File not found: {self.display(base)}")
        return base

    def grep(self, pattern: str, path: str = "", include: str | None = None, *,
             limit: int = GREP_LIMIT) -> str:
        if not pattern:
            raise WorkspaceError("pattern is required")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise WorkspaceError(f"bad regex: {exc}") from exc
        base = self._search_base(path)
        limit = max(1, int(limit or GREP_LIMIT))
        rg = _find_binary("rg")
        if rg:
            result = self._grep_ripgrep(rg, pattern, base, include, limit)
            if result is not None:
                return result
        return self._grep_python(pattern, base, include, limit)

    def _grep_ripgrep(self, rg: str, pattern: str, base: pathlib.Path,
                      include: str | None, limit: int) -> str | None:
        if base.is_file():
            cwd, target = base.parent, base.name
        else:
            cwd, target = base, "."
        argv = [rg, "--json", "--hidden", "--no-ignore", "--color", "never",
                "--threads", "1", "--max-filesize", "1M"]
        for pat in _include_patterns(include):
            argv += ["--glob", pat]
        # Keep parity with the Python walker: explicit excluded directories, even
        # when a repository's ignore rules would hide more or less than SKIP_DIRS.
        for name in sorted(SKIP_DIRS):
            argv += ["--glob", f"!**/{name}/**"]
        argv += ["--", pattern, target]
        res = run_proc(argv, cwd=cwd, env=_tool_env(), timeout_s=30,
                       max_output_bytes=4 * 1024 * 1024)
        if res.timed_out:
            raise WorkspaceError(
                "grep timed out after 30s; narrow path/include or simplify the pattern")
        # Exit 2 means ripgrep rejected the pattern/path (e.g. look-around); fall back
        # to Python's regex engine so supported patterns keep working.
        if res.exit_code not in (0, 1):
            return None
        hits, truncated = _parse_rg_json(res.stdout, cwd, self, limit)
        if res.truncated and hits:
            truncated = True
        return _format_hits(hits, truncated, limit)

    def _grep_python(self, pattern: str, base: pathlib.Path,
                     include: str | None, limit: int) -> str:
        rx = re.compile(pattern)
        if base.is_file():
            files = [base]
        else:
            files = list(_walk(base))[:8000]
        matcher = _include_matcher(include)
        hits: list[tuple[str, int, str]] = []
        truncated = False
        for file in files:
            if file.suffix.lower() in BINARY_SUFFIXES:
                continue
            try:
                rel = file.relative_to(base).as_posix()
            except ValueError:
                rel = file.name
            if matcher is not None and not matcher(rel, file.name):
                continue
            try:
                if file.stat().st_size > 1024 * 1024:
                    continue
                with file.open("r", encoding="utf-8", errors="replace") as fh:
                    for number, line in enumerate(fh, 1):
                        if not rx.search(line):
                            continue
                        text = line.rstrip("\r\n")
                        if len(text) > MAX_LINE_LENGTH:
                            text = text[:MAX_LINE_LENGTH] + "..."
                        hits.append((self.display(file), number, text))
                        if len(hits) >= limit:
                            truncated = True
                            break
            except OSError:
                continue
            if truncated:
                break
        return _format_hits(hits, truncated, limit)

    def ast_grep(self, pattern: str, lang: str, path: str = "",
                 include: str | None = None, *, limit: int = GREP_LIMIT) -> str:
        """Structural search via the installed ast-grep binary (tree-sitter AST)."""
        if not pattern:
            raise WorkspaceError("pattern is required")
        lang = str(lang or "").strip()
        if not lang:
            raise WorkspaceError("lang is required (e.g. python, javascript, go)")
        exe = _find_binary("ast-grep") or _find_binary("sg")
        if not exe:
            raise WorkspaceError(
                "ast-grep is not installed on this host; use grep/read instead")
        base = self._search_base(path)
        limit = max(1, int(limit or GREP_LIMIT))
        if base.is_file():
            cwd, target = base.parent, base.name
        else:
            cwd, target = base, "."
        argv = [exe, "run", "--pattern", pattern, "--lang", lang,
                "--json=stream", "--color", "never", "--threads", "1"]
        for pat in _include_patterns(include):
            argv += ["--globs", pat]
        argv += ["--", target]
        res = run_proc(argv, cwd=cwd, env=_tool_env(), timeout_s=30,
                       max_output_bytes=4 * 1024 * 1024)
        if res.timed_out:
            raise WorkspaceError(
                "ast-grep timed out after 30s; narrow path/include or simplify the pattern")
        stderr = (res.stderr or "").strip()
        if res.exit_code not in (0, 1):
            detail = stderr.splitlines()[0] if stderr else f"exit {res.exit_code}"
            if "not supported" in stderr or "--lang" in stderr:
                raise WorkspaceError(
                    f"unsupported ast-grep language {lang!r}: {detail[:240]}")
            raise WorkspaceError(f"ast-grep failed: {detail[:300]}")
        if "ERROR node" in stderr:
            detail = stderr.splitlines()[0] if stderr else "pattern parse error"
            raise WorkspaceError(
                f"ast-grep could not parse the pattern cleanly ({detail[:240]}); "
                "check the pattern syntax and metavariables such as $X")
        hits, truncated = _parse_astgrep_json(res.stdout, cwd, self, limit)
        if res.truncated and hits:
            truncated = True
        return _format_hits(hits, truncated, limit)

    # ------------------------------------------------------------ bash
    def _resolve_workdir(self, workdir: str) -> str:
        raw = (workdir or "").strip().replace("\\", "/")
        if raw.startswith("job/"):
            raw = raw[4:]
        if raw.startswith("/"):
            if raw.startswith("/job/"):
                raw = raw[5:]
            else:
                raise WorkspaceError(f"workdir {workdir!r} must be relative to the job root")
        raw = raw.strip("/")
        if raw in ("", "."):
            return ""
        if raw == "repo" or raw.startswith("repo/"):
            target = (self.repo / raw[5:]).resolve()
            if target != self.repo and self.repo not in target.parents:
                raise WorkspaceError("workdir escapes repo/")
            logical = raw.rstrip("/")
        elif raw == "work" or raw.startswith("work/"):
            target = (self.work / raw[5:]).resolve()
            if target != self.work and self.work not in target.parents:
                raise WorkspaceError("workdir escapes work/")
            logical = raw.rstrip("/")
        else:
            target = (self.root / raw).resolve()
            if target != self.root and self.root not in target.parents:
                raise WorkspaceError(f"workdir {workdir!r} escapes the job directory")
            logical = target.relative_to(self.root).as_posix() if target != self.root else ""
        if not target.is_dir():
            raise WorkspaceError(f"workdir is not a directory: {workdir}")
        return logical

    def _save_truncated(self, body: str) -> pathlib.Path:
        self.work.mkdir(parents=True, exist_ok=True)
        target = self.work / f"tool-output-{uuid.uuid4().hex[:12]}.txt"
        target.write_text(body, encoding="utf-8")
        return target

    def bash(self, command: str, timeout: int | None = None,
             workdir: str | None = None) -> str:
        # Waiting inside a tool call holds the single slot and hides the turn from
        # background subagents; the harness already blocks on <subagent> reports.
        if re.match(r"^\s*(?:command\s+)?sleep(?:\s|$)", command or "") or re.search(
                r"(?:^|[;&|])\s*sleep\s", command or ""):
            return ("sleep/wait commands are not allowed; finish your turn "
                    "or continue other work — background subagent reports arrive "
                    "automatically.")
        timeout_ms: int | None = None
        if timeout is not None:
            try:
                timeout_ms = int(timeout)
            except (TypeError, ValueError) as exc:
                raise WorkspaceError(
                    f"Invalid timeout value: {timeout}. Timeout must be a positive number."
                ) from exc
            if timeout_ms < 1:
                raise WorkspaceError(
                    f"Invalid timeout value: {timeout}. Timeout must be a positive number.")
        timeout_s = timeout_ms / 1000.0 if timeout_ms is not None else None
        if timeout_ms is None:
            default_s = float(cfg.get(self.conn, "agent.bash_timeout_s", 120) or 120)
            effective_ms = int(default_s * 1000)
        else:
            effective_ms = timeout_ms
        logical_cwd = self._resolve_workdir(workdir) if workdir else ""
        result = sandbox.run_bash(self.conn, self.env, command,
                                  timeout_s=timeout_s,
                                  workdir=logical_cwd or None)
        body = result.stdout
        if result.stderr:
            if body and not body.endswith("\n"):
                body += "\n"
            body += result.stderr
        if not body.strip():
            body = "(no output)"
        lines = body.split("\n")
        total_bytes = len(body.encode("utf-8"))
        cut = result.truncated or len(lines) > MAX_OUTPUT_LINES or total_bytes > MAX_OUTPUT_BYTES
        if cut:
            tail, _ = _tail_text(body, MAX_OUTPUT_LINES, MAX_OUTPUT_BYTES)
            saved = self._save_truncated(body)
            body = (f"...output truncated...\n\nFull output saved to: "
                    f"{self.display(saved)}\n\n{tail}")
        if result.timed_out:
            body += (
                "\n\n<shell_metadata>\n"
                f"shell tool terminated command after exceeding timeout {effective_ms} ms. "
                "If this command is expected to take longer and is not waiting for "
                "interactive input, retry with a larger timeout value in milliseconds.\n"
                "</shell_metadata>"
            )
        return body


def _find_binary(name: str) -> str | None:
    found = which(name)
    if found:
        return found
    here = pathlib.Path(sys.executable).parent
    for candidate in (here / name, here / f"{name}.exe"):
        if candidate.exists():
            return str(candidate)
    return None


def _tool_env() -> dict[str, str]:
    """Only what a host search binary needs; never API keys or tokens."""
    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "LANG", "LC_ALL")
    return {k: v for k, v in os.environ.items() if k in keep}


def _display_search_path(path_text: str, cwd: pathlib.Path, ws: Workspace) -> str:
    path = pathlib.Path(path_text)
    if not path.is_absolute():
        path = cwd / path
    try:
        path = path.resolve()
    except OSError:
        pass
    return ws.display(path)


def _parse_rg_json(stdout: str, cwd: pathlib.Path, ws: Workspace,
                   limit: int) -> tuple[list[tuple[str, int, str]], bool]:
    hits: list[tuple[str, int, str]] = []
    truncated = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "match":
            continue
        data = event.get("data") or {}
        rel = (data.get("path") or {}).get("text") or ""
        if not rel:
            continue
        text_data = data.get("lines") or {}
        text = str(text_data.get("text") or "").rstrip("\r\n")
        if len(text) > MAX_LINE_LENGTH:
            text = text[:MAX_LINE_LENGTH] + "..."
        hits.append((_display_search_path(rel, cwd, ws),
                     int(data.get("line_number") or 0), text))
        if len(hits) >= limit:
            truncated = True
            break
    return hits, truncated


def _parse_astgrep_json(stdout: str, cwd: pathlib.Path, ws: Workspace,
                        limit: int) -> tuple[list[tuple[str, int, str]], bool]:
    hits: list[tuple[str, int, str]] = []
    truncated = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        rel = item.get("file") or ""
        if not rel:
            continue
        start = ((item.get("range") or {}).get("start") or {})
        line_no = int(start.get("line") or 0) + 1
        text = str(item.get("lines") or "").rstrip("\r\n")
        if "\r" in text or "\n" in text:
            text = " ".join(text.split())
        if len(text) > MAX_LINE_LENGTH:
            text = text[:MAX_LINE_LENGTH] + "..."
        hits.append((_display_search_path(rel, cwd, ws), line_no, text))
        if len(hits) >= limit:
            truncated = True
            break
    return hits, truncated


def _format_hits(hits: list[tuple[str, int, str]], truncated: bool,
                 limit: int) -> str:
    if not hits:
        return "No files found"
    total = len(hits)
    has_more = truncated or total == limit
    output = [f"Found {total} matches{' (more matches available)' if has_more else ''}"]
    current = ""
    for display_path, line_no, text in hits:
        if display_path != current:
            if current:
                output.append("")
            current = display_path
            output.append(f"{display_path}:")
        output.append(f"  Line {line_no}: {text}")
    if truncated:
        output.append("")
        output.append("(Results truncated. Consider using a more specific path or pattern.)")
    return "\n".join(output)


def _walk(base: pathlib.Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield pathlib.Path(dirpath) / name


def _expand_braces(pattern: str, budget: int = 64) -> list[str]:
    match = re.search(r"\{([^{}]+)\}", pattern)
    if not match:
        return [pattern]
    out: list[str] = []
    for alt in match.group(1).split(","):
        out.extend(_expand_braces(pattern[:match.start()] + alt + pattern[match.end():], budget))
        if len(out) >= budget:
            break
    return out[:budget]


def _include_patterns(include: str | None) -> list[str]:
    if not include:
        return []
    patterns = []
    for chunk in str(include).split(","):
        chunk = chunk.strip()
        if chunk:
            patterns.extend(p[2:] if p.startswith("./") else p
                            for p in _expand_braces(chunk))
    return patterns


def _include_matcher(include: str | None):
    patterns = _include_patterns(include)
    if not patterns:
        return None

    def matches(rel: str, name: str) -> bool:
        for pat in patterns:
            if fnmatch.fnmatchcase(rel, pat):
                return True
            if "/" not in pat and fnmatch.fnmatchcase(name, pat):
                return True
        return False

    return matches


def _tail_text(text: str, max_lines: int, max_bytes: int) -> tuple[str, bool]:
    lines = text.split("\n")
    if len(lines) <= max_lines and len(text.encode("utf-8")) <= max_bytes:
        return text, False
    out: list[str] = []
    used = 0
    for line in reversed(lines):
        if len(out) >= max_lines:
            break
        size = len(line.encode("utf-8")) + (1 if out else 0)
        if used + size > max_bytes:
            if not out:
                data = line.encode("utf-8")[-max_bytes:]
                while data and (data[0] & 0xC0) == 0x80:
                    data = data[1:]
                out.insert(0, data.decode("utf-8", "replace"))
            break
        out.insert(0, line)
        used += size
    return "\n".join(out), True


def _looks_binary(path: pathlib.Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"\x00" in fh.read(4096)
    except OSError:
        return True


def register(workspace: Workspace, tools) -> None:
    """Attach the file, search and shell tools to a registry."""

    def read(args: dict) -> str:
        path = args.get("filePath", args.get("path", ""))
        return workspace.read(path, args.get("offset"), args.get("limit"))

    def write(args: dict) -> str:
        path = args.get("filePath", args.get("path", ""))
        return workspace.write(path, args.get("content", ""))

    def edit(args: dict) -> str:
        path = args.get("filePath", args.get("path", ""))
        old = args.get("oldString", args.get("old", ""))
        new = args.get("newString", args.get("new", ""))
        return workspace.edit(path, old, new, bool(args.get("replaceAll", False)))

    def grep(args: dict) -> str:
        return workspace.grep(args.get("pattern", ""), args.get("path", "") or "",
                              args.get("include"))

    def ast_grep(args: dict) -> str:
        return workspace.ast_grep(
            args.get("pattern", ""),
            args.get("lang", args.get("language", "")) or "",
            args.get("path", "") or "",
            args.get("include"),
        )

    def bash(args: dict) -> str:
        return workspace.bash(args.get("command", ""), args.get("timeout"),
                              args.get("workdir"))

    tools.add(
        "read",
        "Read a file or directory from the job. If the path does not exist, an error is "
        "returned. Paths are relative to the job root: `repo/src/app.js` (a bare path is "
        "repo-relative), `work/notes.md`, or `repo`/`work` for a directory listing. "
        "By default up to 2000 lines are returned from the start of the file; use "
        "`offset` (1-indexed line number) to read later sections. Contents are prefixed "
        "as `<line>: <content>`; directory entries are one per line with a trailing `/` "
        "for subdirectories. Any line longer than 2000 characters is truncated and "
        "output is capped at 50 KB with an offset continuation footer. Use `grep` for "
        "large files or long lines. Call this tool in parallel for multiple files; "
        "avoid tiny repeated slices (read a larger window if you need context).",
        {"filePath": {"type": "string",
                      "description": "repo/… or work/… path, relative to the job root"},
         "offset": {"type": "integer",
                    "description": "The line number to start reading from (1-indexed)"},
         "limit": {"type": "integer",
                   "description": "The maximum number of lines to read (defaults to 2000)"}},
        read, ["filePath"])
    tools.add(
        "grep",
        "Fast content search tool that works with any codebase size (ripgrep backend "
        "when installed, Python fallback otherwise). Searches file contents with a "
        "regular expression (case-sensitive) and returns grouped file paths, line "
        "numbers and matching lines (up to 100 matches). Filter files with `include` "
        "(e.g. \"*.js\", \"*.{ts,tsx}\"). Paths are relative to the job root; `path` "
        "defaults to `repo/`. Prefer `ast_grep` for structural code patterns, use "
        "`read` to inspect a matching file, and `bash` if you need counts.",
        {"pattern": {"type": "string",
                     "description": "The regex pattern to search for in file contents"},
         "path": {"type": "string",
                  "description": "The directory or file to search in. Defaults to repo/."},
         "include": {"type": "string",
                     "description": "File pattern to include in the search "
                                    "(e.g. \"*.js\", \"*.{ts,tsx}\")"}},
        grep, ["pattern"])
    tools.add(
        "ast_grep",
        "Structural code search using ast-grep tree-sitter patterns. Unlike regex, "
        "patterns match code structure and ignore formatting: use metavariables such "
        "as `$X` (one node) and `$$$ARGS` (zero or more nodes), e.g. pattern "
        "`eval($X)` with lang `python`, or `exec($X, $$$ARGS)` with lang `javascript`. "
        "Returns grouped file paths, line numbers and matched source lines (up to 100 "
        "matches). Paths are relative to the job root; `path` defaults to `repo/`; "
        "filter files with `include` (e.g. \"*.py\", \"*.{ts,tsx}\").",
        {"pattern": {"type": "string",
                     "description": "The ast-grep structural pattern "
                                    "(e.g. \"eval($X)\", \"db.query($Q, $$$ARGS)\")"},
         "lang": {"type": "string",
                  "description": "Language for parsing the pattern and files, e.g. "
                                 "python, javascript, typescript, tsx, go, rust, "
                                 "ruby, java, c, cpp, csharp, php, bash"},
         "path": {"type": "string",
                  "description": "The directory or file to search in. Defaults to repo/."},
         "include": {"type": "string",
                     "description": "File pattern to include in the search "
                                    "(e.g. \"*.js\", \"*.{ts,tsx}\")"}},
        ast_grep, ["pattern", "lang"])
    tools.add(
        "bash",
        "Executes a given bash command with optional timeout, ensuring proper handling "
        "and security measures. Commands run inside the job sandbox: `repo/` is the "
        "read-only checkout, `work/` is writable scratch, and the default working "
        "directory is the job root. Use the `workdir` parameter instead of `cd`. "
        "Prefer dedicated tools over shell file commands: use Read instead of "
        "cat/head/tail, Grep instead of grep/rg, Edit instead of sed/awk, and Write "
        "instead of echo/cat heredocs. Quote paths with spaces. Commands can be chained "
        "with `&&` when they depend on each other. The command argument is required. "
        "`timeout` is optional in milliseconds (default 120000). Output is capped at "
        "2000 lines / 50 KB; if truncated, the full output is saved to a file under "
        "`work/` and the notice names it. Network access depends on agent.bash_net "
        "(default on); commands are audited and time-limited.",
        {"command": {"type": "string", "description": "The command to execute"},
         "timeout": {"type": "integer",
                     "description": "Optional timeout in milliseconds"},
         "workdir": {"type": "string",
                     "description": "The working directory to run the command in, "
                                    "relative to the job root (e.g. repo or work). "
                                    "Defaults to the job root. Use this instead of 'cd'."}},
        bash, ["command"])
    tools.add(
        "write",
        "Writes a file to the job's writable `work/` directory. This overwrites the "
        "existing file if there is one at the provided path. `repo/` is read-only "
        "evidence and will be refused; copy a file into `work/` if you need to change "
        "it. ALWAYS prefer editing an existing file with `edit`; never create "
        "documentation files unless explicitly requested. Returns `Wrote file "
        "successfully.`",
        {"filePath": {"type": "string",
                      "description": "The path to write under work/ (repo/ is refused)"},
         "content": {"type": "string",
                     "description": "The content to write to the file"}},
        write, ["filePath", "content"])
    tools.add(
        "edit",
        "Performs exact string replacements in files under `work/` (`repo/` is "
        "read-only evidence). You must read the file before editing. When editing text "
        "from Read output, preserve the exact indentation as it appears AFTER the line "
        "number prefix (`1: `); never include the line number prefix in oldString or "
        "newString. The edit fails if oldString is not found, or if it occurs multiple "
        "times unless replaceAll is true. Provide more surrounding context to make the "
        "match unique, or use replaceAll to change every instance. Returns `Edit "
        "applied successfully.`",
        {"filePath": {"type": "string",
                      "description": "The path to modify under work/ (repo/ is refused)"},
         "oldString": {"type": "string", "description": "The text to replace"},
         "newString": {"type": "string",
                       "description": "The text to replace it with (must be different "
                                      "from oldString)"},
         "replaceAll": {"type": "boolean",
                        "description": "Replace all occurrences of oldString "
                                       "(default false)"}},
        edit, ["filePath", "oldString", "newString"])
