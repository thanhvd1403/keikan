"""Isolation for untrusted code on a 500 MB box.

Docker is off the table (a daemon plus a containerd shim is more RAM than the whole
worker). What is left is user namespaces:

  scanners   run with the network unshared and only the toolchain + checkout visible.
             The repo is never executed, so this is defence in depth, not the product.
  agent bash has to be able to `apt-get install` and `npm i`, which means a writable
             root filesystem and a network. Each job gets a *copy* of a prepared base
             rootfs (`sandbox.rootfs`), which is deleted when the job ends. One copy
             at a time, because there is one scan slot.

Why a copy and not an overlay: overlayfs in a user namespace needs kernel support and
privileges that vary by distro, and a failed mount turns into a confusing runtime
error. `cp -a --reflink=auto` is O(1) on btrfs/xfs and a plain copy elsewhere; with a
single slot the worst case is ~300 MB of transient disk.

Every path this module deletes is checked to be inside the job directory. A cleanup
bug must not be able to remove `/var/lib/keikan`.
"""

from __future__ import annotations

import logging
import os
import pathlib
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass

from .. import config as cfg
from ..proc import ProcResult, run, which
from . import bwrap, local

log = logging.getLogger("keikan.sandbox")

BACKENDS = ("auto", "bwrap", "local", "none")


class SandboxError(RuntimeError):
    pass


@dataclass
class Env:
    job_id: int
    root: pathlib.Path          # var/jobs/<id>
    work: pathlib.Path          # var/jobs/<id>/work  (the agent's cwd)
    rootfs: pathlib.Path | None  # var/jobs/<id>/root  (bwrap only)
    repo: pathlib.Path | None    # read-only checkout
    backend: str

    @property
    def bash(self) -> bool:
        return self.backend in ("bwrap", "local") and (
            self.backend != "bwrap" or (self.rootfs is not None and self.rootfs.is_dir()))

    def as_dict(self) -> dict:
        return {"job_id": self.job_id, "root": str(self.root), "backend": self.backend,
                "bash": self.bash}


# ---------------------------------------------------------------- capability
def _has_bwrap() -> bool:
    return sys.platform.startswith("linux") and which("bwrap") is not None


def _has_systemd_scope() -> bool:
    return sys.platform.startswith("linux") and which("systemd-run") is not None \
        and pathlib.Path("/run/systemd/system").exists()


_caps_mode: str | None = None


def caps_mode() -> str:
    """'system' | 'user' | 'none'.

    Probed once, not assumed. `systemd-run --scope` needs root (or a user manager with
    lingering enabled), and a failed probe must degrade to "no extra cap" instead of
    failing every scan with a systemd error. When it is unavailable the worker
    service's own MemoryMax still covers the whole process tree, including bwrap.
    """
    global _caps_mode
    if _caps_mode is not None:
        return _caps_mode
    _caps_mode = "none"
    if not _has_systemd_scope() or os.environ.get("KEIKAN_NO_SYSTEMD_RUN") == "1":
        log.info("systemd-run unavailable: relying on the service MemoryMax")
        return _caps_mode
    attempts = []
    if os.geteuid() == 0:
        attempts.append(("system", []))
    if os.environ.get("XDG_RUNTIME_DIR"):
        attempts.append(("user", ["--user"]))
    if os.geteuid() != 0:
        attempts.append(("system", []))  # may still work with polkit/root-less scopes
    for mode, extra in attempts:
        res = run(["systemd-run", *extra, "--scope", "--collect", "--quiet", "true"],
                  timeout_s=8, max_output_bytes=4096)
        if res.ok:
            _caps_mode = mode
            log.info("sandbox caps via systemd-run --scope (%s)", mode)
            return _caps_mode
    log.info("systemd-run scope did not work here: relying on the service MemoryMax")
    return _caps_mode


def caps_available() -> bool:
    return caps_mode() != "none"


