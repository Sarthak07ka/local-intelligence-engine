import asyncio
from dataclasses import FrozenInstanceError

import pytest

from lie.taskgraph import (
    MAX_CONCURRENCY,
    MAX_TASKS,
    Task,
    TaskGraphError,
    TaskStatus,
    execute_tasks,
    validate_tasks,
)


def test_task_is_immutable_and_hashable():
    task = Task(id="patch", depends_on=["inspect"])
    assert task.depends_on == ("inspect",)
    assert hash(task) == hash(Task(id="patch", depends_on=("inspect",)))
    with pytest.raises(FrozenInstanceError):
        task.id = "other"  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": ""},
        {"id": "  "},
        {"id": " bad"},
        {"id": "bad "},
        {"id": "a", "depends_on": "ab"},
        {"id": "a", "depends_on": b"ab"},
        {"id": "a", "depends_on": ("",)},
        {"id": "a", "depends_on": ("a",)},
        {"id": "a", "depends_on": ("b", "b")},
        {"id": "a", "timeout": 0},
        {"id": "a", "timeout": -1.0},
        {"id": "a", "timeout": float("nan")},
        {"id": "a", "timeout": float("inf")},
        {"id": "a", "timeout": True},
    ],
)
def test_task_rejects_invalid_fields(kwargs):
    with pytest.raises(TaskGraphError):
        Task(**kwargs)


def test_validate_empty_graph():
    assert validate_tasks([]) == ()


def test_validate_topological_order_diamond():
    tasks = [
        Task("report", depends_on=("unit", "lint")),
        Task("unit", depends_on=("patch",)),
        Task("lint", depends_on=("patch",)),
        Task("patch"),
    ]
    ordered = [task.id for task in validate_tasks(tasks)]
    assert ordered.index("patch") < ordered.index("unit")
    assert ordered.index("patch") < ordered.index("lint")
    assert ordered.index("unit") < ordered.index("report")
    assert ordered.index("lint") < ordered.index("report")


def test_validate_rejects_duplicate_unknown_and_cycles():
    with pytest.raises(TaskGraphError, match="Duplicate"):
        validate_tasks([Task("a"), Task("a")])

    with pytest.raises(TaskGraphError, match="unknown task 'missing'"):
        validate_tasks([Task("a", depends_on=("missing",))])

    with pytest.raises(TaskGraphError, match="cycle"):
        validate_tasks(
            [
                Task("a", depends_on=("b",)),
                Task("b", depends_on=("a",)),
            ]
        )

    with pytest.raises(TaskGraphError, match="cycle"):
        validate_tasks(
            [
                Task("root"),
                Task("a", depends_on=("root", "c")),
                Task("b", depends_on=("a",)),
                Task("c", depends_on=("b",)),
            ]
        )


def test_validate_rejects_non_task_and_enforces_task_bound():
    with pytest.raises(TaskGraphError, match="Expected Task"):
        validate_tasks(["not-a-task"])  # type: ignore[list-item]

    limit_tasks = [Task(f"t{i}") for i in range(MAX_TASKS)]
    assert len(validate_tasks(limit_tasks)) == MAX_TASKS

    with pytest.raises(TaskGraphError, match="exceeds maximum"):
        validate_tasks([Task(f"t{i}") for i in range(MAX_TASKS + 1)])

    with pytest.raises(TaskGraphError, match="exceeds maximum"):
        validate_tasks([Task("a"), Task("b"), Task("c")], max_tasks=2)

    for bad_limit in (0, MAX_TASKS + 1, True):
        with pytest.raises(TaskGraphError, match="max_tasks"):
            validate_tasks([], max_tasks=bad_limit)


@pytest.mark.parametrize("bad_concurrency", [0, -1, MAX_CONCURRENCY + 1, True, 1.5])
def test_execute_rejects_invalid_concurrency(bad_concurrency):
    async def noop(task: Task) -> str:
        return task.id

    with pytest.raises(TaskGraphError, match="concurrency"):
        asyncio.run(execute_tasks([Task("a")], noop, concurrency=bad_concurrency))


@pytest.mark.parametrize("bad_timeout", [0, -0.5, float("nan"), float("inf"), True])
def test_execute_rejects_invalid_timeout(bad_timeout):
    async def noop(task: Task) -> str:
        return task.id

    with pytest.raises(TaskGraphError, match="timeout"):
        asyncio.run(execute_tasks([Task("a")], noop, timeout=bad_timeout))


