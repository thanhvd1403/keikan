"""Build a job's writable root filesystem from the prepared base tree.

This is the only code in keikan that copies the host filesystem, and it is the only
place where a mistake costs the disk rather than a job:

  * bwrap mounts fresh `dev` and `proc` itself, so copying them is wasted work. It is
    also a disk-filling bug: `/dev/random` never ends. One plain `shutil.copytree`
    "copied" a device node by opening it and wrote 9.2 GB in eight minutes.

  * The copy runs as the unprivileged `keikan` user, so `cp -a` commonly fails (it
    cannot mknod, and root-owned files are unreadable). The fallback is the filtered
    tree copy below, not `copytree`.

  * A failed or partial copy must leave no tree behind. The caller removes it and
    reports bash as unavailable; triage continues with read/grep/write/edit.
"""

from __future__ import annotations

import logging
import os
import pathlib
import shutil
import sqlite3
import stat
import time

from .. import config as cfg
from ..proc import run, which
from .base import SandboxError

log = logging.getLogger("keikan.sandbox")

# bwrap mounts these itself (`--dev`, `--proc`) on top of the sandbox root. Never copy
# them; create empty mount points instead.
_COPY_SKIP_TOP = frozenset({"dev", "proc", "sys", "run"})


def _copy_file(src: str, dst: str, **kwargs) -> str:
    """`shutil.copy2` that refuses to stream special files.

    This is the `copy_function` for `copytree`, so a stray fifo/socket/device deep in
    the tree is skipped with a warning instead of silently becoming a regular file
    full of whatever it produced when read.
    """
    try:
        mode = os.lstat(src).st_mode
    except OSError as exc:
        log.warning("rootfs copy: cannot stat %s (%s); skipping", src, exc)
        return dst
    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
        log.warning("rootfs copy: skipping special file %s (mode %o)", src, mode)
        return dst
    if stat.S_ISLNK(mode):
        # Never let copy2 follow a link: it would stream the target's contents, which
        # is exactly how a link to /dev/zero turns into a full disk.
        _copy_link(pathlib.Path(src), pathlib.Path(dst))
        return dst
    try:
        return shutil.copy2(src, dst, **kwargs)
    except (OSError, shutil.Error) as exc:
        log.warning("rootfs copy: skipping %s (%s)", src, exc)
        return dst


def _copy_link(src: pathlib.Path, dst: pathlib.Path) -> None:
    """Recreate a symlink, tolerating one that `cp -a` already made."""
    try:
        target = os.readlink(src)
    except OSError as exc:
        log.warning("rootfs copy: cannot read symlink %s (%s); skipping", src, exc)
        return
    if dst.is_symlink():
        try:
            dst.unlink()
        except OSError:
            pass
    elif dst.exists():
        log.warning("rootfs copy: not replacing existing %s with a symlink", dst)
        return
    try:
        os.symlink(target, dst)
    except OSError as exc:
        log.warning("rootfs copy: cannot link %s (%s); skipping", dst, exc)


def _copy_tree(src: pathlib.Path, dst: pathlib.Path) -> None:
    """Best-effort recursive copy: regular files and symlinks only.

    Written out rather than using `shutil.copytree` because copytree aborts the whole
    tree on the first `EEXIST` (a half-finished `cp -a` leaves symlinks behind) and
    because its default file copy streams devices instead of skipping them.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src):
        out = dst / pathlib.Path(dirpath).relative_to(src)
        out.mkdir(parents=True, exist_ok=True)
        for name in list(dirnames):
            sub_src = pathlib.Path(dirpath) / name
            if sub_src.is_symlink():
                _copy_link(sub_src, out / name)
                dirnames.remove(name)
                continue
            try:
                (out / name).mkdir(exist_ok=True)
            except OSError as exc:
                log.warning("rootfs copy: cannot create %s (%s); skipping", out / name, exc)
                dirnames.remove(name)
        for name in filenames:
            file_src = pathlib.Path(dirpath) / name
            file_dst = out / name
            if file_src.is_symlink():
                _copy_link(file_src, file_dst)
            else:
                _copy_file(str(file_src), str(file_dst))


def _prune_special(root: pathlib.Path) -> None:
    """`cp -a` preserves fifos/sockets; the sandbox tree must only hold files/links/dirs."""
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = pathlib.Path(dirpath) / name
            try:
                mode = os.lstat(path).st_mode
            except OSError:
                continue
            if stat.S_ISREG(mode) or stat.S_ISLNK(mode):
                continue
            log.warning("rootfs copy: removing special file %s (mode %o)", path, mode)
            try:
                path.unlink()
            except OSError as exc:
                log.warning("rootfs copy: cannot remove %s (%s)", path, exc)


def _copy_entry(src: pathlib.Path, dst: pathlib.Path, use_cp: bool) -> None:
    """Copy one top-level entry, falling back to a filtered tree copy on failure."""
    if use_cp:
        res = run(["cp", "-a", "--reflink=auto", str(src), str(dst.parent)],
                  timeout_s=300, max_output_bytes=8192)
        if res.ok:
            _prune_special(dst)
            return
        log.warning("rootfs copy: cp -a failed for %s (%s); copying it entry by entry",
                    src.name, res.summary())
    if src.is_symlink():
        _copy_link(src, dst)
    elif src.is_file():
        _copy_file(str(src), str(dst))
    elif src.is_dir():
        _copy_tree(src, dst)
    else:
        log.warning("rootfs copy: skipping special top-level entry %s", src)


def copy_rootfs(conn: sqlite3.Connection, base: pathlib.Path,
                dest: pathlib.Path) -> None:
    """Copy `base` into `dest`, or raise SandboxError with a reason to degrade.

    `dest` may be left partial when a copy fails; the caller removes it. The
    `sandbox.min_free_mb` guard is here rather than in the caller so no path to the
    copy can skip it.
    """
    raw = cfg.get(conn, "sandbox.min_free_mb", 1500)
    need_mb = 1500 if raw is None else int(raw)
    free_mb = shutil.disk_usage(dest.parent).free // (1024 * 1024)
    if free_mb < need_mb:
        raise SandboxError(f"only {free_mb} MB free; refusing to copy a rootfs "
                           f"(sandbox.min_free_mb={need_mb})")
    dest.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    use_cp = which("cp") is not None
    failed: list[str] = []
    for entry in sorted(base.iterdir()):
        target = dest / entry.name
        if entry.name in _COPY_SKIP_TOP:
            # Empty mount points: bwrap fills these in with fresh devtmpfs/proc.
            target.mkdir(exist_ok=True)
            continue
        try:
            _copy_entry(entry, target, use_cp)
        except (OSError, shutil.Error) as exc:
            failed.append(f"{entry.name}: {exc}")
    if failed:
        log.error("rootfs copy could not copy %d entr%s: %s",
                  len(failed), "y" if len(failed) == 1 else "ies", "; ".join(failed[:5]))
    if not (dest / "usr").is_dir() and not (dest / "bin").is_dir():
        raise SandboxError("rootfs copy did not produce a usable tree")
    log.info("rootfs copy for job done in %.1fs", time.monotonic() - started)
