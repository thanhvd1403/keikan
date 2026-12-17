"""Background subagents for the main agent.

The task/cancel tools, the immediate "running" acknowledgement, the automatic
completion message delivered to the parent, and resuming a task by id are adapted
from OpenCode's subagent/task tool (anomalyco/opencode, MIT):

  https://github.com/anomalyco/opencode/blob/v2.0.30/packages/core/src/tool/plugin/subagent.ts

OpenCode's implementation is TypeScript/Effect and gives every child a full child
session; this is the small Python/thread equivalent for a single-worker box. Each
child gets its own SQLite connection (SQLite connections are not thread-safe), its own
LLM client, and the same file/shell sandbox as the parent. Children cannot spawn
grandchildren (depth is 1), matching OpenCode's default ``subagent_depth``.

The parent is notified automatically when a child finishes; it does not poll. The
completion message is a user-level message shaped like OpenCode's ``<subagent>``
block, so it sits in the same chat transcript as tool results.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from . import loop as agent_loop
from .loop import Tools
from .session import CHILD_RESUMABLE, SessionStore

log = logging.getLogger("keikan.agent")


class ChatLike(Protocol):
    configured: bool
    model: str

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             model: str | None = None): ...

    def close(self) -> None: ...


@dataclass
class SubagentSpec:
    """One kind of child agent the parent may launch."""

    name: str
    description: str
    system: str
    # build_tools gets a fresh connection and LLM for the child, returns Tools
    # (including the child's own `finish` tool).
    build_tools: Callable[[sqlite3.Connection, object], Tools]


@dataclass
class TaskRecord:
    id: str
    type: str
    description: str
    prompt: str
    session_id: str = ""
    status: str = "running"       # running | completed | cancelled | error | budget | interrupted | ...
    summary: str = ""
    error: str = ""
    steps: int = 0
    tool_calls: int = 0
    retries: int = 0
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def brief(self) -> dict:
        return {
            "task_id": self.id, "type": self.type, "description": self.description,
            "status": self.status, "steps": self.steps, "tool_calls": self.tool_calls,
            "retries": self.retries, "summary": self.summary, "error": self.error,
        }


class TaskManager:
    """Launch, track and report background subagents for one parent conversation."""

    def __init__(self, db_path: str, *, job_id: int,
                 llm_factory: Callable[[sqlite3.Connection, str], ChatLike],
                 specs: dict[str, SubagentSpec],
                 max_concurrency: int = 2,
                 max_steps: int | None = None,
                 max_seconds: float | None = None,
                 stop_factory: Callable[[sqlite3.Connection], Callable[[], str | None]] | None = None,
                 parent_session_id: str | None = None):
        self.db_path = db_path
        self.job_id = job_id
        self.llm_factory = llm_factory
        self.specs = specs
        self.max_concurrency = max(0, int(max_concurrency))
        self.max_steps = max_steps
        self.max_seconds = max_seconds
        self.stop_factory = stop_factory
        self.parent_session_id = parent_session_id
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tasks: dict[str, TaskRecord] = {}
        self._order: list[str] = []
        self._messages: list[dict] = []
        self._counter = 0
        self.fatal = ""            # budget stop or lost-slot reason shared across tasks
        if parent_session_id:
            self._restore_children()

    # ------------------------------------------------------------ persistence
    def _connect(self):
        from .. import db

        return db.connect(self.db_path)

    def _restore_children(self) -> None:
        """Rebuild child task records from persisted child sessions.

        Resumable children (budget/interrupted/stale running) continue their own
        persisted session in the background; finished children whose report never
        reached the parent's persisted history are queued for delivery once.
        """
        conn = None
        try:
            conn = self._connect()
            store = SessionStore(conn)
            delivered = "\n".join(
                str(entry["data"].get("content") or "")
                for entry in store.log(self.parent_session_id or "")
                if entry.get("role") == "user"
            )
            for child in store.children(self.parent_session_id or ""):
                meta = child.metadata or {}
                task_id = str(meta.get("task_id") or "").strip()
                if not task_id:
                    # Child session created by an older/misc path; make a stable id.
                    task_id = f"task-{child.id}"
                if task_id.startswith("task-"):
                    try:
                        self._counter = max(self._counter, int(task_id.split("-", 1)[1]))
                    except ValueError:
                        pass
                kind = str(meta.get("type") or child.agent or "")
                rec = TaskRecord(
                    id=task_id, type=kind,
                    description=str(meta.get("description") or child.title or ""),
                    prompt="", session_id=child.id,
                    summary=str(meta.get("summary") or ""),
                    error=str(meta.get("error") or ""),
                    steps=int(meta.get("steps") or 0),
                    tool_calls=int(meta.get("tool_calls") or 0),
                    retries=int(meta.get("retries") or 0),
                    created_at=(child.created_at or 0) / 1000.0,
                )
                self._tasks[task_id] = rec
                self._order.append(task_id)
                already = f'<subagent task_id="{task_id}"' in delivered
                if child.status in CHILD_RESUMABLE:
                    spec = self.specs.get(kind)
                    if spec is None:
                        rec.status = "error"
                        rec.error = f"unknown subagent type {kind!r} for resumed session"
                        rec.finished_at = time.time()
                        if not already:
                            self._messages.append({"role": "user", "content": format_report(rec)})
                        continue
                    rec.status = "running"
                    rec.finished_at = None
                    thread = threading.Thread(target=self._run, args=(rec, spec),
                                              name=f"keikan-{rec.id}", daemon=True)
                    rec.thread = thread
                    log.info("resuming subagent %s (%s) session %s",
                             rec.id, kind, child.id)
                    thread.start()
                    continue
                # Terminal child: expose its saved result / error and maybe report it.
                if child.status == "completed":
                    rec.status = "completed"
                elif child.status == "cancelled":
                    rec.status = "cancelled"
                else:
                    rec.status = "error"
                    if not rec.error:
                        rec.error = child.last_error or "session ended with an error"
                rec.finished_at = (meta.get("finished_at") or
                                   (child.updated_at or 0) / 1000.0 or None)
                if not already:
                    self._messages.append({"role": "user", "content": format_report(rec)})
        except Exception:  # noqa: BLE001 - a broken log must not break a new run
            log.exception("could not restore child sessions")
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _create_child_session(self, task_id: str, kind: str, description: str,
                              prompt: str, spec: SubagentSpec) -> str:
        conn = self._connect()
        try:
            rec = SessionStore(conn).create(
                purpose="subagent", agent=kind, title=description,
                job_id=self.job_id, parent_id=self.parent_session_id, model=None,
                system=spec.system, task=prompt,
                metadata={"task_id": task_id, "description": description,
                          "type": kind, "status": "running"},
            )
            return rec.id
        finally:
            conn.close()

    def _append_child_message(self, session_id: str, content: str, task_id: str = "") -> None:
        conn = self._connect()
        try:
            store = SessionStore(conn)
            store.append_message(session_id, {"role": "user", "content": content},
                                 {"source": "task_followup"})
            store.mark_running(session_id)
            store.update_metadata(session_id, {"status": "running", "task_id": task_id,
                                               "finished_at": None})
        finally:
            conn.close()

    def _persist_task(self, rec: TaskRecord, status: str | None = None) -> None:
        if not rec.session_id:
            return
        conn = None
        try:
            conn = self._connect()
            store = SessionStore(conn)
            if status is not None:
                store.set_status(rec.session_id, status, error=rec.error or None)
            store.update_metadata(rec.session_id, {
                "task_id": rec.id, "description": rec.description, "type": rec.type,
                "status": rec.status, "summary": rec.summary, "error": rec.error,
                "steps": rec.steps, "tool_calls": rec.tool_calls,
                "retries": rec.retries, "finished_at": rec.finished_at,
            })
        except Exception:  # noqa: BLE001 - persistence errors are logged, not fatal
            log.exception("could not persist subagent %s state", rec.id)
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ state
    def running(self) -> list[TaskRecord]:
        with self._lock:
            return [self._tasks[i] for i in self._order if self._tasks[i].status == "running"]

    def records(self) -> list[TaskRecord]:
        with self._lock:
            return [self._tasks[i] for i in self._order]

    def get(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            return self._tasks.get(str(task_id))

    def halt(self, reason: str) -> None:
        """Stop every child for a shared reason (budget stop, lost slot)."""
        with self._cond:
            if not self.fatal:
                self.fatal = str(reason)
            self._cond.notify_all()

    def _next_id(self) -> str:
        self._counter += 1
        return f"task-{self._counter}"

    # ------------------------------------------------------------ spawn
    def spawn(self, description: str, prompt: str, subagent_type: str,
              task_id: str | None = None) -> dict:
        description = str(description or "").strip()
        prompt = str(prompt or "").strip()
        kind = str(subagent_type or "").strip()
        if not description or not prompt:
            return {"error": "description and prompt are required"}
        spec = self.specs.get(kind)
        if spec is None:
            return {"error": f"unknown subagent_type {kind!r}; available: {', '.join(self.specs)}"}
        if self.max_concurrency <= 0:
            return {"error": "subagent delegation is disabled (agent.max_subagents=0)"}
        with self._lock:
            existing = self._tasks.get(str(task_id)) if task_id else None
            if task_id and existing is None:
                return {"error": f"task {task_id!r} not found"}
            if existing is not None and existing.status == "running":
                return {"error": f"task {existing.id} is still running; "
                                 "you will be notified when it finishes"}
            if len(self.running()) >= self.max_concurrency:
                busy = ", ".join(t.id for t in self.running())
                return {"error": f"max concurrent subagents ({self.max_concurrency}) reached; "
                                 f"running: {busy}. Continue your own work and wait for a report."}
            if existing is None:
                task_id = self._next_id()
                rec = TaskRecord(id=task_id, type=kind, description=description,
                                 prompt=prompt)
                try:
                    rec.session_id = self._create_child_session(
                        task_id, kind, description, prompt, spec)
                except Exception as exc:  # noqa: BLE001
                    log.exception("could not create child session for task %s", task_id)
                    return {"error": f"could not create subagent session: {exc}"}
                self._tasks[task_id] = rec
                self._order.append(task_id)
            else:
                rec = existing
                rec.type = kind
                rec.description = description
                previous = rec.summary or rec.error or "(no report)"
                rec.prompt = (f"Continuation of task {rec.id}. Previous report:\n{previous}\n\n"
                              f"New instructions:\n{prompt}")
                rec.status = "running"
                rec.summary = ""
                rec.error = ""
                rec.steps = 0
                rec.tool_calls = 0
                rec.retries = 0
                rec.finished_at = None
                rec.cancel_event = threading.Event()
                if rec.session_id:
                    try:
                        self._append_child_message(rec.session_id, rec.prompt, rec.id)
                    except Exception as exc:  # noqa: BLE001
                        log.exception("could not append follow-up to task %s", rec.id)
                        return {"error": f"could not continue subagent session: {exc}"}
            thread = threading.Thread(target=self._run, args=(rec, spec),
                                      name=f"keikan-{rec.id}", daemon=True)
            rec.thread = thread
            thread.start()
        return {
            "task_id": rec.id,
            "status": "running",
            "output": (
                f"The subagent is working in the background (task_id: {rec.id}). "
                "You will be notified automatically when it finishes.\n"
                "DO NOT sleep, poll for progress, ask the subagent for status, or "
                "duplicate this subagent's work; avoid working with the same files or "
                "topics it is using.\n"
                "Work on non-overlapping tasks, or continue with other findings and "
                "end your response."
            ),
        }

    def cancel(self, task_id: str) -> dict:
        with self._lock:
            rec = self._tasks.get(str(task_id))
            if rec is None:
                return {"error": f"task {task_id!r} not found"}
            if rec.status != "running":
                return {"task_id": rec.id, "status": rec.status, "cancelled": False}
            rec.cancel_event.set()
            return {"task_id": rec.id, "status": "cancelling", "cancelled": True}

    # ------------------------------------------------------------ child run
    def _run(self, rec: TaskRecord, spec: SubagentSpec) -> None:
        from ..llm import BudgetStop

        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            store = SessionStore(conn)
            for attempt in (1, 2):
                llm = None
                try:
                    llm = self.llm_factory(conn, "subagent")
                    if not bool(getattr(llm, "configured", True)):
                        why = ""
                        if hasattr(llm, "why_unavailable"):
                            try:
                                why = str(llm.why_unavailable())
                            except Exception:  # noqa: BLE001
                                why = ""
                        raise RuntimeError(why or "llm not configured for subagent")
                    try:
                        llm.session_id = rec.session_id
                    except Exception:  # noqa: BLE001 - fake LLM
                        pass
                    if rec.session_id:
                        try:
                            store.update_metadata(rec.session_id, {"status": "running"},
                                                  model=getattr(llm, "model", None) or None)
                        except Exception:  # noqa: BLE001
                            pass
                    tools = spec.build_tools(conn, llm)
                    stop = self._stop_check(conn, rec)
                    result = agent_loop.run(
                        llm, tools, spec.system, rec.prompt,
                        max_steps=self.max_steps, max_seconds=self.max_seconds,
                        finish_tool="finish", should_stop=stop,
                        session_store=store if rec.session_id else None,
                        session_id=rec.session_id or None,
                    )
                    rec.steps = result.steps
                    rec.tool_calls = result.tool_calls
                    if result.stopped == "done":
                        rec.status = "completed"
                        rec.summary = result.summary
                    elif result.stopped == "no_finish":
                        rec.status = "completed" if result.summary else "error"
                        rec.summary = result.summary
                        if not result.summary:
                            rec.error = (
                                "subagent ended without finish or a summary "
                                f"(finish_reason={result.finish_reason or 'unknown'}, "
                                f"steps={result.steps}, tool_calls={result.tool_calls})")
                    elif result.stopped == "budget":
                        rec.status = "budget"
                        rec.error = result.error or "budget stop"
                        with self._cond:
                            self.fatal = rec.error
                            self._cond.notify_all()
                    elif result.stopped == "cancelled":
                        reason = result.error or ""
                        if self.fatal and reason == self.fatal:
                            if ("spend limit" in reason or "token budget" in reason):
                                rec.status = "budget"
                            else:
                                rec.status = "interrupted"
                        else:
                            rec.status = "cancelled"
                        rec.error = reason
                    else:
                        rec.status = result.stopped if result.stopped in (
                            "error", "max_steps", "timeout") else "error"
                        rec.error = result.error or result.stopped
                except BudgetStop as exc:
                    rec.status = "budget"
                    rec.error = str(exc)
                    with self._cond:
                        self.fatal = rec.error
                        self._cond.notify_all()
                except Exception as exc:  # noqa: BLE001 - a child failure is a report, not a crash
                    log.exception("subagent %s failed", rec.id)
                    rec.status = "error"
                    rec.error = f"{type(exc).__name__}: {exc}"
                finally:
                    try:
                        if llm is not None:
                            llm.close()
                    except Exception:  # noqa: BLE001
                        pass
                if rec.status != "error":
                    break
                if (attempt == 1 and not rec.cancel_event.is_set()
                        and not self.fatal):
                    rec.retries += 1
                    log.warning("subagent %s (%s) failed (%s); retrying once",
                                rec.id, rec.type,
                                " ".join((rec.error or "").split())[:200])
                    rec.status = "running"
                    rec.summary = ""
                    rec.error = ""
                    rec.steps = 0
                    rec.tool_calls = 0
                    continue
                break
        except Exception as exc:  # noqa: BLE001 - outer db failure still reports
            log.exception("subagent %s failed to start", rec.id)
            rec.status = "error"
            rec.error = f"{type(exc).__name__}: {exc}"
        finally:
            rec.finished_at = time.time()
            session_status = {
                "completed": "completed", "error": "error",
                "cancelled": "cancelled", "budget": "budget",
                "interrupted": "interrupted",
            }.get(rec.status, "error")
            message = {"role": "user", "content": format_report(rec)}
            with self._cond:
                self._messages.append(message)
                self._cond.notify_all()
            self._persist_task(rec, session_status)
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass
            log.info("subagent %s (%s) %s%s: %s", rec.id, rec.type, rec.status,
                     f" after {rec.retries} retry" if rec.retries else "",
                     " ".join((rec.summary or rec.error or "").split())[:160])

    def _stop_check(self, conn: sqlite3.Connection,
                    rec: TaskRecord) -> Callable[[], str | None]:
        parent_check = self.stop_factory(conn) if self.stop_factory else None

        def check() -> str | None:
            with self._lock:
                fatal = self.fatal
            if fatal:
                return fatal
            if rec.cancel_event.is_set():
                return "cancelled by the parent agent"
            if parent_check is not None:
                return parent_check()
            return None

        return check

    # ------------------------------------------------------------ background hook
    def drain(self) -> list[dict]:
        with self._lock:
            messages, self._messages = self._messages, []
            return messages

    def active(self) -> bool:
        with self._lock:
            if self._messages:
                return True
            return any(self._tasks[i].status == "running" for i in self._order)

    def wait(self, timeout: float = 1.0) -> bool:
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._cond:
            while not self._messages:
                if not any(self._tasks[i].status == "running" for i in self._order):
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def close(self) -> None:
        """Cancel running children and wait for their threads to leave the DB/sandbox."""
        with self._lock:
            threads = []
            for rec in self._tasks.values():
                if rec.status == "running":
                    rec.cancel_event.set()
                if rec.thread is not None and rec.thread.is_alive():
                    threads.append(rec.thread)
        for thread in threads:
            thread.join()
        with self._cond:
            self._cond.notify_all()


def format_report(rec: TaskRecord) -> str:
    """One child completion as a message in the parent's transcript."""
    desc = rec.description.replace('"', "'")
    body = rec.summary.strip() or rec.error.strip() or "(no output)"
    lines = [
        f'<subagent task_id="{rec.id}" type="{rec.type}" status="{rec.status}" '
        f'description="{desc}">',
        "<task_result>",
        body,
        "</task_result>",
    ]
    if rec.error and rec.summary:
        lines.insert(3, f"error: {rec.error}")
    lines.append("</subagent>")
    return "\n".join(lines)