def test_execute_empty_dag():
    async def run():
        async def worker(task: Task) -> str:
            raise AssertionError("should not run")

        return await execute_tasks([], worker)

    result = asyncio.run(run())
    assert result.results == {}
    assert result.order == ()
    assert result.cancelled is False
    assert result.succeeded is True


def test_execute_respects_concurrency_bound_and_runs_in_parallel():
    async def run():
        active = 0
        peak = 0
        gate = asyncio.Event()
        started: set[str] = set()

        async def worker(task: Task) -> str:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            started.add(task.id)
            if len(started) >= 2:
                gate.set()
            try:
                if task.id in {"a", "b"}:
                    await asyncio.wait_for(gate.wait(), timeout=1.0)
                else:
                    await asyncio.sleep(0.01)
                return f"ok:{task.id}"
            finally:
                active -= 1

        tasks = [Task("a"), Task("b"), Task("c"), Task("d"), Task("e")]
        result = await execute_tasks(tasks, worker, concurrency=2)
        return result, peak

    result, peak = asyncio.run(run())
    assert result.succeeded is True
    assert peak == 2
    assert result.results["a"].value == "ok:a"


def test_execute_serial_concurrency_one():
    async def run():
        active = 0
        peak = 0

        async def worker(task: Task) -> None:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

        tasks = [Task("a"), Task("b"), Task("c")]
        result = await execute_tasks(tasks, worker, concurrency=1)
        return result, peak

    result, peak = asyncio.run(run())
    assert result.succeeded is True
    assert peak == 1
    assert all(r.value is None for r in result.results.values())


def test_execute_failure_skips_transitive_dependents_only():
    async def run():
        executed: list[str] = []

        async def worker(task: Task) -> str:
            executed.append(task.id)
            if task.id == "patch":
                raise RuntimeError("edit rejected")
            return f"done:{task.id}"

        tasks = [
            Task("prepare"),
            Task("patch", depends_on=("prepare",)),
            Task("test", depends_on=("patch",)),
            Task("report", depends_on=("test",)),
            Task("unrelated"),
        ]
        result = await execute_tasks(tasks, worker, concurrency=2)
        return result, executed

    result, executed = asyncio.run(run())
    assert result.succeeded is False
    assert list(result.results) == list(result.order)
    assert "test" not in executed
    assert "report" not in executed
    assert result.results["prepare"].status is TaskStatus.SUCCEEDED
    assert result.results["unrelated"].status is TaskStatus.SUCCEEDED
    assert result.results["patch"].status is TaskStatus.FAILED
    assert "RuntimeError: edit rejected" in (result.results["patch"].error or "")
    assert result.results["test"].status is TaskStatus.SKIPPED
    assert result.results["test"].failed_dependencies == ("patch",)
    assert result.results["report"].status is TaskStatus.SKIPPED
    assert result.results["report"].failed_dependencies == ("test",)


def test_execute_diamond_waits_for_all_dependencies_before_skipping():
    async def run():
        async def worker(task: Task) -> str:
            if task.id == "left":
                raise ValueError("left failed")
            if task.id == "right":
                await asyncio.sleep(0.02)
                return "right ok"
            return "joined"

        tasks = [
            Task("left"),
            Task("right"),
            Task("join", depends_on=("left", "right")),
        ]
        return await execute_tasks(tasks, worker, concurrency=2)

    result = asyncio.run(run())
    assert result.results["left"].status is TaskStatus.FAILED
    assert result.results["right"].status is TaskStatus.SUCCEEDED
    assert result.results["join"].status is TaskStatus.SKIPPED
    assert result.results["join"].failed_dependencies == ("left",)


def test_execute_per_task_timeout_and_default_timeout():
    async def run():
        async def worker(task: Task) -> str:
            if task.id in {"slow_default", "slow_override"}:
                await asyncio.sleep(0.5)
            return "fast"

        tasks = [
            Task("slow_default"),
            Task("slow_override", timeout=0.02),
            Task("after_timeout", depends_on=("slow_override",)),
            Task("quick"),
        ]
        return await execute_tasks(tasks, worker, concurrency=3, timeout=0.05)

    result = asyncio.run(run())
    assert result.succeeded is False
    assert result.results["slow_default"].status is TaskStatus.TIMED_OUT
    assert result.results["slow_override"].status is TaskStatus.TIMED_OUT
    assert result.results["after_timeout"].status is TaskStatus.SKIPPED
    assert result.results["after_timeout"].failed_dependencies == ("slow_override",)
    assert result.results["quick"].status is TaskStatus.SUCCEEDED


