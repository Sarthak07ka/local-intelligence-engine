"""Loopback-only API for the user-selected workspace."""

import asyncio
import json
import re
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .artifacts import approve, verified_patch
from .gateway import LocalGateway
from .memory import MemoryStore
from .model import FixtureModel, ModelError, OllamaModel
from .research import ResearchStore
from .retrieval import search
from .runtime import Runtime, TestRunner
from .sandbox import DockerSandbox, redact_output
from .store import Journal
from .study import run_study
from .study_cache import StudyCache
from .workspace import CODE_TYPES, read_source

TERMINAL = {"failed", "cancelled", "awaiting_approval", "complete"}


class ModelChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fixture: bool = False
    models: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=3
    )

    def build(self):
        if self.fixture == bool(self.models):
            raise ValueError(
                "Choose the fixture model or one to three local Ollama models"
            )
        return FixtureModel() if self.fixture else LocalGateway(self.models)


class StartRequest(ModelChoice):
    repository: str = Field(default=".", min_length=1, max_length=2048)
    goal: str = Field(min_length=1, max_length=4096)
    attempts: int = Field(default=5, ge=1, le=5)


class StudyRequest(BaseModel):
    repository: str = Field(default=".", min_length=1, max_length=2048)
    goal: str = Field(min_length=1, max_length=4096)


class NoteRequest(BaseModel):
    scope: Literal["project", "preference", "session", "research"]
    content: str = Field(min_length=1, max_length=8192)
    provenance: str = Field(min_length=1, max_length=500)


