"""Execute a user-authored DAG of sandboxed repository repairs."""

import asyncio
import uuid
from dataclasses import asdict
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .gateway import LocalGateway
from .model import FixtureModel
from .runtime import Runtime
from .sandbox import DockerSandbox, redact_output
from .taskgraph import Task, execute_tasks

MAX_MANIFEST = 64 * 1024


class RepairTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=80)
    repository: str = Field(min_length=1, max_length=500)
    goal: str = Field(min_length=1, max_length=2000)
    depends_on: list[str] = Field(default_factory=list, max_length=16)
    attempts: int = Field(default=2, ge=1, le=5)
    fixture: bool = False
    models: list[str] = Field(default_factory=list, max_length=3)


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: list[RepairTask] = Field(min_length=1, max_length=16)
    concurrency: int = Field(default=1, ge=1, le=2)


def load_manifest(path: Path) -> Manifest:
    with path.open("rb") as stream:
        data = stream.read(MAX_MANIFEST + 1)
    if len(data) > MAX_MANIFEST:
        raise ValueError("Workflow manifest exceeds 64 KiB")
    return Manifest.model_validate_json(data)


async def run_workflow(
    manifest: Manifest, workspace: Path, state: Path
) -> tuple[dict, bool]:
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir() or state.resolve().is_relative_to(workspace):
        raise ValueError("Workspace must be a directory with state outside it")
    gate = DockerSandbox()
    specs = {}
    for spec in manifest.tasks:
        repo = (workspace / spec.repository).resolve(strict=True)
        if not repo.is_relative_to(workspace) or not repo.is_dir():
            raise ValueError(
                "Workflow repositories must be inside the authorized workspace"
            )
        if spec.fixture == bool(spec.models):
            raise ValueError(
                "Every task must select fixture mode or explicit local models"
            )
        model = FixtureModel() if spec.fixture else LocalGateway(spec.models)
        specs[spec.id] = (spec, repo, Runtime(state, model, gate))
    graph = [Task(spec.id, tuple(spec.depends_on)) for spec in manifest.tasks]
    run_ids = {}

    async def run(task: Task) -> str:
        spec, repo, runtime = specs[task.id]
        run_id = uuid.uuid4().hex
        run_ids[task.id] = run_id
        worker = asyncio.create_task(
            asyncio.to_thread(
                runtime.run, repo, spec.goal, spec.attempts, run_id=run_id
            )
        )
        try:
            _, passed = await asyncio.shield(worker)
        except asyncio.CancelledError:
            try:
                await asyncio.to_thread(runtime.cancel, run_id)
            except (OSError, ValueError):
                pass
            await worker
            raise
        if not passed:
            raise ValueError("Repair did not produce verified evidence")
        return run_id

    result = await execute_tasks(
        graph, run, concurrency=manifest.concurrency, timeout=1300
    )
    return {
        "order": result.order,
        "results": {
            name: asdict(item)
            | {"run_id": run_ids.get(name), "error": redact_output(item.error or "")}
            for name, item in result.results.items()
        },
    }, result.succeeded
