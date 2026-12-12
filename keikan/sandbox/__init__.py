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

from .backend import BACKENDS, backend, caps_available, caps_mode, describe
from .base import Env, SandboxError
from .exec import run_bash, run_scanner, sandboxed_repo
from .lifecycle import create_env, destroy, disk_usage, job_dir, sweep
from .rootfs import copy_rootfs

__all__ = [
    "BACKENDS", "Env", "SandboxError", "backend", "caps_available", "caps_mode",
    "copy_rootfs", "create_env", "describe", "destroy", "disk_usage", "job_dir",
    "run_bash", "run_scanner", "sandboxed_repo", "sweep",
]