def create_app(
    workspace: Path,
    state: Path,
    *,
    ui: Path | None = None,
    sandbox: TestRunner | None = None,
    study_model_factory: Callable[[], Any] | None = None,
) -> FastAPI:
    workspace = workspace.resolve(strict=True)
    state = state.resolve()
    if not workspace.is_dir() or state.is_relative_to(workspace):
        raise ValueError("Select a workspace directory with state outside it")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    journal = Journal(state / "runs.sqlite")
    notes = MemoryStore(state / "memory.sqlite")
    research = ResearchStore(state / "research.sqlite")
    study_cache = StudyCache(state / "study_cache.sqlite")
    sandbox = sandbox or DockerSandbox()
    worker: asyncio.Task | None = None
    active_id: str | None = None
    worker_error: str | None = None
    study_busy = False
    study_jobs: dict[str, dict[str, Any]] = {}
    study_tasks: set[asyncio.Task] = set()

    def build_study_model():
        if study_model_factory is not None:
            return study_model_factory()
        return OllamaModel("qwen3:8b", timeout=180)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if worker is not None:
            await worker
        if study_tasks:
            await asyncio.gather(*list(study_tasks), return_exceptions=True)

    app = FastAPI(
        title="Local Intelligence Engine",
        version="1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
    )

    @app.middleware("http")
    async def protect_local_mutations(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.headers.get("x-lie-client") != "workspace":
                return JSONResponse(
                    {"detail": "Workspace request header required"}, status_code=403
                )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; frame-ancestors 'none'"
        )
        return response

    @app.exception_handler(ValueError)
    async def invalid_input(request: Request, error: ValueError):
        return JSONResponse({"detail": redact_output(str(error))}, status_code=400)

    def checked_id(run_id: str) -> str:
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise HTTPException(404, "Unknown run")
        if run_id != active_id and not journal.history(run_id):
            raise HTTPException(404, "Unknown run")
        return run_id

    def repo_path(relative: str) -> Path:
        candidate = (workspace / relative).resolve()
        if not candidate.is_relative_to(workspace) or not candidate.is_dir():
            raise HTTPException(
                400, "Repository must be a directory within the authorized workspace"
            )
        return candidate

    def guard_worker() -> None:
        if worker is not None and not worker.done():
            raise HTTPException(409, "One run is already active")

    async def execute(operation, *args, **kwargs):
        nonlocal worker_error
        try:
            await asyncio.to_thread(operation, *args, **kwargs)
        except (OSError, ValueError) as error:
            worker_error = redact_output(str(error))

    @app.get("/api/v1/config")
    def config():
        return {"workspace": str(workspace), "max_parallel_runs": 1}

    def prune_study_jobs() -> None:
        excess = len(study_jobs) - 19
        if excess <= 0:
            return
        removable = [
            job_id
            for job_id, job in study_jobs.items()
            if job["state"] != "running"
        ][:excess]
        for job_id in removable:
            study_jobs.pop(job_id, None)

    @app.post("/api/v1/study")
    async def study(payload: StudyRequest):
        nonlocal study_busy
        if study_busy:
            raise HTTPException(409, "A repository study is already running")
        study_busy = True
        try:
            return await asyncio.to_thread(
                run_study,
                workspace,
                payload.repository,
                payload.goal,
                build_study_model(),
                study_cache,
            )
        except ModelError as error:
            raise HTTPException(502, redact_output(str(error))) from error
        finally:
            study_busy = False

    @app.post("/api/v1/study/jobs", status_code=202)
    async def start_study_job(payload: StudyRequest):
        nonlocal study_busy
        if study_busy:
            raise HTTPException(409, "A repository study is already running")
        study_busy = True
        job_id = uuid.uuid4().hex
        job: dict[str, Any] = {
            "id": job_id,
            "state": "running",
            "progress": {
                "stage": "starting",
                "message": "Preparing the repository study",
            },
            "result": None,
            "error": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        prune_study_jobs()
        study_jobs[job_id] = job

        def on_progress(event: dict[str, Any]) -> None:
            if job["state"] == "running":
                job["progress"] = event

        async def run_job() -> None:
            nonlocal study_busy
            try:
                result = await asyncio.to_thread(
                    run_study,
                    workspace,
                    payload.repository,
                    payload.goal,
                    build_study_model(),
                    study_cache,
                    on_progress,
                )
            except (OSError, ValueError, ModelError) as error:
                job["error"] = redact_output(str(error))[:600] or "Study failed"
                job["progress"] = {"stage": "failed", "message": "Study failed"}
                job["state"] = "failed"
            except Exception as error:
                job["error"] = (
                    "Study failed unexpectedly: " + redact_output(str(error))
                )[:600]
                job["progress"] = {"stage": "failed", "message": "Study failed"}
                job["state"] = "failed"
            else:
                job["result"] = result
                job["progress"] = {"stage": "complete", "message": "Study complete"}
                job["state"] = "complete"
            finally:
                study_busy = False

        task = asyncio.create_task(run_job())
        study_tasks.add(task)
        task.add_done_callback(study_tasks.discard)
        return {"id": job_id, "state": "running"}

    @app.get("/api/v1/study/jobs/{job_id}")
    def study_job(job_id: str):
        if not re.fullmatch(r"[a-f0-9]{32}", job_id) or job_id not in study_jobs:
            raise HTTPException(404, "Unknown study job")
        job = study_jobs[job_id]
        return {
            "id": job["id"],
            "state": job["state"],
            "progress": job["progress"],
            "result": job["result"],
            "error": job["error"],
            "created_at": job["created_at"],
        }

    @app.get("/api/v1/runs")
    def runs():
        return journal.recent_runs()

    @app.post("/api/v1/runs", status_code=202)
    async def start(payload: StartRequest):
        nonlocal worker, active_id, worker_error
        guard_worker()
        repository = repo_path(payload.repository)
        runtime = Runtime(state, payload.build(), sandbox)
        active_id = uuid.uuid4().hex
        worker_error = None
        worker = asyncio.create_task(
            execute(
                runtime.run,
                repository,
                payload.goal,
                payload.attempts,
                run_id=active_id,
            )
        )
        return {"id": active_id}

    @app.get("/api/v1/runs/{run_id}")
    def run(run_id: str):
        checked_id(run_id)
        events = journal.history(run_id)
        error = worker_error if run_id == active_id else None
        return {
            "id": run_id,
            "events": events,
            "worker_error": error,
            "reviews": journal.reviews(run_id),
        }

    @app.get("/api/v1/runs/{run_id}/events")
    async def events(run_id: str):
        checked_id(run_id)

        async def generate():
            cursor = 0
            while True:
                history = await asyncio.to_thread(journal.history, run_id)
                for event in history[cursor:]:
                    yield "data: " + json.dumps(event) + "\n\n"
                cursor = len(history)
                working = (
                    run_id == active_id and worker is not None and not worker.done()
                )
                if not working:
                    if run_id == active_id and worker_error:
                        yield (
                            "event: worker-error\ndata: "
                            + json.dumps(worker_error)
                            + "\n\n"
                        )
                    else:
                        yield "event: done\ndata: {}\n\n"
                    break
                await asyncio.sleep(0.5)

        return StreamingResponse(generate(), media_type="text/event-stream")

    @app.post("/api/v1/runs/{run_id}/resume", status_code=202)
    async def resume(run_id: str, payload: ModelChoice):
        nonlocal worker, active_id, worker_error
        checked_id(run_id)
        guard_worker()
        history = journal.history(run_id)
        if not history or history[-1]["state"] in TERMINAL | {"received"}:
            raise HTTPException(409, "Run has no recoverable checkpoint")
        runtime = Runtime(state, payload.build(), sandbox)
        active_id = run_id
        worker_error = None
        worker = asyncio.create_task(execute(runtime.resume, run_id))
        return {"id": run_id}

    @app.post("/api/v1/runs/{run_id}/pause")
    def pause(run_id: str):
        Runtime(state, FixtureModel(), sandbox).pause(checked_id(run_id))
        return {"requested": True}

    @app.post("/api/v1/runs/{run_id}/cancel")
    def cancel(run_id: str):
        Runtime(state, FixtureModel(), sandbox).cancel(checked_id(run_id))
        return {"requested": True}

    @app.post("/api/v1/runs/{run_id}/approve")
    def approve_run(run_id: str):
        path = approve(state, journal, checked_id(run_id))
        return {"artifact": str(path)}

    @app.get("/api/v1/runs/{run_id}/diff")
    def diff(run_id: str):
        patch, digest = verified_patch(journal.history(checked_id(run_id)))
        return {"patch": redact_output(patch), "digest": digest}

    @app.get("/api/v1/search")
    def code_search(
        query: Annotated[str, Query(min_length=1, max_length=1024)],
        repository: str = ".",
    ):
        return [
            asdict(hit)
            for hit in search(read_source(repo_path(repository), CODE_TYPES), query)
        ]

    @app.get("/api/v1/memory/{project}")
    def list_memory(project: str):
        return [note.to_dict() for note in notes.list(project)]

    @app.post("/api/v1/memory/{project}", status_code=201)
    def add_memory(project: str, payload: NoteRequest):
        return notes.create(
            project, payload.scope, payload.content, payload.provenance
        ).to_dict()

    @app.delete("/api/v1/memory/{project}/{note_id}")
    def delete_memory(project: str, note_id: str):
        if not notes.delete(project, note_id):
            raise HTTPException(404, "Note not found")
        return {"deleted": note_id}

    @app.get("/api/v1/research/{project}")
    def list_research(project: str):
        return [source.to_dict() for source in research.list_sources(project)]

    @app.get("/api/v1/research/{project}/report")
    def report(project: str):
        return {"markdown": research.render_report(project)}

    if ui is not None:
        app.mount("/", StaticFiles(directory=ui, html=True), name="workspace-ui")
    return app
