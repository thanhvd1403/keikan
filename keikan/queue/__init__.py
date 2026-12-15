"""The scan queue: one slot, one order, two entry points.

`web` and `worker` both import this package. It must not import either of them:
scheduling rules and operator commands are domain code, not dashboard code.

  model.py      vocabulary and the reads that decide who may run
  scheduler.py  pump, preemption, leases and the job a target should run
  commands.py   play/pause/reorder/add, global pause, recon switch
"""

from __future__ import annotations

from .commands import (
    add_target,
    enqueue_job,
    move,
    parse_repo,
    pause_target,
    play_target,
    reorder,
    request_recon_now,
    set_deferred,
    set_global_paused,
    set_ignored,
    set_lane,
    set_recon_enabled,
)
from .model import (
    LANES,
    LEASE_MS,
    PUMP_OWNER,
    RUNNING_SQL,
    RUNNING_STATES,
    UNFINISHED_JOB_STATES,
    eligible_targets,
    get_target,
    rank,
    running_target_id,
    slot_holder,
    user_head,
)
from .scheduler import (
    enforce_priority,
    ensure_job,
    hold_runner_if_buried,
    is_globally_paused,
    pump,
    schedule_immediately,
)

__all__ = [
    "LANES", "LEASE_MS", "PUMP_OWNER", "RUNNING_SQL", "RUNNING_STATES",
    "UNFINISHED_JOB_STATES", "add_target", "eligible_targets", "enforce_priority",
    "enqueue_job", "ensure_job", "get_target", "hold_runner_if_buried",
    "is_globally_paused", "move", "parse_repo", "pause_target", "play_target",
    "pump", "rank", "reorder", "request_recon_now", "running_target_id",
    "schedule_immediately", "set_deferred", "set_global_paused", "set_ignored", "set_lane",
    "set_recon_enabled", "slot_holder", "user_head",
]