def backend(conn: sqlite3.Connection) -> str:
    want = str(cfg.get(conn, "sandbox.backend", "auto") or "auto").lower()
    allow_local = bool(cfg.get(conn, "sandbox.allow_local", False))
    if want == "none":
        return "none"
    if want == "bwrap":
        if not _has_bwrap():
            raise SandboxError("sandbox.backend=bwrap but bwrap is not installed")
        return "bwrap"
    if want == "local":
        if not allow_local:
            raise SandboxError(
                "sandbox.backend=local requires sandbox.allow_local=true; "
                "it runs repository code on this host unisolated")
        return "local"
    # auto
    if _has_bwrap():
        return "bwrap"
    if allow_local and local.available():
        return "local"
    return "none"


def describe(conn: sqlite3.Connection) -> dict:
    try:
        name = backend(conn)
        error = ""
    except SandboxError as exc:
        name, error = "invalid", str(exc)
    rootfs = pathlib.Path(str(cfg.get(conn, "sandbox.rootfs") or ""))
    return {
        "backend": name,
        "bwrap": _has_bwrap(),
        "caps": caps_mode(),
        "rootfs": str(rootfs),
        "rootfs_ready": rootfs.is_dir(),
        "error": error,
    }


# ---------------------------------------------------------------- paths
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


# ---------------------------------------------------------------- lifecycle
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
                    _copy_rootfs(conn, base, rootfs)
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


def _copy_rootfs(conn: sqlite3.Connection, base: pathlib.Path,
                 dest: pathlib.Path) -> None:
    need_mb = int(cfg.get(conn, "sandbox.min_free_mb", 1500) or 1500)
    free_mb = shutil.disk_usage(dest.parent).free // (1024 * 1024)
    if free_mb < need_mb:
        raise SandboxError(f"only {free_mb} MB free; refusing to copy a rootfs "
                           f"(sandbox.min_free_mb={need_mb})")
    dest.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    if which("cp"):
        res = run(["cp", "-a", "--reflink=auto", f"{base}/.", f"{dest}/"],
                  timeout_s=300, max_output_bytes=8192)
        if not res.ok:
            log.warning("cp -a failed (%s); falling back to copytree", res.summary())
            shutil.copytree(base, dest, symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copytree(base, dest, symlinks=True, dirs_exist_ok=True)
    log.info("rootfs copy for job done in %.1fs", time.monotonic() - started)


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


# ---------------------------------------------------------------- execution
def run_bash(conn: sqlite3.Connection, env: Env, command: str, *,
             timeout_s: float | None = None, net: bool | None = None) -> ProcResult:
    """The agent's bash tool. Audited *before* execution, always."""
    conf = cfg.load(conn)
    net = bool(conf.get("agent.bash_net", True)) if net is None else net
    timeout_s = float(timeout_s or conf.get("agent.bash_timeout_s") or 120)
    cap_bytes = int(float(conf.get("agent.max_output_kb") or 32) * 1024)

    if not env.bash:
        return ProcResult(argv=["bash"], exit_code=126, stdout="",
                          stderr="sandbox unavailable: agent bash is disabled "
                                 "(see /config sandbox.*)")

    if env.backend == "bwrap":
        argv = bwrap.env_argv(env.rootfs, env.repo or "/nonexistent", env.work,
                              ["/bin/sh", "-lc", command], net=net)
    else:
        argv = local.shell_argv(command)

    mem = int(conf.get("sandbox.mem_mb") or 320)
    cpu = int(conf.get("sandbox.cpu_percent") or 90)
    argv = bwrap.caps_prefix(mem, cpu, caps_mode()) + argv

    row = conn.execute(
        "INSERT INTO shell_audit (argv, cwd, net_policy, job_id) VALUES (?, ?, ?, ?)",
        (command, str(env.root), "allow" if net else "off", env.job_id),
    )
    audit_id = row.lastrowid
    result = run(argv, cwd=None if env.backend == "bwrap" else str(env.root),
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
                rw_dirs: list[pathlib.Path] | None = None) -> ProcResult:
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
