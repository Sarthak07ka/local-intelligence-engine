"""Bounded local Python repair loop."""

import fcntl
import hashlib
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Protocol

from .debugger import diagnose, patch_identity, test_count, test_outcomes
from .gateway import LocalGateway
from .model import Model
from .remote import RemoteModel
from .retrieval import search
from .sandbox import DockerSandbox, TestResult, redact_output
from .store import RECOVERABLE, Journal
from .workspace import apply_proposal, read_source, unified_diff, write_snapshot


class RunCancelled(RuntimeError):
    pass


class RunPaused(RuntimeError):
    pass


@contextmanager
def run_lock(root: Path):
    with (root / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class TestRunner(Protocol):
    def test(self, workspace: Path) -> TestResult: ...


class Runtime:
    def __init__(self, state: Path, model: Model, sandbox: TestRunner):
        self.state = state.resolve()
        self.model = model
        self.sandbox = sandbox

    @property
    def journal(self) -> Journal:
        return Journal(self.state / "runs.sqlite")

    def run(
        self, repo: Path, goal: str, attempts: int = 5, *, run_id: str | None = None
    ) -> tuple[str, bool]:
        repo = repo.resolve(strict=True)
        if self.state.is_relative_to(repo):
            raise ValueError("State must be outside the source repository")
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_id = run_id or uuid.uuid4().hex
        journal = self.journal
        if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
            raise ValueError("Invalid run ID")
        root = self.state / run_id
        root.mkdir(mode=0o700)
        with run_lock(root):
            journal.advance(
                run_id, "received", goal=redact_output(goal), attempts=attempts
            )
            try:
                if not 1 <= attempts <= 5:
                    raise ValueError("Attempts must be between one and five")
                original = read_source(repo)
                if not original:
                    raise ValueError("No Python files found")
                write_snapshot(root / "baseline", original)
                journal.advance(
                    run_id,
                    "baselining",
                    files=len(original),
                    snapshot=patch_identity(original),
                    execution=self.execution_metadata(),
                )
                return self.repair(run_id, root, original, goal, attempts, 1, set())
            except Exception as error:
                self.record_failure(run_id, error)
                return run_id, False

    def resume(self, run_id: str) -> tuple[str, bool]:
        if isinstance(self.model, RemoteModel):
            raise ValueError("Recover hosted runs with a local adapter")
        root = self.state / run_id
        with run_lock(root):
            history = self.journal.history(run_id)
            if not history or history[-1]["state"] not in RECOVERABLE:
                raise ValueError("Run is not resumable")
            baselines = [
                event["data"] for event in history if event["state"] == "baselining"
            ]
            if not baselines or "snapshot" not in baselines[0]:
                raise ValueError("Run has no sealed baseline")
            original = read_source(root / "baseline")
            if patch_identity(original) != baselines[0]["snapshot"]:
                raise ValueError("Baseline snapshot integrity check failed")
            if sum(event["state"] == "recovering" for event in history) >= 5:
                raise ValueError("Recovery limit reached")
            tested = [
                event
                for event in history
                if event["state"] in {"tested", "proposal_rejected"}
            ]
            next_attempt = 1 + max(
                (event["data"]["attempt"] for event in tested), default=0
            )
            seen = {
                event["data"]["patch"] for event in tested if "patch" in event["data"]
            }
            initial = history[0]["data"]
            (root / "pause.requested").unlink(missing_ok=True)
            self.journal.advance(run_id, "recovering", previous=history[-1]["state"])
            self.journal.advance(run_id, "baselining", **baselines[0])
            return self.repair(
                run_id,
                root,
                original,
                initial["goal"],
                initial["attempts"],
                next_attempt,
                seen,
            )

    def cancel(self, run_id: str) -> None:
        self.request_control(run_id, "cancel")

    def pause(self, run_id: str) -> None:
        self.request_control(run_id, "pause")

    def request_control(self, run_id: str, action: str) -> None:
        allowed = RECOVERABLE | ({"received"} if action == "cancel" else set())
        if action == "pause":
            allowed = allowed - {"paused"}
        history = self.journal.history(run_id)
        if not history or history[-1]["state"] not in allowed:
            raise ValueError(f"Run cannot accept a {action} request")
        root = self.state / run_id
        (root / f"{action}.requested").touch()
        try:
            with run_lock(root):
                history = self.journal.history(run_id)
                if history[-1]["state"] in allowed:
                    state = "cancelled" if action == "cancel" else "paused"
                    self.journal.advance(run_id, state)
        except BlockingIOError:
            # The active worker observes the request at its next safe boundary.
            pass

    @staticmethod
    def check_control(root: Path) -> None:
        if (root / "cancel.requested").exists():
            raise RunCancelled("Cancellation requested")
        if (root / "pause.requested").exists():
            raise RunPaused("Pause requested")

    def record_failure(self, run_id: str, error: Exception) -> None:
        self.journal.advance(
            run_id,
            {RunCancelled: "cancelled", RunPaused: "paused"}.get(type(error), "failed"),
            error=redact_output(str(error))[:2000],
            error_type=type(error).__name__,
            provider_attempts=(
                self.model.last_attempts
                if isinstance(self.model, (LocalGateway, RemoteModel))
                else []
            ),
        )

    def execution_metadata(self) -> dict:
        if isinstance(self.sandbox, DockerSandbox):
            return {
                "runner": "docker",
                "image": self.sandbox.image,
                "command": self.sandbox.test_command,
            }
        return {"runner": type(self.sandbox).__name__}

    @staticmethod
    def select_context(original: dict[str, str], goal: str, locations: tuple[str, ...]):
        if sum(len(value.encode()) for value in original.values()) <= 64 * 1024:
            return original
        query = " ".join((goal, *locations))
        ranked = dict.fromkeys(
            [location.rsplit(":", 1)[0] for location in locations]
            + [hit.path for hit in search(original, query)]
            + list(original)
        )
        chosen = {}
        remaining = 64 * 1024
        for path in ranked:
            if path not in original:
                continue
            value = original[path]
            size = len(value.encode())
            if size <= remaining:
                chosen[path] = value
                remaining -= size
        return chosen

    def repair(
        self,
        run_id: str,
        root: Path,
        original: dict[str, str],
        goal: str,
        attempts: int,
        first_attempt: int,
        seen: set[str],
    ) -> tuple[str, bool]:
        journal = self.journal
        try:
            self.check_control(root)
            result = self.sandbox.test(root / "baseline")
            self.check_control(root)
            count = test_count(result.output)
            baseline_outcomes = test_outcomes(result.output)
            if result.returncode != 1 or not count or len(baseline_outcomes) != count:
                journal.advance(
                    run_id,
                    "baseline_rejected",
                    returncode=result.returncode,
                    output=redact_output(result.output),
                )
                raise ValueError(
                    "Expected a failing unittest baseline with at least one test"
                )
            feedback = ""
            for attempt in range(first_attempt, attempts + 1):
                self.check_control(root)
                diagnosis = diagnose(result.output)
                model_context = self.select_context(original, goal, diagnosis.locations)
                journal.advance(
                    run_id,
                    "diagnosing",
                    attempt=attempt,
                    output=redact_output(result.output),
                    test_elapsed_seconds=result.elapsed_seconds,
                    context_paths=list(model_context),
                    **asdict(diagnosis),
                )
                proposal_start = time.monotonic()
                proposal = self.model.propose(
                    goal, model_context, redact_output(result.output + feedback)
                )
                self.check_control(root)
                fingerprint = patch_identity(proposal.edits)
                if fingerprint in seen:
                    raise ValueError("Repeated patch")
                seen.add(fingerprint)
                try:
                    if not proposal.edits.keys() <= model_context.keys():
                        raise ValueError(
                            "Proposal targets files outside the model context"
                        )
                    candidate = apply_proposal(original, proposal.edits)
                except ValueError as error:
                    feedback = "\nPrevious proposal rejected: " + str(error)
                    journal.advance(
                        run_id,
                        "proposal_rejected",
                        attempt=attempt,
                        patch=fingerprint,
                        error=str(error),
                    )
                    continue
                workspace = root / f"attempt-{attempt}-{uuid.uuid4().hex}"
                write_snapshot(workspace, candidate)
                journal.advance(
                    run_id,
                    "verifying",
                    attempt=attempt,
                    patch=fingerprint,
                    plan=redact_output(proposal.plan),
                    hypothesis=redact_output(proposal.hypothesis),
                    model_elapsed_seconds=time.monotonic() - proposal_start,
                    provider_attempts=(
                        self.model.last_attempts
                        if isinstance(self.model, (LocalGateway, RemoteModel))
                        else []
                    ),
                )
                result = self.sandbox.test(workspace)
                self.check_control(root)
                outcomes = test_outcomes(result.output)
                required = {
                    name
                    for name, outcome in baseline_outcomes.items()
                    if outcome in {"ok", "FAIL", "ERROR"}
                }
                if (
                    result.returncode == 0
                    and required
                    and len(outcomes) == test_count(result.output)
                    and all(outcomes.get(name) == "ok" for name in required)
                ):
                    patch = unified_diff(original, candidate)
                    digest = hashlib.sha256(patch.encode()).hexdigest()
                    journal.advance(
                        run_id,
                        "awaiting_approval",
                        attempt=attempt,
                        tests=test_count(result.output),
                        returncode=result.returncode,
                        test_elapsed_seconds=result.elapsed_seconds,
                        outcomes=outcomes,
                        output=redact_output(result.output),
                        patch=patch,
                        digest=digest,
                    )
                    return run_id, True
                journal.advance(
                    run_id,
                    "tested",
                    attempt=attempt,
                    returncode=result.returncode,
                    test_elapsed_seconds=result.elapsed_seconds,
                    output=redact_output(result.output),
                    outcomes=outcomes,
                    patch=fingerprint,
                )
            raise ValueError("Verification did not pass within the retry budget")
        except Exception as error:
            self.record_failure(run_id, error)
            return run_id, False
