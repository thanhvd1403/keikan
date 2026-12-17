"""bwrap argv builders.

Pure functions on purpose: the policy (what is bound, what is writable, whether the
network exists) is the part worth reviewing, and it can be unit-tested on a machine
that has no bwrap at all.

Two shapes:

* `scan_argv`  — a scanner reading a checkout. The repo is read-only, the network is
  off, nothing but the toolchain and the repo is visible.
* `env_argv`   — the triage agent's shell. Writable copy of a base rootfs at `/`, the
  repo read-only at `/job/repo`, scratch at `/job/work`. `apt`/`npm`/`pip` work
  because the process is root *inside its own user namespace*, not on the host.
"""

from __future__ import annotations

import os
import pathlib

# Enough to run a dynamically linked tool. Deliberately not `/home`, not `/root`,
# not `/var`, and never the database directory.
SYSTEM_BINDS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc")


def _bind(present: list[str], flags: str, path: str, dest: str | None = None) -> None:
    present.extend([flags, path, dest or path])


def _base(unshare_net: bool) -> list[str]:
    argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-all"]
    if not unshare_net:
        argv.append("--share-net")
    # apt/dpkg need to believe they are root. The mapping is to the invoking uid,
    # so the host still owns every file the sandbox writes.
    argv += ["--uid", "0", "--gid", "0"]
    return argv


def scan_argv(repo: str | os.PathLike[str], argv: list[str], *,
              extra_binds: tuple[str, ...] = (),
              rw_binds: list[tuple[str, str]] | tuple[()] = (),
              net: bool = False) -> list[str]:
    out = _base(unshare_net=not net)
    for path in SYSTEM_BINDS:
        if pathlib.Path(path).exists():
            _bind(out, "--ro-bind", path)
    for path in extra_binds:
        if pathlib.Path(path).exists():
            _bind(out, "--ro-bind", path)
    out += [
        "--ro-bind", str(repo), "/repo",
        "--tmpfs", "/tmp",
        "--proc", "/proc",
        "--dev", "/dev",
    ]
    # A scanner that writes a report (gitleaks) gets one writable directory and no
    # other way out of the sandbox.
    for host, dest in rw_binds:
        out += ["--bind", str(host), dest]
    out += ["--chdir", "/repo", "--", *argv]
    return out


def env_argv(rootfs: str | os.PathLike[str], repo: str | os.PathLike[str],
             work: str | os.PathLike[str], argv: list[str], *, net: bool = True,
             chdir: str = "/job") -> list[str]:
    out = _base(unshare_net=not net)
    # The writable root first, then the two mounts that must survive `--bind /`.
    out += ["--bind", str(rootfs), "/"]
    out += ["--ro-bind", str(repo), "/job/repo"]
    out += ["--bind", str(work), "/job/work"]
    out += ["--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev"]
    if net:
        # A copied rootfs often carries a dangling resolv.conf symlink.
        out += ["--ro-bind-try", "/etc/resolv.conf", "/etc/resolv.conf"]
        out += ["--ro-bind-try", "/etc/hosts", "/etc/hosts"]
    out += ["--chdir", chdir, "--", *argv]
    return out


def caps_prefix(mem_mb: int, cpu_percent: int, mode: str) -> list[str]:
    """systemd-run scope, when the probe found a working one.

    `MemoryMax` on a scope covers every child, so a fork bomb inside the sandbox dies
    alone instead of taking sshd with it. An empty list means "no extra cap"; the
    service unit's own `MemoryMax` is then the cap for the whole tree.
    """
    if mode == "none":
        return []
    extra = ["--user"] if mode == "user" else []
    return [
        "systemd-run", *extra, "--scope", "--collect", "--quiet",
        "-p", f"MemoryMax={int(mem_mb)}M",
        "-p", "MemorySwapMax=0",
        "-p", f"CPUQuota={int(cpu_percent)}%",
        "-p", "TasksMax=256",
        "--",
    ]
