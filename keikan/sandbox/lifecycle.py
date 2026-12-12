"""Job directories: create the scratch tree, delete it, and never delete the wrong one."""

from __future__ import annotations

import os
import pathlib
import shutil
import sqlite3

from .. import config as cfg
from . import local
from .backend import backend
from .base import Env, SandboxError, log
from .rootfs import copy_rootfs


def job_dir(conn: sqlite3.Connection, job_id: int) -> pathlib.Path:
    base = cfg.path(conn, "worker.job_dir").resolve()
    return base / str(int(job_id))


def _guard(conn: sqlite3.Connection, path: pathlib.Path) -> pathlib.Path:
    """Refuse to touch anything outside the configured job directory."""
    base = cfg.path(conn, "worker.job_dir").resolve()
    resolved = path.resolve()
    if resolved != base and base not in resolved.parents:
        raise SandboxError(f"refusing to delete outside {base}: {resolved}")
    if resolved == base:
        raise SandboxError("refusing to delete the job directory root")
    return resolved


def create_env(conn: sqlite3.Connection, job_id: int,
               repo: pathlib.Path | None) -> Env:
    """Prepare the job's scratch tree. Idempotent, and never fatal.

    A missing base rootfs is not an error: `bash` is reported unavailable and the
    read/grep/write/edit tools still triage the repo. Triage degrading is better than
    a job that fails because an ops step was skipped.
    """
    root = job_dir(conn, job_id)
    work = root / "work"
    work.mkdir(parents=True, exist_ok=True)
    try:
        name = backend(conn)
    except SandboxError as exc:
        log.warning("sandbox misconfigured: %s", exc)
        name = "none"

    rootfs: pathlib.Path | None = None
    if name == "bwrap":
        base = pathlib.Path(str(cfg.get(conn, "sandbox.rootfs") or ""))
        if not base.is_dir():
            log.warning("base rootfs missing at %s: agent bash disabled", base)
            name = "none"
        else:
            rootfs = root / "root"
            if not rootfs.is_dir():
                try:
                    copy_rootfs(conn, base, rootfs)
                except SandboxError as exc:
                    # Disk pressure is not a job failure: triage still has read/grep/
                    # write/edit, and only the agent's shell is lost. Copying a broken
                    # partial tree would be worse, so remove it and report no bash.
                    log.warning("sandbox copy skipped: %s", exc)
                    from ..fsutil import rmtree

                    rmtree(rootfs)
                    rootfs = None
    elif name == "local":
        log.warning(local.warn())

    env = Env(job_id=job_id, root=root, work=work, rootfs=rootfs, repo=repo,
              backend=name)
    conn.execute("UPDATE jobs SET work_env = ? WHERE id = ?", (str(root), job_id))
    return env


def destroy(conn: sqlite3.Connection, env: Env | None, job_id: int | None = None) -> None:
    """Delete the whole job directory: the sandbox, the copy, and the scratch."""
    if bool(cfg.get(conn, "sandbox.keep_env", False)):
        log.info("sandbox.keep_env=true: keeping %s", env.root if env else job_id)
        return
    target = env.root if env else (job_dir(conn, job_id) if job_id else None)
    if target is None:
        return
    try:
        path = _guard(conn, pathlib.Path(target))
    except SandboxError as exc:
        log.error("%s", exc)
        return
    from ..fsutil import rmtree

    rmtree(path)
    if job_id:
        conn.execute("UPDATE jobs SET work_env = NULL WHERE id = ?", (job_id,))
    elif env:
        conn.execute("UPDATE jobs SET work_env = NULL WHERE id = ?", (env.job_id,))


def sweep(conn: sqlite3.Connection) -> int:
    """Remove job directories nothing claims. Run at boot and after every job.

    A killed worker leaves a 300 MB rootfs behind; on a 20 GB disk that is not an
    emergency, but it is exactly the kind of leak that only shows up months later.
    """
    base = cfg.path(conn, "worker.job_dir")
    if not base.is_dir():
        return 0
    live = {row["work_env"] for row in conn.execute(
        "SELECT work_env FROM jobs WHERE work_env IS NOT NULL")}
    removed = 0
    for child in base.iterdir():
        if not child.is_dir() or str(child) in live:
            continue
        try:
            path = _guard(conn, child)
        except SandboxError:
            continue
        from ..fsutil import rmtree

        rmtree(path)
        removed += 1
    return removed


def disk_usage(conn: sqlite3.Connection) -> dict:
    base = cfg.path(conn, "worker.job_dir")
    total = 0
    if base.is_dir():
        for dirpath, _dirnames, filenames in os.walk(base):
            for name in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    pass
    try:
        free = shutil.disk_usage(base if base.exists() else pathlib.Path(".")).free
    except OSError:
        free = 0
    return {"job_dir_bytes": total, "free_bytes": free}
