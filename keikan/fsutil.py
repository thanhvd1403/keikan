"""Filesystem helpers that survive restrictive modes.

Two places in this project deliberately make trees read-only (the checkout is
evidence) and two places delete big trees (cache eviction, sandbox teardown). A 0555
directory makes `shutil.rmtree` fail on POSIX and a 0444 file makes it fail on Windows,
so deletion has to relax permissions first. Getting that wrong shows up as a disk that
fills up slowly — the least debuggable failure mode there is.
"""

from __future__ import annotations

import os
import pathlib
import shutil


def rmtree(path: str | os.PathLike[str]) -> None:
    target = pathlib.Path(path)
    if not target.exists() and not target.is_symlink():
        return
    try:
        for dirpath, dirnames, filenames in os.walk(target):
            for name in dirnames:
                _chmod(pathlib.Path(dirpath) / name, 0o700)
            for name in filenames:
                _chmod(pathlib.Path(dirpath) / name, 0o600)
            _chmod(pathlib.Path(dirpath), 0o700)
    except OSError:
        pass
    shutil.rmtree(target, ignore_errors=True)


def _chmod(path: pathlib.Path, mode: int) -> None:
    try:
        if not path.is_symlink():
            path.chmod(mode)
    except OSError:
        pass


def make_readonly(path: str | os.PathLike[str]) -> None:
    """Belt and braces for the checkout. bwrap enforces this properly on the VM; the
    host mode is what saves us when the sandbox backend is local."""
    for dirpath, dirnames, filenames in os.walk(path):
        for name in filenames:
            _chmod(pathlib.Path(dirpath) / name, 0o444)
        for name in dirnames:
            _chmod(pathlib.Path(dirpath) / name, 0o555)


def dir_size(path: str | os.PathLike[str]) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += (pathlib.Path(dirpath) / name).stat().st_size
            except OSError:
                pass
    return total
