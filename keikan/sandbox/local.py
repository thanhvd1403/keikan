"""Dev-only backend.

This is *not* a sandbox and says so. It exists so the pipeline can be driven on a
laptop, and it refuses to run unless `sandbox.allow_local` is true — a config flag
that must never be set on the VM. Everything it runs is visible to the host.
"""

from __future__ import annotations

import os
import pathlib
import sys

from ..proc import which


def shell_argv(command: str) -> list[str]:
    if sys.platform == "win32":
        for name in ("bash", "sh"):
            bash = which(name)
            if bash:
                return [bash, "-lc", command]
        # Git for Windows is not on PATH by default.
        for candidate in (r"C:\Program Files\Git\bin\bash.exe",
                          r"C:\Program Files\Git\usr\bin\bash.exe"):
            if pathlib.Path(candidate).exists():
                return [candidate, "-lc", command]
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", command]
    return ["/bin/sh", "-lc", command]


def available() -> bool:
    return sys.platform == "win32" or which("/bin/sh") is not None


def warn() -> str:
    return ("sandbox.backend=local: commands run unisolated on this host. "
            "Never enable this for untrusted repositories.")


def env_needs_rootfs() -> bool:
    return False


def writable_root(path: pathlib.Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
