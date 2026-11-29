"""Recon: keep the queue full without burning tokens in a tight loop.

One agent pass every four hours (config `recon.interval_minutes`). It reads the queue,
reads what the recent scans found, searches GitHub and the web, and adds a handful of
targets with a written reason. It then exits. No daemon, no watch loop, no polling:
idling is free, and a stuck recon run cannot block the scan slot because it is not the
scan slot.
"""

from . import agent, github, mcp

__all__ = ["agent", "github", "mcp"]
