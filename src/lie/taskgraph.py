"""Bounded async task DAG executor for ordinary software repair workflows."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Generic, TypeVar

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_CONCURRENCY",
    "MAX_TASKS",
    "MIN_CONCURRENCY",
    "GraphResult",
    "Task",
    "TaskGraphError",
    "TaskResult",
    "TaskStatus",
    "execute_tasks",
    "validate_tasks",
]

MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 4
MAX_TASKS = 32
DEFAULT_TIMEOUT_SECONDS = 30.0

T = TypeVar("T")


class TaskGraphError(ValueError):
    """Raised when a task graph or execution option is invalid."""


class TaskStatus(StrEnum):
    """Terminal state of a task in a DAG execution."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


def _validate_task_id(value: object, *, field: str = "task id") -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise TaskGraphError(f"Invalid {field}: {value!r}")
    return value


def _validate_timeout(value: float, *, field: str = "timeout") -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise TaskGraphError(f"{field} must be a positive finite number")
    return float(value)


def _validate_concurrency(concurrency: int) -> int:
    if (
        isinstance(concurrency, bool)
        or not isinstance(concurrency, int)
        or not MIN_CONCURRENCY <= concurrency <= MAX_CONCURRENCY
    ):
        raise TaskGraphError(
            f"concurrency must be an integer between {MIN_CONCURRENCY} and {MAX_CONCURRENCY}"
        )
    return concurrency


def _validate_max_tasks(max_tasks: int) -> int:
    if (
        isinstance(max_tasks, bool)
        or not isinstance(max_tasks, int)
        or not 1 <= max_tasks <= MAX_TASKS
    ):
        raise TaskGraphError(f"max_tasks must be an integer between 1 and {MAX_TASKS}")
    return max_tasks


@dataclass(frozen=True)
class Task:
    """Immutable DAG task node with declared dependency IDs."""

    id: str
    depends_on: tuple[str, ...] = ()
    timeout: float | None = None

    def __post_init__(self) -> None:
        _validate_task_id(self.id)
        if isinstance(self.depends_on, (str, bytes)):
            raise TaskGraphError("depends_on must be a sequence of task IDs, not text")
        deps = (
            self.depends_on
            if isinstance(self.depends_on, tuple)
            else tuple(self.depends_on)
        )
        seen: set[str] = set()
        for dep in deps:
            _validate_task_id(dep, field="dependency id")
            if dep == self.id:
                raise TaskGraphError(f"Task {self.id!r} cannot depend on itself")
            if dep in seen:
                raise TaskGraphError(
                    f"Task {self.id!r} has duplicate dependency {dep!r}"
                )
            seen.add(dep)
        object.__setattr__(self, "depends_on", deps)
        if self.timeout is not None:
            object.__setattr__(
                self, "timeout", _validate_timeout(self.timeout, field="task timeout")
            )


@dataclass(frozen=True)
class TaskResult(Generic[T]):
    """Structured outcome recorded for a single task."""

    task_id: str
    status: TaskStatus
    value: T | None = None
    error: str | None = None
    duration_seconds: float = 0.0
    failed_dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class GraphResult(Generic[T]):
    """Aggregate result for a bounded DAG execution."""

    results: dict[str, TaskResult[T]]
    order: tuple[str, ...]
    cancelled: bool = False

    @property
    def succeeded(self) -> bool:
        return not self.cancelled and all(
            result.status is TaskStatus.SUCCEEDED for result in self.results.values()
        )


def validate_tasks(
    tasks: Sequence[Task], *, max_tasks: int = MAX_TASKS
) -> tuple[Task, ...]:
    """Validate bounds, uniqueness, dependency references, and acyclicity.

    Returns the tasks in a deterministic topological order.
    """
    limit = _validate_max_tasks(max_tasks)
    if len(tasks) > limit:
        raise TaskGraphError(f"Task count {len(tasks)} exceeds maximum of {limit}")

    by_id: dict[str, Task] = {}
    for item in tasks:
        if not isinstance(item, Task):
            raise TaskGraphError(f"Expected Task instance, got {type(item).__name__}")
        if item.id in by_id:
            raise TaskGraphError(f"Duplicate task id: {item.id!r}")
        by_id[item.id] = item

    dependents: dict[str, list[str]] = {task_id: [] for task_id in by_id}
    in_degree: dict[str, int] = {}
    for task in by_id.values():
        for dep in task.depends_on:
            if dep not in by_id:
                raise TaskGraphError(
                    f"Task {task.id!r} depends on unknown task {dep!r}"
                )
            dependents[dep].append(task.id)
        in_degree[task.id] = len(task.depends_on)

    queue: deque[str] = deque(
        task_id for task_id, degree in in_degree.items() if degree == 0
    )
    ordered: list[Task] = []
    while queue:
        current = queue.popleft()
        ordered.append(by_id[current])
        for child in dependents[current]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    if len(ordered) != len(by_id):
        cycle_nodes = sorted(
            task_id for task_id, degree in in_degree.items() if degree > 0
        )
        raise TaskGraphError(
            f"Dependency cycle detected involving: {', '.join(cycle_nodes)}"
        )

    return tuple(ordered)


