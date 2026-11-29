"""Get an exact commit of a public repo onto disk, once.

Three rules:

1. **Resolve a commit, never a branch.** `jobs` is keyed on `(target, commit_sha)` and
   a rescan of an unchanged commit must be a no-op. `git ls-remote` gives the branch
   head for free — no API budget, no token, no `git clone` history.
2. **The checkout is evidence.** It is stored read-only from the scanner's point of
   view and never modified. The triage agent gets a scratch directory instead.
3. **Extraction is untrusted input.** Tarball members are filtered (`..`, absolute
   paths, links out of the tree), byte-capped, and counted. A 10 GB bomb must fail
   with a message, not fill the disk.

GitHub tarballs carry the commit time on every member, so `committed_at` costs zero
extra requests. That is the date shown next to the branch on the dashboard.
"""

from __future__ import annotations

import hashlib
import logging
import os
import pathlib
import shutil
import sqlite3
import tarfile
from dataclasses import dataclass

from .. import config as cfg
from ..proc import run

log = logging.getLogger("keikan.fetch")

MAX_MEMBERS = 200_000
TARBALL = "https://codeload.github.com/{owner}/{repo}/tar.gz/{sha}"


class FetchError(RuntimeError):
    pass


@dataclass
class Snapshot:
    sha: str
    branch: str
    committed_at: int | None      # epoch ms
    path: pathlib.Path
    bytes: int
    cached: bool = False


# ---------------------------------------------------------------- resolve
def head(conn: sqlite3.Connection, target) -> tuple[str, str]:
    """(branch, sha) of the default branch, straight from the remote."""
    url = f"https://{target['host']}/{target['owner']}/{target['repo']}.git"
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "SYSTEMROOT", "HOME", "TEMP", "TMP", "LANG")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
                "GIT_CONFIG_NOSYSTEM": "1"})
    res = run(["git", "-c", "credential.helper=", "ls-remote", "--symref", url, "HEAD"],
              timeout_s=45, max_output_bytes=16384, env=env)
    if not res.ok:
        raise FetchError(f"ls-remote failed: {res.summary()}")
    branch, sha = "", ""
    for line in res.stdout.splitlines():
        if line.startswith("ref:"):
            # "ref: refs/heads/main\tHEAD"
            ref = line.split("\t")[0].split()[-1]
            branch = ref.rsplit("/", 1)[-1]
        elif line.endswith("HEAD") and "\t" in line:
            sha = line.split("\t")[0].strip()
    if not sha:
        raise FetchError("could not resolve HEAD (empty repository?)")
    if not branch:
        row = conn.execute("SELECT default_branch FROM targets WHERE id = ?",
                           (target["id"],)).fetchone()
        branch = (row["default_branch"] if row else None) or "HEAD"
    return branch, sha


def _path() -> str:
    return os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")


# ---------------------------------------------------------------- cache
def _cache_dir(conn: sqlite3.Connection, target, sha: str) -> pathlib.Path:
    base = pathlib.Path(str(cfg.get(conn, "scan.cache_dir") or "var/cache/repos")).resolve()
    return base / target["host"] / target["owner"] / target["repo"] / sha[:16]


def fetch(conn: sqlite3.Connection, target) -> Snapshot:
    max_mb = int(cfg.get(conn, "scan.max_repo_mb", 200) or 200)
    branch, sha = head(conn, target)
    commit_ms = None

    dest = _cache_dir(conn, target, sha)
    cached_row = conn.execute(
        "SELECT bytes, committed_at FROM repo_cache WHERE key = ?", (str(dest),)).fetchone()
    if dest.is_dir() and cached_row:
        conn.execute("UPDATE repo_cache SET last_used = unixepoch()*1000 WHERE key = ?",
                     (str(dest),))
        return Snapshot(sha=sha, branch=branch, committed_at=cached_row["committed_at"],
                        path=dest, bytes=int(cached_row["bytes"]), cached=True)

    if target["host"] != "github.com":
        dest, size, commit_ms = _clone(conn, target, sha, dest, max_mb)
    else:
        dest, size, commit_ms = _tarball(conn, target, sha, dest, max_mb)

    _record(conn, str(dest), size, sha, commit_ms)
    _evict(conn, int(cfg.get(conn, "scan.cache_cap_mb", 2048) or 2048), keep=str(dest))
    return Snapshot(sha=sha, branch=branch, committed_at=commit_ms,
                    path=dest, bytes=size, cached=False)


def _tarball(conn: sqlite3.Connection, target, sha: str,
             dest: pathlib.Path, max_mb: int) -> tuple[pathlib.Path, int, int | None]:
    import httpx

    work = dest.parent / f".{sha[:16]}.part"
    _rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    archive = work / "repo.tar.gz"
    limit = max_mb * 1024 * 1024
    url = TARBALL.format(owner=target["owner"], repo=target["repo"], sha=sha)

    written = 0
    digest = hashlib.sha256()
    try:
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(120, connect=15)) as client:
            with client.stream("GET", url, headers={"user-agent": "keikan/0.1"}) as resp:
                if resp.status_code >= 400:
                    raise FetchError(f"tarball HTTP {resp.status_code} for {url}")
                with archive.open("wb") as fh:
                    for chunk in resp.iter_bytes(65536):
                        written += len(chunk)
                        if written > limit:
                            raise FetchError(
                                f"repo exceeds scan.max_repo_mb={max_mb} MB")
                        digest.update(chunk)
                        fh.write(chunk)
        commit_ms = _extract(archive, work / "tree", max_bytes=limit)
        tree = work / "tree"
        children = [p for p in tree.iterdir() if p.is_dir() or p.is_file()]
        if len(children) == 1 and children[0].is_dir():
            tree = children[0]
        dest.parent.mkdir(parents=True, exist_ok=True)
        _rmtree(dest)
        shutil.move(str(tree), str(dest))
        size = _dir_size(dest)
        archive.unlink(missing_ok=True)
        _rmtree(work)
        _make_readonly(dest)
        return dest, size, commit_ms
    except Exception:
        _rmtree(work)
        raise


