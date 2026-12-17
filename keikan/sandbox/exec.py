"""Run the agent's bash and the scanners inside the chosen backend."""

from __future__ import annotations

import os
import pathlib
import sqlite3
import sys

from .. import config as cfg
from ..proc import ProcResult, run, which
from . import bwrap, local
from .backend import backend, caps_mode
from .base import Env, SandboxError


def run_bash(conn: sqlite3.Connection, env: Env, command: str, *,
             timeout_s: float | None = None, net: bool | None = None,
             workdir: str | None = None) -> ProcResult:
    """The agent's bash tool. Audited *before* execution, always."""
    conf = cfg.load(conn)
    if net is None:
        net = env.bash_net if env.bash_net is not None else bool(conf.get("agent.bash_net", True))
    timeout_s = float(timeout_s or conf.get("agent.bash_timeout_s") or 120)
    cap_bytes = int(float(conf.get("agent.max_output_kb") or 50) * 1024)

    if not env.bash:
        return ProcResult(argv=["bash"], exit_code=126, stdout="",
                          stderr="sandbox unavailable: agent bash is disabled "
                                 "(see /config sandbox.*)")

    rel_cwd = (workdir or "").strip().replace("\\", "/").strip("/")
    if env.backend == "bwrap":
        chdir = f"/job/{rel_cwd}" if rel_cwd else "/job"
        argv = bwrap.env_argv(env.rootfs, env.repo or "/nonexistent", env.work,
                              ["/bin/sh", "-lc", command], net=net, chdir=chdir)
    else:
        argv = local.shell_argv(command)
    host_cwd = (env.root / rel_cwd) if rel_cwd else env.root

    mem = int(conf.get("sandbox.mem_mb") or 320)
    cpu = int(conf.get("sandbox.cpu_percent") or 90)
    argv = bwrap.caps_prefix(mem, cpu, caps_mode()) + argv

    row = conn.execute(
        "INSERT INTO shell_audit (argv, cwd, net_policy, job_id) VALUES (?, ?, ?, ?)",
        (command, str(host_cwd), "allow" if net else "off", env.job_id),
    )
    audit_id = row.lastrowid
    result = run(argv, cwd=None if env.backend == "bwrap" else str(host_cwd),
                 timeout_s=timeout_s, max_output_bytes=cap_bytes)
    conn.execute(
        "UPDATE shell_audit SET exit_code = ?, duration_ms = ?, truncated = ? WHERE id = ?",
        (result.exit_code, result.duration_ms, int(result.truncated), audit_id),
    )
    return result


def sandboxed_repo(conn: sqlite3.Connection, repo: pathlib.Path) -> tuple[str, str]:
    """(backend, path the scanner must be given).

    Inside bwrap the checkout is mounted at `/repo`, not at its host path, so a scanner
    told to scan `/var/lib/keikan/...` would find nothing. Keeping this mapping in one
    place is what stops the two from drifting.
    """
    name = backend(conn)
    return (name, "/repo") if name == "bwrap" else (name, str(repo))


def run_scanner(conn: sqlite3.Connection, argv: list[str], repo: pathlib.Path, *,
                timeout_s: float, net: bool = False, mem_mb: int | None = None,
                rw_dirs: list[pathlib.Path] | None = None,
                extra_binds: tuple[str, ...] = ()) -> ProcResult:
    """One scanner subprocess: read-only repo, no network, memory capped."""
    conf = cfg.load(conn)
    try:
        name = backend(conn)
    except SandboxError as exc:
        return ProcResult(argv=argv, exit_code=126, stderr=f"sandbox: {exc}")
    if name == "none" and sys.platform.startswith("linux"):
        return ProcResult(argv=argv, exit_code=126,
                          stderr="no sandbox backend: install bubblewrap, or set "
                                 "sandbox.allow_local=true to accept unsandboxed scans")

    if name == "bwrap":
        found = which(argv[0])
        binds = (str(pathlib.Path(found).resolve().parent),) if found else ()
        # Caller-supplied host paths (e.g. the ast-grep rule pack) are bound at the
        # same path so an absolute --config argument resolves inside the sandbox.
        binds = tuple(binds) + tuple(extra_binds)
        rw = [(str(d.resolve()), f"/out{'' if i == 0 else i}")
              for i, d in enumerate(rw_dirs or [])]
        full = bwrap.scan_argv(repo, argv, extra_binds=binds, rw_binds=rw, net=net)
    else:
        full = argv

    mem = int(mem_mb or conf.get("sandbox.mem_mb") or 320)
    cpu = int(conf.get("sandbox.cpu_percent") or 90)
    full = bwrap.caps_prefix(mem, cpu, caps_mode()) + full
    return run(full, cwd=None if name == "bwrap" else str(repo),
               timeout_s=timeout_s, max_output_bytes=4 * 1024 * 1024,
               env=_clean_env())


def _clean_env() -> dict[str, str]:
    """No API keys reach a scanner subprocess. It only needs PATH and a locale."""
    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "LANG", "LC_ALL")
    return {k: v for k, v in os.environ.items() if k in keep}