def test_execute_cancel_event_before_start():
    async def run():
        event = asyncio.Event()
        event.set()
        called = False

        async def worker(task: Task) -> str:
            nonlocal called
            called = True
            return task.id

        result = await execute_tasks(
            [Task("a"), Task("b", depends_on=("a",))],
            worker,
            cancel_event=event,
        )
        return result, called

    result, called = asyncio.run(run())
    assert called is False
    assert result.cancelled is True
    assert result.succeeded is False
    assert all(r.status is TaskStatus.CANCELLED for r in result.results.values())


def test_execute_cancel_event_mid_run_cleans_up_workers():
    async def run():
        event = asyncio.Event()
        started = asyncio.Event()
        cleaned_up = False
        unstarted_ran = False

        async def worker(task: Task) -> str:
            nonlocal cleaned_up, unstarted_ran
            if task.id == "first":
                started.set()
                try:
                    await asyncio.sleep(5)
                finally:
                    cleaned_up = True
            unstarted_ran = True
            return task.id

        dag_task = asyncio.create_task(
            execute_tasks(
                [Task("first"), Task("second", depends_on=("first",))],
                worker,
                cancel_event=event,
            )
        )
        await started.wait()
        event.set()
        result = await dag_task
        return result, cleaned_up, unstarted_ran

    result, cleaned_up, unstarted_ran = asyncio.run(run())
    assert cleaned_up is True
    assert unstarted_ran is False
    assert result.cancelled is True
    assert result.results["first"].status is TaskStatus.CANCELLED
    assert result.results["second"].status is TaskStatus.CANCELLED


def test_execute_cancel_event_set_by_finishing_worker():
    async def run():
        event = asyncio.Event()

        async def worker(task: Task) -> str:
            if task.id == "first":
                event.set()
                return "completed"
            return "should_not_run"

        return await execute_tasks(
            [Task("first"), Task("second", depends_on=("first",))],
            worker,
            cancel_event=event,
        )

    result = asyncio.run(run())
    assert result.cancelled is True
    assert result.results["first"].status is TaskStatus.SUCCEEDED
    assert result.results["first"].value == "completed"
    assert result.results["second"].status is TaskStatus.CANCELLED


def test_execute_outer_task_cancellation_cleans_up():
    async def run():
        started = asyncio.Event()
        cleaned_up = False

        async def worker(task: Task) -> str:
            nonlocal cleaned_up
            started.set()
            try:
                await asyncio.sleep(5)
            finally:
                cleaned_up = True
            return task.id

        dag_task = asyncio.create_task(
            execute_tasks([Task("a"), Task("b")], worker, concurrency=2)
        )
        await started.wait()
        dag_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dag_task
        return cleaned_up

    assert asyncio.run(run()) is True


def test_execute_worker_self_cancellation_skips_dependents():
    async def run():
        async def worker(task: Task) -> str:
            if task.id == "a":
                raise asyncio.CancelledError
            return f"ok:{task.id}"

        tasks = [
            Task("a"),
            Task("b", depends_on=("a",)),
            Task("c"),
        ]
        return await execute_tasks(tasks, worker, concurrency=2)

    result = asyncio.run(run())
    assert result.cancelled is False
    assert result.succeeded is False
    assert result.results["a"].status is TaskStatus.CANCELLED
    assert result.results["b"].status is TaskStatus.SKIPPED
    assert result.results["b"].failed_dependencies == ("a",)
    assert result.results["c"].status is TaskStatus.SUCCEEDED


def test_repair_composition_passes_outputs_between_workers():
    async def run():
        outputs: dict[str, dict[str, str]] = {}

        async def cli_worker(task: Task) -> dict[str, str]:
            if task.id == "retrieve":
                payload = {"file": "calculator.py"}
            elif task.id == "propose":
                payload = {"patch": f"fix {outputs['retrieve']['file']}"}
            elif task.id == "test":
                payload = {"status": f"passed:{outputs['propose']['patch']}"}
            elif task.id == "lint":
                payload = {"status": "clean"}
            else:
                payload = {
                    "summary": f"{outputs['test']['status']}|{outputs['lint']['status']}"
                }
            outputs[task.id] = payload
            return payload

        tasks = [
            Task("retrieve"),
            Task("propose", depends_on=("retrieve",)),
            Task("test", depends_on=("propose",), timeout=10.0),
            Task("lint", depends_on=("propose",), timeout=5.0),
            Task("report", depends_on=("test", "lint")),
        ]
        return await execute_tasks(tasks, cli_worker, concurrency=2)

    result = asyncio.run(run())
    assert result.succeeded is True
    assert result.results["report"].value == {
        "summary": "passed:fix calculator.py|clean"
    }