def _extract(archive: pathlib.Path, dest: pathlib.Path, max_bytes: int) -> int | None:
    """Stream members, strip the wrapper directory, enforce the byte cap.

    `getmembers()` is deliberately not used: a repo with 100k files would build a
    100 MB list before writing a single byte.
    """
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    count = 0
    root = None
    newest = 0
    dest_resolved = dest.resolve()
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            count += 1
            if count > MAX_MEMBERS:
                raise FetchError(f"archive has more than {MAX_MEMBERS} members")
            parts = member.name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                if member.isdir() and root is None:
                    root = parts[0]
                continue
            name = parts[1]
            if name.startswith("/") or ".." in pathlib.PurePosixPath(name).parts:
                raise FetchError(f"unsafe archive member: {member.name!r}")
            total += max(member.size, 0)
            if total > max_bytes:
                raise FetchError("archive expands beyond scan.max_repo_mb")
            if member.mtime:
                newest = max(newest, int(member.mtime))
            target_path = (dest / name).resolve()
            if target_path != dest_resolved and dest_resolved not in target_path.parents:
                raise FetchError(f"archive member escapes target: {name!r}")
            member.name = name
            try:
                tar.extract(member, dest, filter="data")
            except TypeError:  # Python < 3.12
                if member.islnk() or member.issym():
                    continue
                tar.extract(member, dest)
    return newest * 1000 if newest else None


def _clone(conn: sqlite3.Connection, target, sha: str, dest: pathlib.Path,
           max_mb: int) -> tuple[pathlib.Path, int, int | None]:
    """Non-GitHub hosts: a shallow clone is the only portable option."""
    url = f"https://{target['host']}/{target['owner']}/{target['repo']}.git"
    work = dest.parent / f".{sha[:16]}.clone"
    _rmtree(work)
    work.parent.mkdir(parents=True, exist_ok=True)
    res = run(["git", "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
               "-c", "protocol.file.allow=never",
               "clone", "--depth", "1", "--single-branch", "--no-tags", url, str(work)],
              timeout_s=600, max_output_bytes=32768)
    if not res.ok:
        _rmtree(work)
        raise FetchError(f"clone failed: {res.summary()}")
    _rmtree(work / ".git")
    size = _dir_size(work)
    if size > max_mb * 1024 * 1024:
        _rmtree(work)
        raise FetchError(f"repo exceeds scan.max_repo_mb={max_mb} MB")
    shutil.rmtree(dest, ignore_errors=True)
    shutil.move(str(work), str(dest))
    _make_readonly(dest)
    return dest, size, None


# ---------------------------------------------------------------- helpers
def _rmtree(path: pathlib.Path) -> None:
    from ..fsutil import rmtree

    rmtree(path)


def _dir_size(path: pathlib.Path) -> int:
    total = 0
    for dirpath, _dirs, files in pathlib.Path(path).walk():
        for name in files:
            try:
                total += (dirpath / name).stat().st_size
            except OSError:
                pass
    return total


def _make_readonly(path: pathlib.Path) -> None:
    """Cheap evidence protection. A root-owned dir does the real work in production."""
    for dirpath, dirnames, filenames in pathlib.Path(path).walk():
        for name in filenames:
            try:
                (dirpath / name).chmod(0o444)
            except OSError:
                pass
        for name in dirnames:
            try:
                (dirpath / name).chmod(0o555)
            except OSError:
                pass


def _make_writable(path: pathlib.Path) -> None:
    for dirpath, dirnames, filenames in pathlib.Path(path).walk():
        for name in dirnames:
            try:
                (dirpath / name).chmod(0o755)
            except OSError:
                pass
        for name in filenames:
            try:
                (dirpath / name).chmod(0o644)
            except OSError:
                pass


def _record(conn: sqlite3.Connection, key: str, size: int, sha: str,
            commit_ms: int | None) -> None:
    conn.execute(
        """
        INSERT INTO repo_cache (key, path, bytes, sha256, committed_at, last_used)
        VALUES (?, ?, ?, NULL, ?, unixepoch()*1000)
        ON CONFLICT(key) DO UPDATE SET bytes = excluded.bytes,
                                       committed_at = COALESCE(excluded.committed_at,
                                                               repo_cache.committed_at),
                                       last_used = excluded.last_used
        """,
        (key, key, size, commit_ms),
    )
    del sha


def _evict(conn: sqlite3.Connection, cap_mb: int, keep: str) -> int:
    cap = cap_mb * 1024 * 1024
    total = conn.execute("SELECT COALESCE(SUM(bytes), 0) AS b FROM repo_cache").fetchone()["b"]
    if total <= cap:
        return 0
    removed = 0
    for row in conn.execute(
        "SELECT key, bytes FROM repo_cache WHERE key != ? ORDER BY last_used, key",
        (keep,),
    ).fetchall():
        if total <= cap:
            break
        path = pathlib.Path(row["key"])
        if path.is_dir():
            _rmtree(path)
        conn.execute("DELETE FROM repo_cache WHERE key = ?", (row["key"],))
        total -= int(row["bytes"])
        removed += 1
    if removed:
        log.info("cache evicted %s repo(s), now %s MB", removed, total // (1024 * 1024))
    return removed
