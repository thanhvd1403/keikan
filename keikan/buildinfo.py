"""Which code is actually running.

`__version__` is bumped by hand, so on a box that is deployed with
`git pull && systemctl restart` it is wrong most of the time. The checked-out commit
is the truth, and it is the first thing you want when a page looks different from the
code you just edited.

Resolved once per process (three git calls on the first render, then nothing) and
cached. Everything degrades to the version string: no git, no repository, no problem.
"""

from __future__ import annotations

import functools
import os
import pathlib
from dataclasses import dataclass

from . import __version__
from .proc import run

ROOT = pathlib.Path(__file__).resolve().parent.parent
SHORT_LEN = 7  # git's own default for an abbreviated commit


@dataclass(frozen=True)
class Build:
    sha: str = ""          # full 40-char commit
    date: str = ""         # YYYY-MM-DD, committer date
    ref: str = ""          # branch or tag name, best effort
    remote: str = ""       # https://host/owner/repo, no .git
    source: str = "version"  # git | env | version

    @property
    def short(self) -> str:
        return self.sha[:SHORT_LEN]

    @property
    def label(self) -> str:
        if self.source == "version" or not self.sha:
            return __version__
        date = self.date or "unknown"
        return f"{date} ({self.short})"

    @property
    def title(self) -> str:
        if not self.sha:
            return f"keikan {__version__} — not a git checkout"
        bits = [self.sha]
        if self.ref:
            bits.append(self.ref)
        if self.remote:
            bits.append(self.remote)
        return " · ".join(bits)

    @property
    def commit_url(self) -> str:
        return f"{self.remote}/commit/{self.sha}" if self.remote and self.sha else ""


def _git(root: pathlib.Path, *args: str, timeout: float = 5.0) -> str:
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "SYSTEMROOT", "HOME", "TEMP", "TMP", "LANG", "LC_ALL")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
                "GIT_CONFIG_NOSYSTEM": "1"})
    res = run(["git", "-C", str(root), "-c", f"safe.directory={root}", *args],
              timeout_s=timeout, max_output_bytes=8192, env=env)
    return res.stdout.strip() if res.ok else ""


def _https(remote: str) -> str:
    """git@github.com:o/r.git and https://github.com/o/r.git both become a URL."""
    url = remote.strip()
    if url.startswith("git@") and ":" in url:
        host, path = url[4:].split(":", 1)
        url = f"https://{host}/{path}"
    elif url.startswith("ssh://"):
        url = "https://" + url[len("ssh://"):].split("@", 1)[-1]
    url = url.removesuffix(".git").rstrip("/")
    return url if url.startswith(("http://", "https://")) else ""


def detect(root: pathlib.Path | None = None) -> Build:
    root = pathlib.Path(root or ROOT)
    sha = os.environ.get("KEIKAN_BUILD_SHA", "").strip()
    date = os.environ.get("KEIKAN_BUILD_DATE", "").strip()
    ref = os.environ.get("KEIKAN_BUILD_REF", "").strip()
    if sha:
        return Build(sha=sha, date=date, ref=ref,
                     remote=os.environ.get("KEIKAN_BUILD_REMOTE", ""), source="env")

    if not (root / ".git").exists():
        return Build()
    try:
        line = _git(root, "log", "-1", "--format=%H%x1f%cs%x1f%D")
    except OSError:
        return Build()
    parts = line.split("\x1f")
    if len(parts) < 2 or not parts[0]:
        return Build()
    decoration = parts[2] if len(parts) > 2 else ""
    ref = ""
    for entry in decoration.split(","):
        entry = entry.strip().removeprefix("HEAD -> ").removeprefix("tag: ").strip()
        if entry and entry != "HEAD":
            ref = entry
            break
    return Build(sha=parts[0], date=parts[1], ref=ref,
                 remote=_https(_git(root, "config", "--get", "remote.origin.url")),
                 source="git")


@functools.lru_cache(maxsize=4)
def current(root: str | os.PathLike[str] | None = None) -> Build:
    return detect(pathlib.Path(root) if root else None)