async def _run_task(
    task: Task,
    runner: Callable[[Task], Awaitable[T]],
    timeout: float,
) -> TaskResult[T]:
    started = time.monotonic()
    try:
        value = await asyncio.wait_for(runner(task), timeout=timeout)
    except TimeoutError:
        return TaskResult(
            task_id=task.id,
            status=TaskStatus.TIMED_OUT,
            error=f"Timed out after {timeout:g}s",
            duration_seconds=max(0.0, time.monotonic() - started),
        )
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        return TaskResult(
            task_id=task.id,
            status=TaskStatus.FAILED,
            error=detail,
            duration_seconds=max(0.0, time.monotonic() - started),
        )
    return TaskResult(
        task_id=task.id,
        status=TaskStatus.SUCCEEDED,
        value=value,
        duration_seconds=max(0.0, time.monotonic() - started),
    )


def _format_cancelled(task_id: str, error: str) -> TaskResult[T]:
    return TaskResult(task_id=task_id, status=TaskStatus.CANCELLED, error=error)


def _ordered_results(
    order: tuple[str, ...], raw: dict[str, TaskResult[T]]
) -> dict[str, TaskResult[T]]:
    return {task_id: raw[task_id] for task_id in order}


async def execute_tasks(
    tasks: Sequence[Task],
    runner: Callable[[Task], Awaitable[T]],
    *,
    concurrency: int = 1,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_tasks: int = MAX_TASKS,
    cancel_event: asyncio.Event | None = None,
) -> GraphResult[T]:
    """Execute a validated task DAG with bounded concurrency and clean cancellation."""
    limit = _validate_concurrency(concurrency)
    default_timeout = _validate_timeout(timeout)
    ordered = validate_tasks(tasks, max_tasks=max_tasks)
    order = tuple(task.id for task in ordered)

    if not ordered:
        return GraphResult(
            results={},
            order=(),
            cancelled=bool(cancel_event is not None and cancel_event.is_set()),
        )

    if cancel_event is not None and cancel_event.is_set():
        cancelled_results = {
            task_id: _format_cancelled(task_id, "Cancelled before start")
            for task_id in order
        }
        return GraphResult(results=cancelled_results, order=order, cancelled=True)

    by_id = {task.id: task for task in ordered}
    dependents: dict[str, list[str]] = {task.id: [] for task in ordered}
    remaining_deps: dict[str, int] = {}
    for task in ordered:
        remaining_deps[task.id] = len(task.depends_on)
        for dep in task.depends_on:
            dependents[dep].append(task.id)

    raw_results: dict[str, TaskResult[T]] = {}
    ready: deque[str] = deque(
        task.id for task in ordered if remaining_deps[task.id] == 0
    )
    running: dict[asyncio.Task[TaskResult[T]], str] = {}
    cancel_waiter: asyncio.Task[bool] | None = (
        asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
    )
    cancelled = False

    def resolve_children(parent_id: str) -> None:
        for child_id in dependents[parent_id]:
            remaining_deps[child_id] -= 1
            if remaining_deps[child_id] != 0:
                continue
            child = by_id[child_id]
            failed_deps = tuple(
                dep
                for dep in child.depends_on
                if raw_results[dep].status is not TaskStatus.SUCCEEDED
            )
            if failed_deps:
                raw_results[child_id] = TaskResult(
                    task_id=child_id,
                    status=TaskStatus.SKIPPED,
                    error=f"Skipped due to failed dependencies: {', '.join(failed_deps)}",
                    failed_dependencies=failed_deps,
                )
                resolve_children(child_id)
            else:
                ready.append(child_id)

    try:
        while (ready or running) and not cancelled:
            while len(running) < limit and ready and not cancelled:
                task_id = ready.popleft()
                task = by_id[task_id]
                effective_timeout = (
                    default_timeout if task.timeout is None else task.timeout
                )
                worker_task = asyncio.create_task(
                    _run_task(task, runner, effective_timeout)
                )
                running[worker_task] = task_id

            if not running:
                break

            wait_set: set[asyncio.Task[object]] = set(running)
            if cancel_waiter is not None:
                wait_set.add(cancel_waiter)

            done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)

            for finished in done:
                if finished is cancel_waiter:
                    continue
                task_id = running.pop(finished)  # type: ignore[arg-type]
                if finished.cancelled():
                    raw_results[task_id] = _format_cancelled(task_id, "Task cancelled")
                else:
                    raw_results[task_id] = finished.result()  # type: ignore[assignment]
                resolve_children(task_id)

            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break

        if cancelled:
            in_flight = list(running.items())
            running.clear()
            for worker_task, _ in in_flight:
                worker_task.cancel()
            if in_flight:
                await asyncio.gather(
                    *(worker_task for worker_task, _ in in_flight),
                    return_exceptions=True,
                )
            for worker_task, task_id in in_flight:
                if worker_task.cancelled():
                    raw_results[task_id] = _format_cancelled(task_id, "Task cancelled")
                else:
                    raw_results[task_id] = worker_task.result()

            for task_id in order:
                if task_id not in raw_results:
                    raw_results[task_id] = _format_cancelled(
                        task_id, "Cancelled before start"
                    )
    finally:
        pending_cleanup: list[asyncio.Task[object]] = []
        if running:
            for worker_task in running:
                worker_task.cancel()
                pending_cleanup.append(worker_task)
            running.clear()
        if cancel_waiter is not None:
            if not cancel_waiter.done():
                cancel_waiter.cancel()
            pending_cleanup.append(cancel_waiter)
        if pending_cleanup:
            await asyncio.gather(*pending_cleanup, return_exceptions=True)

    return GraphResult(
        results=_ordered_results(order, raw_results),
        order=order,
        cancelled=cancelled,
    )
