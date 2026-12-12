"""What isolation is available on this host, probed rather than assumed."""

from __future__ import annotations

import os
import pathlib
import sqlite3
import sys

from .. import config as cfg
from ..proc import run, which
from . import local
from .base import SandboxError, log

BACKENDS = ("auto", "bwrap", "local", "none")


BACKENDS = ("auto", "bwrap", "local", "none")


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
