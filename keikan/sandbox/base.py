"""Types every sandbox module shares.

`Env` is what the agent tools and the job runner pass around; `SandboxError` is how
a degraded sandbox asks the caller to continue without bash instead of failing the
job; `log` keeps one logger name for the package.
"""

from __future__ import annotations

import logging
import pathlib
from dataclasses import dataclass

log = logging.getLogger("keikan.sandbox")


class SandboxError(RuntimeError):
    """The sandbox cannot do what was asked, and the caller should degrade."""


@dataclass
class Env:
    job_id: int
    root: pathlib.Path          # var/jobs/<id>
    work: pathlib.Path          # var/jobs/<id>/work  (the agent's cwd)
    rootfs: pathlib.Path | None  # var/jobs/<id>/root  (bwrap only)
    repo: pathlib.Path | None    # read-only checkout
    backend: str
    bash_net: bool | None = None  # per-stage override of agent.bash_net

    @property
    def bash(self) -> bool:
        return self.backend in ("bwrap", "local") and (
            self.backend != "bwrap" or (self.rootfs is not None and self.rootfs.is_dir()))

    def as_dict(self) -> dict:
        return {"job_id": self.job_id, "root": str(self.root), "backend": self.backend,
                "bash": self.bash}
