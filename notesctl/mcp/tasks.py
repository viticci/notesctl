"""The MCP Tasks extension: a slow tool call answers with a task handle the client polls.

The server decides. A call from a client that declared the extension is
answered normally when it finishes within ``GRACE_SECONDS``; otherwise the
client gets a task ID and the work carries on. Tasks live in this process's
memory, so a stdio server's tasks end with the app that started it, and the
HTTP endpoint's end when it restarts.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .executor import RequestCancelled
from .jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, JsonRpcError

# Most calls finish in a second or two, and an immediate answer is easier for an app than a task.
GRACE_SECONDS = 10.0
KEEP_SECONDS = 60 * 60  # how long a finished task's result stays available
POLL_INTERVAL_MS = 2000
MAX_TASKS = 64  # at this many, a slow call keeps its request open instead of becoming a task

Cancelled = Callable[[], bool]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Task:
    title: str
    # Unguessable, because knowing the ID is what lets a client read the result.
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    status: str = "working"  # working | completed | failed | cancelled
    message: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    started: float = field(default_factory=time.time)
    finished: float | None = None
    outcome: dict[str, Any] = field(default_factory=dict)  # {"result": ...} or {"error": ...} once finished
    raised: BaseException | None = None  # re-raised to a caller still waiting for the direct answer
    cancel: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)

    def fields(self) -> dict[str, Any]:
        """The Task object every tasks response carries."""

        # The lifetime counts from creation, so it grows until the work ends: a result is kept a full hour.
        lifetime = (self.finished or time.time()) - self.started + KEEP_SECONDS
        return {
            "taskId": self.id,
            "status": self.status,
            "statusMessage": self.message or f"{self.title} is running.",
            "createdAt": self.created_at,
            "lastUpdatedAt": self.updated_at,
            "ttlMs": int(lifetime * 1000),
            "pollIntervalMs": POLL_INTERVAL_MS,
        }


class TaskStore:
    """Runs tool calls for clients with the Tasks extension and keeps the ones that became tasks."""

    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()

    def call(self, title: str, work: Callable[[Cancelled], dict[str, Any]], *, request_cancelled: Cancelled) -> dict[str, Any]:
        """Run ``work``: return its result, or a task handle once it outlasts the grace period.

        ``work`` gets a function that says whether to stop. Until the handle is
        returned that covers the request's own cancellation; afterwards only
        ``tasks/cancel`` counts, as the extension requires.
        """

        task = Task(title)
        waiting = threading.Event()
        waiting.set()

        def cancelled() -> bool:
            return task.cancel.is_set() or (waiting.is_set() and request_cancelled())

        # Over stdio this is not a daemon thread, so an exiting server waits for the change being saved and its cleanup.
        threading.Thread(target=self._run, args=(task, work, cancelled), name="notesctl-mcp-task").start()
        if not task.done.wait(GRACE_SECONDS) and self._keep(task):
            if request_cancelled():
                # Nobody will learn this ID, so stop what can still be stopped.
                task.cancel.set()
                raise RequestCancelled
            waiting.clear()
            return {"resultType": "task", **task.fields()}
        task.done.wait()
        if task.raised is not None:
            raise task.raised
        return task.outcome["result"]

    def get(self, task_id: Any) -> dict[str, Any]:
        task = self._find(task_id)
        with self._lock:
            return {**task.fields(), **task.outcome}

    def cancel(self, task_id: Any) -> None:
        """Ask a task to stop. Work already changing a note finishes first, and the task then reports its result."""

        task = self._find(task_id)
        with self._lock:
            if task.status == "working":
                task.message = "Cancelling. A change already being saved finishes first."
                task.updated_at = _now()
        task.cancel.set()

    def check(self, task_id: Any) -> None:
        self._find(task_id)

    def close(self) -> None:
        """The client is gone, so nobody can collect a result: stop every task that can stop."""

        with self._lock:
            tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel.set()

    def _run(self, task: Task, work: Callable[[Cancelled], dict[str, Any]], cancelled: Cancelled) -> None:
        status, message, outcome, raised = "completed", f"{task.title} finished.", {}, None
        try:
            outcome = {"result": work(cancelled)}
        except RequestCancelled as exc:
            status, message, raised = "cancelled", "Cancelled.", exc
        except JsonRpcError as exc:
            status, message, raised = "failed", str(exc), exc
            outcome = {"error": {"code": exc.code, "message": str(exc), **({"data": exc.data} if exc.data is not None else {})}}
        except Exception as exc:  # noqa: BLE001 — a crash ends this task, not the server
            status, message, raised = "failed", str(exc) or "Internal error", exc
            outcome = {"error": {"code": INTERNAL_ERROR, "message": str(exc) or "Internal error"}}
        with self._lock:
            task.status, task.message, task.outcome, task.raised = status, message, outcome, raised
            task.updated_at, task.finished = _now(), time.time()
        task.done.set()

    def _keep(self, task: Task) -> bool:
        """Make the task visible to tasks/get, unless too many are kept already."""

        with self._lock:
            self._expire()
            if len(self._tasks) >= MAX_TASKS:
                return False
            self._tasks[task.id] = task
            return True

    def _find(self, task_id: Any) -> Task:
        with self._lock:
            self._expire()
            task = self._tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None:
            raise JsonRpcError(INVALID_PARAMS, "Unknown task. Tasks end when NotesCTL's server stops, and an hour after they finish.")
        return task

    def _expire(self) -> None:
        oldest = time.time() - KEEP_SECONDS
        for task in [item for item in self._tasks.values() if item.finished is not None and item.finished < oldest]:
            del self._tasks[task.id]
