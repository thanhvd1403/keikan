"""Subprocess execution with hard bounds.

Every external program this project runs is either untrusted (a scanner parsing an
untrusted repo) or potentially noisy (git, apt, npm inside the sandbox). Both can
produce a gigabyte of output and both can hang. `run()` therefore:

  * drains stdout/stderr on threads that keep the first N bytes and *discard* the
    rest, so a chatty process cannot blow the 500 MB budget through a pipe,
  * kills the whole process tree on timeout, not just the direct child,
  * never uses a shell unless the caller explicitly passes one.

The threads cost ~2 MB. That is cheaper than a `PIPE` deadlock.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

IS_WINDOWS = sys.platform == "win32"


@dataclass
class ProcResult:
    argv: list[str]
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False
    truncated: bool = False
    _extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def summary(self, limit: int = 300) -> str:
        text = (self.stderr or self.stdout or "").strip().replace("\n", " ")
        return text[:limit] or f"exit {self.exit_code}"


class _Drain(threading.Thread):
    """Keep the head of a stream, count the tail, never grow past `cap`."""

    def __init__(self, stream, cap: int):
        super().__init__(daemon=True)
        self.stream = stream
        self.cap = cap
        self.head = bytearray()
        self.total = 0

    def run(self) -> None:
        try:
            while True:
                chunk = self.stream.read(65536)
                if not chunk:
                    break
                self.total += len(chunk)
                room = self.cap - len(self.head)
                if room > 0:
                    self.head.extend(chunk[:room])
        except (ValueError, OSError):
            pass
        finally:
            try:
                self.stream.close()
            except OSError:
                pass


def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if IS_WINDOWS:
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def run(
    argv: list[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 60,
    max_output_bytes: int = 64 * 1024,
    input_text: str | None = None,
) -> ProcResult:
    """Run argv with a wall clock limit and bounded capture.

    A non-zero exit is data, not an exception: scanners exit 1 when they find
    something, and `git ls-remote` exits 128 for a missing repo.
    """
    started = time.monotonic()
    popen_kwargs: dict = {}
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs,
        )
    except FileNotFoundError:
        return ProcResult(argv=argv, exit_code=127,
                          stderr=f"not found: {argv[0]}",
                          duration_ms=int((time.monotonic() - started) * 1000))
    except OSError as exc:
        return ProcResult(argv=argv, exit_code=126, stderr=str(exc),
                          duration_ms=int((time.monotonic() - started) * 1000))

    # stderr gets a smaller share: scanners put the useful JSON on stdout.
    out = _Drain(proc.stdout, max_output_bytes)
    err = _Drain(proc.stderr, max(4096, max_output_bytes // 4))
    out.start()
    err.start()

    timed_out = False
    try:
        if input_text is not None:
            proc.stdin.write(input_text.encode())
            proc.stdin.close()
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        out.join(timeout=5)
        err.join(timeout=5)

    return ProcResult(
        argv=argv,
        exit_code=-9 if timed_out else (proc.returncode if proc.returncode is not None else -1),
        stdout=out.head.decode("utf-8", "replace"),
        stderr=err.head.decode("utf-8", "replace"),
        duration_ms=int((time.monotonic() - started) * 1000),
        timed_out=timed_out,
        truncated=out.total > out.cap or err.total > err.cap,
    )


def which(name: str) -> str | None:
    from shutil import which as _which

    return _which(name)
