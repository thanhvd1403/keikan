"""Types shared by the sandbox modules.

Kept in their own module so `rootfs` can raise the same error the package exposes
without importing the package while it is still initialising.
"""

from __future__ import annotations


class SandboxError(RuntimeError):
    """The sandbox cannot do what was asked, and the caller should degrade."""