def register_task_tools(tools: Tools, manager: TaskManager) -> None:
    """Add `task` and `task_cancel` to a parent agent's tool registry."""
    available = "\n".join(f"- {spec.name}: {spec.description}"
                          for spec in manager.specs.values())
    description = (
        "Spawn a child agent in the background to work on a self-contained task. "
        "Returns immediately with a task_id; you are notified automatically when it "
        "finishes. Do not poll or duplicate the delegated work; continue with "
        "non-overlapping work in the meantime.\n\n"
        f"Available subagents:\n{available}"
    )

    def task(args: dict) -> str:
        return json.dumps(manager.spawn(
            str(args.get("description") or ""),
            str(args.get("prompt") or ""),
            str(args.get("subagent_type") or ""),
            args.get("task_id"),
        ), ensure_ascii=False)

    def task_cancel(args: dict) -> str:
        return json.dumps(manager.cancel(str(args.get("task_id") or "")),
                          ensure_ascii=False)

    tools.add(
        "task",
        description,
        {
            "description": {"type": "string",
                            "description": "a short 3-5 word label for the task"},
            "prompt": {"type": "string",
                       "description": "the full task for the subagent; it starts with "
                                      "fresh context, so include every relevant detail"},
            "subagent_type": {"type": "string", "enum": list(manager.specs)},
            "task_id": {"type": "string",
                        "description": "resume this previous task with a follow-up prompt"},
        },
        task, ["description", "prompt", "subagent_type"],
    )
    tools.add(
        "task_cancel",
        "Cancel a running background subagent by task_id. Its report will show "
        "status=cancelled.",
        {"task_id": {"type": "string"}},
        task_cancel, ["task_id"],
    )
