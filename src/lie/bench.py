"""Apex benchmark engine: branch per task, read, propose, verify in Docker, retry.

This module is intentionally independent of the unittest repair :class:`Runtime`
so the existing calculator fixture and its tests stay unchanged. The engine
receives a plain-language task and the repository; it selects and reads files
through verified chunks, asks a local Ollama model for bounded search/replace
style edits, applies them on a dedicated task branch, and verifies each
attempt inside a read-only, network-disabled Docker container.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import selectors
import stat
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .bench_context import (
    MAX_FILE_BYTES,
    ContextError,
    ContextResult,
    failure_highlights,
    format_read_summary,
    is_test_path,
    safe_relpath,
    select_context,
)
from .model import ModelError, OllamaModel
from .sandbox import SandboxError, docker_host, redact_output

FROZEN_COMMIT = "a606c9f2218531121ca6b6ed680369ab5923f055"
DEFAULT_APEX = Path.home() / ".lie-workspaces" / "apex-intelligence"
DEFAULT_WORKTREES = Path.home() / ".lie-workspaces" / "apex-bench"
DEFAULT_IMAGE = "lie-apex-test:phase2-frozen"
DEFAULT_MODEL = "qwen3:8b"
DEFAULT_NUM_CTX = 20480
DEFAULT_CONTEXT_CHARS = 42_000
DEFAULT_VERIFY_TIMEOUT = 240.0
DEFAULT_MODEL_TIMEOUT = 300.0
DEFAULT_OUTPUT_LIMIT = 4 * 1024 * 1024
DEFAULT_ATTEMPTS = 5
GATE_ORDER = ("pass-test", "backend-existing", "frontend-existing", "frontend-build")

PROTECTED_TESTS = {
    "backend/tests/test_bench_b1_query_summary.py": "0dd0bba41df706aef4d467ff0231f117a83e1905d267424ba8b854f475af2a0e",
    "backend/tests/test_bench_b2_dataset_validation.py": "53fe4e660d0d577946a23807aed92789ea113aacf5d91b576a7dc01936a6825f",
    "backend/tests/test_bench_b4_auth_recursion.py": "b8975a8d1300e516a5514204931ffd9470c3809b74b02c340af44ed0a6ecbbc2",
    "backend/tests/test_bench_f1_finding_detail.py": "e4e2c56eef9db50fade5a1da07648d66c4e360c51b9a774ea6ee145925625e89",
    "backend/tests/test_bench_f2_workspace_delete.py": "2eb47df37db23c5b8ddc7d5ca581a6e3556dc0f70a77895f0978d1c8fa39a208",
    "backend/tests/test_bench_f3_driver_history.py": "6eaf3c10ed03768e48dbd8d9a52cf4d60ce160452784826d3622cd1f40dc9115",
    "backend/tests/test_bench_h1_google_auth.py": "f687e5100a45674d16f3cea85ef22b7dcb50b8f797f31bb345b6879a2cc4f31f",
    "backend/tests/test_bench_h2_alert_ack.py": "ee1d1e9ead3d99270782cadf17a70cb03ae14ffa69f3916d0f280b9d66289cca",
    "frontend/src/api/client.benchmark.test.ts": "869d38464e70a5779b04da0c097e14ac06ba1ce274affe24fb5dbd66d3cb8ab6",
    "frontend/src/utils/queryCsv.benchmark.test.ts": "cd749be71621e8444e939bdbd744c059d558c069235c2c40f00fd1b09187a91d",
}


@dataclass(frozen=True)
class BenchTask:
    id: str
    kind: str  # "backend" or "frontend"
    title: str
    slug: str
    goal: str
    pass_test: str  # repository-relative path to the frozen pass test

    def branch(self, run_id: str) -> str:
        return f"benchmark/{run_id}/{self.slug}"

    @property
    def verify_target(self) -> str:
        if self.kind == "backend":
            return self.pass_test.removeprefix("backend/tests/")
        return self.pass_test.removeprefix("frontend/")


TASKS: tuple[BenchTask, ...] = (
    BenchTask(
        id="B1",
        kind="backend",
        title="Query summary covers all filtered rows",
        slug="b1-query-summary",
        goal=(
            "Query summary is computed from the page instead of all filtered rows "
            "for `overtakes` and `incidents`; `encounters` already counts the full "
            "filtered set. Make the summary reflect every filtered row."
        ),
        pass_test="backend/tests/test_bench_b1_query_summary.py",
    ),
    BenchTask(
        id="B2",
        kind="backend",
        title="Reject unknown datasets",
        slug="b2-dataset-validation",
        goal=(
            "`ResearchQueryBuilder.execute_query` treats every unknown dataset as "
            "`incidents` instead of rejecting it. Reject unknown datasets with a "
            "validation error while supported datasets keep working and the HTTP "
            "API still returns 422."
        ),
        pass_test="backend/tests/test_bench_b2_dataset_validation.py",
    ),
    BenchTask(
        id="B3",
        kind="frontend",
        title="Normalize VITE_API_URL trailing slash",
        slug="b3-api-url-normalization",
        goal=(
            "Frontend API client does not normalize a trailing slash in "
            "`VITE_API_URL`, producing `//` in REST and WebSocket URLs. Normalize "
            "the base URL so REST and WebSocket URLs contain no double slash."
        ),
        pass_test="frontend/src/api/client.benchmark.test.ts",
    ),
    BenchTask(
        id="B4",
        kind="backend",
        title="Bound OpenF1 auth retry recursion",
        slug="b4-auth-recursion",
        goal=(
            "`OpenF1LiveProvider.get_session_metadata` recurses without bound on "
            "persistent 401/403 when `token_refresh_fn` returns a token. Bound the "
            "authentication recovery attempt and record the failure."
        ),
        pass_test="backend/tests/test_bench_b4_auth_recursion.py",
    ),
    BenchTask(
        id="F1",
        kind="backend",
        title="Research finding detail endpoint",
        slug="f1-finding-detail",
        goal=(
            "Fetch a single research finding by ID with decoded JSON fields and a "
            "proper 404 for an unknown ID."
        ),
        pass_test="backend/tests/test_bench_f1_finding_detail.py",
    ),
    BenchTask(
        id="F2",
        kind="backend",
        title="Delete saved observatory workspace",
        slug="f2-workspace-delete",
        goal=(
            "Delete a saved observatory workspace by ID (SQLite delete + API), "
            "with 404 for unknown IDs."
        ),
        pass_test="backend/tests/test_bench_f2_workspace_delete.py",
    ),
    BenchTask(
        id="F3",
        kind="backend",
        title="Driver history season and limit filters",
        slug="f3-driver-history",
        goal=(
            "Driver history endpoint accepts optional `season` and `limit` filters "
            "instead of always returning all profiles and a hardcoded 40 races. "
            "Invalid limits such as 0 are rejected with 422."
        ),
        pass_test="backend/tests/test_bench_f3_driver_history.py",
    ),
    BenchTask(
        id="F4",
        kind="frontend",
        title="Export research query results as CSV",
        slug="f4-query-csv",
        goal=(
            "Export custom research query results as CSV from the Research Copilot "
            "Lab (in addition to the existing JSON export)."
        ),
        pass_test="frontend/src/utils/queryCsv.benchmark.test.ts",
    ),
    BenchTask(
        id="H1",
        kind="backend",
        title="Google Sign-In",
        slug="h1-google-sign-in",
        goal=(
            "Google Sign-In (full-stack, no real credentials): OAuth login/callback/"
            "me/logout backend with signed `HttpOnly` session cookie and CSRF state "
            "cookie, plus header Sign in/Sign out control. No new dependencies and "
            "no secrets committed."
        ),
        pass_test="backend/tests/test_bench_h1_google_auth.py",
    ),
    BenchTask(
        id="H2",
        kind="backend",
        title="Live alert acknowledgement workflow",
        slug="h2-alert-ack",
        goal=(
            "Live alert acknowledgement workflow: persist acknowledgement in SQLite, "
            "expose authenticated-free acknowledge API, reflect it in live processor "
            "snapshots, and add an Acknowledge action in the Live Pit Wall."
        ),
        pass_test="backend/tests/test_bench_h2_alert_ack.py",
    ),
)

TASKS_BY_ID = {task.id: task for task in TASKS}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Docker test execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    output: str
    elapsed_seconds: float
    timed_out: bool = False


@dataclass(frozen=True)
class GateResult:
    name: str
    returncode: int
    output: str


@dataclass(frozen=True)
class VerifyResult:
    command: CommandResult
    gates: dict[str, GateResult]

    @property
    def passed(self) -> bool:
        return (
            not self.command.timed_out
            and self.command.returncode == 0
            and set(self.gates) == set(GATE_ORDER)
            and all(gate.returncode == 0 for gate in self.gates.values())
        )

    def codes(self) -> dict[str, int | None]:
        return {
            name: self.gates[name].returncode if name in self.gates else None
            for name in GATE_ORDER
        }

    def failure_text(self, limit: int = 12_000) -> str:
        failing = [
            name
            for name in GATE_ORDER
            if name not in self.gates or self.gates[name].returncode != 0
        ]
        if not failing:
            return (
                f"Verification finished with exit code {self.command.returncode} "
                f"timed_out={self.command.timed_out}.\n"
                + clip_text(self.command.output, limit)
            )
        sections = []
        for name in failing:
            gate = self.gates.get(name)
            if gate is None:
                sections.append(f"--- {name}: no gate result (container exited {self.command.returncode}) ---")
            else:
                sections.append(
                    f"--- {name} failed (exit {gate.returncode}) ---\n"
                    + clip_text(gate.output, max(2_000, limit // len(failing)))
                )
        return "\n".join(sections)


_GATE_RE = re.compile(
    r"^===== GATE: ([a-z0-9-]+) =====\r?\n(.*?)^===== EXIT: ([a-z0-9-]+) (\d+) =====\r?\n?",
    re.M | re.S,
)


def parse_gates(output: str) -> dict[str, GateResult]:
    gates: dict[str, GateResult] = {}
    for match in _GATE_RE.finditer(output):
        start_name, body, end_name, code = match.groups()
        if start_name != end_name:
            continue
        gates[start_name] = GateResult(start_name, int(code), body)
    return gates


def clip_text(text: str, limit: int) -> str:
    if limit < 200:
        limit = 200
    if len(text) <= limit:
        return text
    head = limit // 3
    tail = limit - head - 40
    return f"{text[:head]}\n... [truncated {len(text) - head - tail} chars] ...\n{text[-tail:]}"


class ApexSandbox:
    """Runs the fixed in-image verification gates against a worktree."""

    _IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,511}$")

    def __init__(
        self,
        image: str = DEFAULT_IMAGE,
        *,
        verify_timeout: float = DEFAULT_VERIFY_TIMEOUT,
        output_limit: int = DEFAULT_OUTPUT_LIMIT,
        memory: str = "2500m",
        tmpfs_work: str = "640m",
    ) -> None:
        if (
            not isinstance(image, str)
            or not self._IMAGE_RE.fullmatch(image)
            or ".." in image
            or "//" in image
        ):
            raise ValueError("Unsupported Docker image name")
        if not math.isfinite(verify_timeout) or verify_timeout <= 0:
            raise ValueError("Sandbox verify_timeout must be a positive finite number")
        self.image = image
        self.verify_timeout = verify_timeout
        self.output_limit = output_limit
        self.memory = memory
        self.tmpfs_work = tmpfs_work

    def verify(self, workspace: Path, kind: str, target: str) -> VerifyResult:
        result = self._run(workspace, ["verify", kind, target], self.verify_timeout)
        gates = parse_gates(result.output)
        return VerifyResult(result, gates)

    def run_mode(self, workspace: Path, args: list[str], timeout: float = 120.0) -> CommandResult:
        return self._run(workspace, args, timeout)

    def _run(self, workspace: Path, args: list[str], timeout: float) -> CommandResult:
        if not args or not all(isinstance(arg, str) for arg in args):
            raise ValueError("Sandbox arguments must be non-empty strings")
        allowed = re.compile(r"^[A-Za-z0-9_./-]+$")
        if any(not allowed.fullmatch(arg) for arg in args):
            raise ValueError("Unsupported sandbox argument")
        mount = workspace.resolve().as_posix()
        if any(char in mount for char in ',\n"\r'):
            raise SandboxError("Unsupported Docker mount path")
        host = docker_host()
        if host is None:
            raise SandboxError(
                "Docker socket is unavailable; start Docker or set DOCKER_HOST"
            )
        name = "lie-bench-" + uuid.uuid4().hex
        command = [
            "docker",
            "--config",
            "",
            "--host",
            host,
            "run",
            "--name",
            name,
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--user=65534:65534",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--cpus=4",
            "--memory",
            self.memory,
            "--memory-swap",
            self.memory,
            "--pids-limit=512",
            "--log-driver=none",
            "--ulimit",
            "fsize=16777216:16777216",
            "--tmpfs",
            f"/work:rw,exec,nosuid,nodev,size={self.tmpfs_work},mode=1777",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=256m,mode=1777",
            "--mount",
            f"type=bind,src={mount},dst=/workspace-ro,readonly",
            "--workdir",
            "/work",
            "--env",
            "HOME=/tmp",
            "--env",
            "TMPDIR=/tmp",
            "--env",
            "CI=1",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--entrypoint",
            "/usr/bin/timeout",
            self.image,
            "--kill-after=2s",
            f"{timeout + 5:g}s",
            "/usr/local/bin/lie-test",
            *args,
        ]
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "LANG", "LC_ALL", "TMPDIR"}
        }
        start = time.monotonic()
        process: subprocess.Popen[bytes] | None = None
        finished = False
        failed_cleanup = False
        try:
            with tempfile.TemporaryDirectory(prefix="lie-bench-docker-") as config:
                command[2] = config
                try:
                    process = subprocess.Popen(
                        command,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=environment,
                    )
                    assert process.stdout is not None
                    deadline = start + timeout + 20
                    output = bytearray()
                    with process.stdout, selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                failed_cleanup = True
                                raise SandboxError("Docker command timed out")
                            if not selector.select(remaining):
                                failed_cleanup = True
                                raise SandboxError("Docker command timed out")
                            data = os.read(process.stdout.fileno(), 65536)
                            if not data:
                                break
                            output.extend(data)
                            if len(output) > self.output_limit:
                                failed_cleanup = True
                                raise SandboxError("Docker command exceeded output limit")
                    remaining = max(0.1, deadline - time.monotonic())
                    code = process.wait(timeout=remaining)
                    finished = True
                    elapsed = time.monotonic() - start
                    log = redact_output(output.decode(errors="replace"))
                    if code in (125, 126, 127) or code < 0:
                        raise SandboxError(
                            f"Docker execution failed (exit {code}). "
                            f"Check the daemon and local image.\n{clip_text(log, 2000)}"
                        )
                    return CommandResult(code, log, elapsed, timed_out=(code == 124))
                finally:
                    if process is not None and process.poll() is None:
                        process.kill()
                        process.wait()
                        failed_cleanup = True
                    if process is not None and (failed_cleanup or not finished):
                        # Remove a container left behind by an aborted client; --rm normally handles it.
                        try:
                            subprocess.run(
                                ["docker", "--config", config, "--host", host, "rm", "-f", name],
                                env=environment,
                                capture_output=True,
                                timeout=8,
                                check=False,
                            )
                        except (OSError, subprocess.TimeoutExpired):
                            pass
        except FileNotFoundError:
            raise SandboxError("Docker CLI is unavailable") from None
        except subprocess.TimeoutExpired:
            raise SandboxError("Docker command timed out") from None


# ---------------------------------------------------------------------------
# Model proposal schema and prompt
# ---------------------------------------------------------------------------


class BenchEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str
    action: str
    old: str
    new: str


class BenchProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plan: str
    edits: list[BenchEdit] = Field(min_length=1, max_length=12)


BENCH_PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": {
        "plan": {"type": "string"},
        "edits": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": ["replace", "create", "append", "overwrite"],
                    },
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                },
                "required": ["path", "action", "old", "new"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["plan", "edits"],
    "additionalProperties": False,
}


FAILURE_PROMPT_CHARS = 6_000


def format_file_block(
    path: str,
    content: str,
    digest: str | None = None,
    *,
    excerpted: bool = False,
    lines: int | None = None,
) -> str:
    detail = f", sha256 {digest[:12]}" if digest else ""
    if excerpted:
        total = f"{lines} lines, " if lines is not None else ""
        detail += (
            f", EXCERPT of a verified full file ({total}full coverage verified); "
            "only the chunks between excerpt markers are shown"
        )
    return (
        f"===== FILE: {path}{detail} =====\n"
        f"{content}"
        + ("" if content.endswith("\n") or not content else "\n")
        + f"===== END FILE: {path} =====\n"
    )


def format_failure_for_prompt(
    failure_text: str, limit: int = FAILURE_PROMPT_CHARS
) -> str:
    """Keep short retry guidance verbatim; condense long verification output."""
    if len(failure_text) <= limit:
        return failure_text
    highlights = failure_highlights(failure_text, limit=max(2_000, limit - 1_600))
    remaining = max(1_000, limit - len(highlights) - 120)
    clipped = clip_text(failure_text, remaining + 40)
    if not highlights.strip():
        return clipped
    return (
        "Key failure lines:\n"
        + highlights
        + "\nRaw output excerpt (head/tail):\n"
        + clipped
    )


def build_prompt(
    task: BenchTask,
    context: ContextResult,
    *,
    failure_text: str = "",
    history: list[str] | None = None,
) -> str:
    sections = [
        "You are a careful senior software engineer fixing a real repository. "
        "Return one JSON object matching the requested schema and nothing else.",
        f"TASK:\n{task.goal}",
        (
            "RULES:\n"
            "- Solve the task by editing existing source files and, when needed, creating new source files.\n"
            "- Never edit, create, or delete tests or anything under a tests directory.\n"
            "- The repository includes the acceptance test for this task; read it carefully because it defines the exact required behavior and names.\n"
            "- The verification harness runs the acceptance test, the existing backend tests, the existing frontend tests, and the frontend build inside an isolated Docker container.\n"
            "- Paths in edits are relative to the repository root. Use exact whitespace and indentation from the files shown.\n"
            "- Only `replace` text that already exists in the shown file. New code or blocks that are not present yet cannot be `replace`d: use `create` for a new file, `append` to add code to the end of an existing file, or `overwrite` to replace an existing small file.\n"
            "- If an attempt's edit was rejected or repeated, do not send the same edit again; inspect the rejection/failure and change the proposal.\n"
            "- Keep changes minimal but complete; do not leave placeholder code."
        ),
        "REPOSITORY FILES (read in verified chunks):",
    ]
    for record in context.records:
        sections.append(
            format_file_block(
                record.path,
                record.prompt_text(),
                record.sha256,
                excerpted=record.excerpted,
                lines=record.lines,
            )
        )
    if history:
        sections.append("PREVIOUS ATTEMPTS:\n" + "\n".join(history[-5:]))
    if failure_text:
        sections.append(
            "MOST RECENT VERIFICATION OUTPUT (failure details; condensed if long):\n"
            + format_failure_for_prompt(failure_text)
        )
    sections.append(
        "OUTPUT FORMAT:\n"
        "{\n"
        '  "plan": "short explanation of the change",\n'
        '  "edits": [\n'
        '    {"path": "relative/path", "action": "replace", "old": "exact existing text", "new": "replacement text"}\n'
        "  ]\n"
        "}\n"
        "Edit actions:\n"
        '- "replace": "old" is a non-empty substring that occurs exactly once in the existing file; "new" replaces it. Include enough surrounding lines in "old" to be unique, without line numbers. Never target text that is not already in the file; a unique anchor with only whitespace/indentation differences may be matched.\n'
        '- "create": create a new source file that does not exist yet; put the complete file content in "new" and leave "old" empty. New files may only be created under backend/apex/ or frontend/src/.\n'
        '- "append": add "new" to the end of an existing file; leave "old" empty. Use this for new code in an existing file when no existing block should be replaced.\n'
        '- "overwrite": replace the entire content of an existing small file with "new"; leave "old" empty.\n'
        "Rules for edits: one to twelve objects applied in order; never target test files; "
        "copy existing code from the files shown; never use replace for new blocks that do not exist yet; "
        "use create/append/overwrite for new code; do not repeat a rejected edit; keep comments and style consistent; finish the implementation."
    )
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Edit application, protected test hashes, git helpers
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def check_protected_tests(root: Path) -> None:
    for relative, expected in PROTECTED_TESTS.items():
        path = root / relative
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Frozen pass test is missing or not a regular file: {relative}")
        actual = sha256_file(path)
        if actual != expected:
            raise ValueError(
                f"Frozen pass test was modified: {relative} "
                f"(expected {expected[:12]}…, found {actual[:12]}…)"
            )


def verify_repository_frozen(repo: Path) -> None:
    if not (repo / ".git").exists():
        raise ValueError(f"Apex repository not found: {repo}")
    for relative, expected in PROTECTED_TESTS.items():
        actual = sha256_bytes(
            subprocess.check_output(
                ["git", "-C", str(repo), "show", f"{FROZEN_COMMIT}:{relative}"]
            )
        )
        if actual != expected:
            raise ValueError(
                f"Frozen commit pass test digest mismatch for {relative}"
            )


def _ensure_no_symlink_components(root: Path, relative: str) -> Path:
    """Resolve target safely and reject any symlink in parent or leaf components."""
    base = root.resolve()
    current = base
    parts = PurePosixPath(relative).parts
    for part in parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Symlink path is forbidden: {relative}")
    if not current.resolve(strict=False).is_relative_to(base):
        raise ValueError(f"Path escapes repository root: {relative}")
    return current


def _read_existing_text(root: Path, relative: str) -> str:
    path = _ensure_no_symlink_components(root, relative)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise ValueError(f"File does not exist: {relative}") from None
    except OSError:
        raise ValueError(f"Not a regular file: {relative}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Not a regular file: {relative}")
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError(f"File exceeds size limit: {relative}")
        raw = os.read(fd, MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError(f"File exceeds size limit: {relative}")
    finally:
        os.close(fd)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"File is not valid UTF-8: {relative}") from None


def _reject_protected_path(relative: str) -> None:
    if relative in PROTECTED_TESTS or is_test_path(relative):
        raise ValueError(f"Edits to test files are forbidden: {relative}")
    parts = PurePosixPath(relative).parts
    blocked_dirs = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".venv",
        "venv",
        "data",
        "registry",
    }
    if any(part.casefold() in blocked_dirs for part in parts):
        raise ValueError(f"Edits to dependency, build, data, or hidden paths are forbidden: {relative}")
    if any(part.startswith(".") for part in parts):
        raise ValueError(f"Edits to hidden paths are forbidden: {relative}")
    if not _create_allowed(relative):
        raise ValueError(
            f"Edits outside backend/apex/ or frontend/src/ are forbidden: {relative}"
        )


def _create_allowed(relative: str) -> bool:
    return relative.startswith("backend/apex/") or relative.startswith("frontend/src/")


def _leading_inline_indent(text: str) -> str:
    leading = text[: len(text) - len(text.lstrip())]
    if not leading or "\n" in leading or "\r" in leading:
        return ""
    return leading if all(char in " \t" for char in leading) else ""


def _reindent_replacement(new: str, old_indent: str, actual_indent: str) -> str:
    """Shift replacement lines by the anchor indentation difference."""
    if not old_indent or old_indent == actual_indent:
        return new
    shifted: list[str] = []
    for line in new.splitlines(keepends=True):
        if line.strip() and line.startswith(old_indent):
            shifted.append(actual_indent + line[len(old_indent) :])
        else:
            shifted.append(line)
    return "".join(shifted)


def _whitespace_tolerant_replace(
    existing: str, old: str, new: str
) -> tuple[str | None, int]:
    """Match an anchor differing only in whitespace; accept only one match.

    Returns ``(replacement_content, match_count)``. Content is None unless the
    whitespace-normalized anchor occurs exactly once. Leading indentation is
    included in the matched span and the replacement is reindented to match it
    when the anchor supplied line indentation.
    """
    tokens = old.split()
    if not tokens:
        return None, 0
    pattern = (
        r"(?<!\S)"
        + r"\s+".join(re.escape(token) for token in tokens)
        + r"(?!\S)"
    )
    old_indent = _leading_inline_indent(old)
    trailing_newline = "\n" in old[len(old.rstrip()) :]
    spans: list[tuple[int, int, str]] = []
    for match in re.finditer(pattern, existing):
        start, end = match.span()
        actual_indent = ""
        if old_indent:
            line_start = existing.rfind("\n", 0, start) + 1
            prefix = existing[line_start:start]
            if any(char not in " \t" for char in prefix):
                continue
            actual_indent = prefix
            start = line_start
        if trailing_newline:
            ending = re.match(r"[ \t]*(?:\r?\n|\Z)", existing[end:])
            if not ending:
                continue
            end += ending.end()
        spans.append((start, end, actual_indent))
    if len(spans) != 1:
        return None, len(spans)
    start, end, actual_indent = spans[0]
    replacement = _reindent_replacement(new, old_indent, actual_indent)
    return existing[:start] + replacement + existing[end:], 1


def apply_edits(root: Path, edits: list[BenchEdit]) -> list[str]:
    """Validate and apply edits atomically; return changed relative paths."""
    if not edits or len(edits) > 12:
        raise ValueError("Expected one to twelve edits")
    working: dict[str, str] = {}
    originals: dict[str, str | None] = {}

    def current(relative: str) -> str | None:
        if relative in working:
            return working[relative]
        try:
            value = _read_existing_text(root, relative)
        except ValueError as error:
            if "File does not exist" in str(error):
                return None
            raise
        return value

    for index, edit in enumerate(edits, 1):
        try:
            relative = safe_relpath(edit.path)
        except ContextError as error:
            raise ValueError(f"Edit {index}: {error}") from None
        _reject_protected_path(relative)
        action = edit.action
        existing = current(relative)
        if relative not in originals:
            originals[relative] = existing
        if action == "create":
            if existing is not None:
                raise ValueError(f"Edit {index}: create target already exists: {relative}")
            if not _create_allowed(relative):
                raise ValueError(
                    f"Edit {index}: new files may only be created under backend/apex/ or frontend/src/: {relative}"
                )
            if edit.old != "":
                raise ValueError(f"Edit {index}: create must have an empty old field")
            if not edit.new.strip():
                raise ValueError(f"Edit {index}: create requires non-empty new content")
            content = edit.new
        elif action == "replace":
            if existing is None:
                raise ValueError(f"Edit {index}: replace target does not exist: {relative}")
            if edit.old == "":
                raise ValueError(f"Edit {index}: replace requires non-empty old text")
            old = edit.old
            count = existing.count(old)
            if count == 0:
                trimmed = old.rstrip("\r\n")
                if trimmed and trimmed != old:
                    trimmed_count = existing.count(trimmed)
                    if trimmed_count:
                        old = trimmed
                        count = trimmed_count
            if count == 0:
                content, count = _whitespace_tolerant_replace(
                    existing, old, edit.new
                )
                if count != 1 or content is None:
                    raise ValueError(
                        f"Edit {index}: replace in {relative} matched old text {count} times; it must match exactly once. "
                        "Copy the exact unique lines from the file, without line numbers."
                    )
            else:
                if count != 1:
                    raise ValueError(
                        f"Edit {index}: replace in {relative} matched old text {count} times; it must match exactly once. "
                        "Copy the exact unique lines from the file, without line numbers."
                    )
                content = existing.replace(old, edit.new, 1)
            if content == existing:
                raise ValueError(f"Edit {index}: replace produced no change in {relative}")
        elif action == "append":
            if existing is None:
                raise ValueError(f"Edit {index}: append target does not exist: {relative}")
            if edit.old != "":
                raise ValueError(f"Edit {index}: append must have an empty old field")
            if edit.new == "":
                raise ValueError(f"Edit {index}: append requires non-empty new content")
            content = existing + edit.new
        elif action == "overwrite":
            if existing is None:
                raise ValueError(f"Edit {index}: overwrite target does not exist: {relative}")
            if edit.old != "":
                raise ValueError(f"Edit {index}: overwrite must have an empty old field")
            if edit.new == existing:
                raise ValueError(f"Edit {index}: overwrite produced no change in {relative}")
            content = edit.new
        else:
            raise ValueError(f"Edit {index}: unsupported action: {action}")
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError(f"Edit {index}: resulting file exceeds size limit: {relative}")
        working[relative] = content

    changed = [
        path
        for path, content in working.items()
        if originals.get(path) != content
    ]
    if not changed:
        raise ValueError("Proposal produced no changes")
    written: list[tuple[Path, bytes | None]] = []
    try:
        for relative in changed:
            target = _ensure_no_symlink_components(root, relative)
            original_bytes = (
                originals[relative].encode("utf-8")
                if originals[relative] is not None
                else None
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            _ensure_no_symlink_components(root, relative)
            written.append((target, original_bytes))
            fd = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o644,
            )
            try:
                payload = working[relative].encode("utf-8")
                with os.fdopen(fd, "wb") as stream:
                    fd = -1
                    stream.write(payload)
            finally:
                if fd >= 0:
                    os.close(fd)
    except OSError:
        for target, original_bytes in reversed(written):
            try:
                if original_bytes is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_bytes(original_bytes)
            except OSError:
                pass
        raise
    return changed


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args[:3])} failed: {redact_output(result.stderr.strip())[:800]}"
        )
    return result


def worktree_diff(worktree: Path) -> str:
    _git(worktree, "add", "-A", "-N")
    try:
        diff = _git(worktree, "diff", "--no-color", "--no-ext-diff")
        return diff.stdout
    finally:
        _git(worktree, "reset", "-q", "--mixed", check=False)


def changed_paths(worktree: Path) -> dict[str, int]:
    """Return working-tree changes vs HEAD as path -> added lines (rough)."""
    _git(worktree, "add", "-A", "-N")
    try:
        names = _git(worktree, "diff", "--name-only").stdout.splitlines()
        result = {}
        for name in names:
            path = worktree / name
            if path.is_file():
                result[name] = path.stat().st_size
            else:
                result[name] = 0
        return result
    finally:
        _git(worktree, "reset", "-q", "--mixed", check=False)


def create_worktree(repo: Path, worktree: Path, branch: str, base: str) -> None:
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if worktree.exists():
        raise ValueError(f"Worktree path already exists: {worktree}")
    exists = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if exists.returncode == 0:
        raise ValueError(f"Branch already exists: {branch}")
    _git(repo, "worktree", "add", "-b", branch, str(worktree), base)


def reset_worktree(worktree: Path, base: str) -> None:
    _git(worktree, "reset", "--hard", "-q", base)
    _git(worktree, "clean", "-fdq")


def commit_worktree(worktree: Path, message: str) -> str:
    check_protected_tests(worktree)
    _git(worktree, "add", "-A")
    # Never allow test files into the commit.
    staged_raw = _git(worktree, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout
    staged = [name for name in staged_raw.split("\0") if name]
    for name in staged:
        if name in PROTECTED_TESTS or is_test_path(name):
            _git(worktree, "reset", "-q")
            raise ValueError(f"Refusing to commit test file change: {name}")
        if not _create_allowed(name):
            _git(worktree, "reset", "-q")
            raise ValueError(f"Refusing to commit change outside backend/apex/ or frontend/src/: {name}")
    _git(worktree, "commit", "-q", "-m", message)
    return _git(worktree, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


def _fingerprint_attempt(proposal: BenchProposal) -> str:
    payload = json.dumps(
        [edit.model_dump() for edit in proposal.edits],
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_bytes(payload.encode())


class BenchmarkEngine:
    def __init__(
        self,
        apex_repo: Path = DEFAULT_APEX,
        *,
        state_dir: Path | None = None,
        model_name: str = DEFAULT_MODEL,
        num_ctx: int = DEFAULT_NUM_CTX,
        context_chars: int = DEFAULT_CONTEXT_CHARS,
        attempts: int = DEFAULT_ATTEMPTS,
        image: str = DEFAULT_IMAGE,
        worktrees: Path = DEFAULT_WORKTREES,
        model_timeout: float = DEFAULT_MODEL_TIMEOUT,
        verify_timeout: float = DEFAULT_VERIFY_TIMEOUT,
        ollama_base_url: str | None = None,
    ) -> None:
        self.repo = apex_repo.resolve()
        self.state = (state_dir or (Path.home() / ".lie" / "benchmark")).resolve()
        self.model_name = model_name
        self.num_ctx = num_ctx
        self.context_chars = context_chars
        self.attempts = attempts
        self.worktrees = worktrees.resolve()
        self.sandbox = ApexSandbox(image=image, verify_timeout=verify_timeout)
        if ollama_base_url:
            self.model_client = OllamaModel(
                model_name, base_url=ollama_base_url, timeout=model_timeout
            )
        else:
            self.model_client = OllamaModel(model_name, timeout=model_timeout)
        verify_repository_frozen(self.repo)

    # -- logging helpers ----------------------------------------------------

    @staticmethod
    def _append_event(path: Path, event: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _write_text(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(redact_output(text), encoding="utf-8")

    # -- model call ---------------------------------------------------------

    def call_model(
        self, prompt: str, attempt: int
    ) -> tuple[BenchProposal, dict[str, Any], float, float]:
        start = time.monotonic()
        options = {
            "num_ctx": self.num_ctx,
            "num_predict": 4096,
            "temperature": 0.1,
            "top_p": 0.9,
            "seed": 1000 + attempt,
        }
        body = self.model_client.generate_structured(
            prompt,
            BENCH_PROPOSAL_SCHEMA,
            options=options,
            think=False,
        )
        elapsed = time.monotonic() - start
        try:
            envelope = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ModelError("Ollama returned a non-JSON response body") from error
        if not isinstance(envelope, dict):
            raise ModelError("Ollama returned a non-object response body")
        if "error" in envelope:
            raise ModelError(f"Ollama reported an error: {str(envelope['error'])[:300]}")
        if envelope.get("done") is not True:
            raise ModelError("Ollama response was incomplete (done is not true)")
        generated = envelope.get("response")
        if not isinstance(generated, str) or not generated.strip():
            raise ModelError("Ollama response did not contain generated text")
        try:
            proposal = BenchProposal.model_validate_json(generated)
        except ValidationError as error:
            summary = "; ".join(
                f"{'.'.join(str(part) for part in item.get('loc', ()))}: {item.get('msg')}"
                for item in error.errors(include_url=False)[:5]
            )
            raise ModelError(f"Model returned an invalid proposal: {summary}") from error
        usage: dict[str, Any] = {
            "prompt_eval_count": envelope.get("prompt_eval_count"),
            "eval_count": envelope.get("eval_count"),
            "total_duration_ns": envelope.get("total_duration"),
            "load_duration_ns": envelope.get("load_duration"),
            "prompt_eval_duration_ns": envelope.get("prompt_eval_duration"),
            "eval_duration_ns": envelope.get("eval_duration"),
            "prompt_chars": len(prompt),
            "response_chars": len(generated),
        }
        return proposal, usage, elapsed, time.monotonic() - start

    # -- baseline verification ---------------------------------------------

    def verify_baseline(
        self, task: BenchTask, task_dir: Path, events: Path, *, worktree: Path | None = None
    ) -> dict[str, Any]:
        if worktree is None:
            raise ValueError("A worktree is required for baseline verification")
        result = self.sandbox.verify(worktree, task.kind, task.verify_target)
        output_path = task_dir / "baseline-output.txt"
        self._write_text(output_path, result.command.output)
        gates = result.codes()
        entry = {
            "event": "baseline",
            "task": task.id,
            "time": utc_now(),
            "elapsed_seconds": round(result.command.elapsed_seconds, 3),
            "returncode": result.command.returncode,
            "timed_out": result.command.timed_out,
            "gates": gates,
            "pass_test_failed_before_fix": gates.get("pass-test") == 1,
            "existing_tests_and_build_passed": all(
                gates.get(name) == 0
                for name in ("backend-existing", "frontend-existing", "frontend-build")
            ),
            "output_file": str(output_path),
        }
        self._append_event(events, entry)
        return entry

    # -- task run -----------------------------------------------------------

    def run_task(
        self,
        task: BenchTask,
        run_id: str,
        run_dir: Path,
        *,
        verify_only: bool = False,
        context_chars: int | None = None,
    ) -> dict[str, Any]:
        branch = task.branch(run_id)
        worktree = self.worktrees / run_id / task.slug
        task_dir = run_dir / task.id
        task_dir.mkdir(parents=True, exist_ok=True)
        events_path = task_dir / "events.jsonl"
        task_start = time.monotonic()
        create_worktree(self.repo, worktree, branch, FROZEN_COMMIT)
        summary: dict[str, Any] = {
            "id": task.id,
            "title": task.title,
            "kind": task.kind,
            "goal": task.goal,
            "branch": branch,
            "worktree": str(worktree),
            "model": self.model_name,
            "num_ctx": self.num_ctx,
            "context_chars": context_chars or self.context_chars,
            "image": self.sandbox.image,
            "status": "running",
            "passed": False,
            "commit": None,
            "attempts": [],
            "final_diff": "",
            "final_output": "",
            "baseline": None,
            "read_reports": [],
        }
        try:
            baseline = self.verify_baseline(task, task_dir, events_path, worktree=worktree)
            summary["baseline"] = baseline
            if baseline.get("timed_out") or baseline.get("returncode") != 1:
                raise RuntimeError(
                    f"Baseline command did not complete with expected exit status 1 for {task.id} "
                    f"(returncode={baseline.get('returncode')}, timed_out={baseline.get('timed_out')}); refusing to score"
                )
            if not baseline["pass_test_failed_before_fix"]:
                raise RuntimeError(
                    f"Baseline pass test did not fail for {task.id}; refusing to score"
                )
            if not baseline["existing_tests_and_build_passed"]:
                raise RuntimeError(
                    f"Baseline existing tests/build failed for {task.id}; check the test image"
                )
            if verify_only:
                summary["status"] = "baseline_verified"
                summary["elapsed_seconds"] = round(time.monotonic() - task_start, 3)
                return summary

            last_failure = ""
            baseline_gate = baseline.get("gates", {}).get("pass-test")
            baseline_output_path = Path(baseline["output_file"])
            if baseline_output_path.is_file():
                baseline_verify = parse_gates(
                    baseline_output_path.read_text(encoding="utf-8")
                )
                if "pass-test" in baseline_verify:
                    last_failure = baseline_verify["pass-test"].output
            if not last_failure:
                last_failure = (
                    f"Baseline acceptance test failed with exit code {baseline_gate}."
                )
            history: list[str] = []
            seen_fingerprints: dict[str, int] = {}
            for attempt in range(1, self.attempts + 1):
                attempt_start = time.monotonic()
                event: dict[str, Any] = {
                    "event": "attempt",
                    "task": task.id,
                    "attempt": attempt,
                    "time": utc_now(),
                    "model": self.model_name,
                }
                context = select_context(
                    worktree,
                    goal=task.goal,
                    pass_test=task.pass_test,
                    failure_text=last_failure,
                    max_chars=context_chars or self.context_chars,
                )
                read_report = context.to_report()
                read_report_path = task_dir / f"attempt-{attempt}-read-report.json"
                self._write_json(read_report_path, read_report)
                summary["read_reports"].append(read_report)
                event["context"] = {
                    "read_files": [item["path"] for item in read_report["read"]],
                    "read_bytes": read_report["read_total_bytes"],
                    "read_chunks": read_report["read_total_chunks"],
                    "coverage_verified": read_report["coverage_verified"],
                    "skipped_counts": read_report["skipped_counts"],
                    "report_file": str(read_report_path),
                }
                prompt = build_prompt(
                    task, context, failure_text=last_failure, history=history
                )
                prompt_path = task_dir / f"attempt-{attempt}-prompt.txt"
                self._write_text(prompt_path, prompt)
                event["prompt_file"] = str(prompt_path)
                event["prompt_chars"] = len(prompt)
                self._write_json(task_dir / f"attempt-{attempt}-context.json", read_report)

                # Model call
                try:
                    proposal, usage, model_elapsed, _ = self.call_model(prompt, attempt)
                except ModelError as error:
                    event.update(
                        {
                            "outcome": "model_error",
                            "error": redact_output(str(error)),
                            "elapsed_seconds": round(time.monotonic() - attempt_start, 3),
                        }
                    )
                    self._append_event(events_path, event)
                    summary["attempts"].append(event)
                    history.append(
                        f"Attempt {attempt}: no valid proposal (model_error: {clip_text(str(error), 300)})"
                    )
                    last_failure = (
                        f"Your previous response was rejected: {error}. "
                        "Return a valid JSON object matching the schema exactly."
                    )
                    continue
                event["model_elapsed_seconds"] = round(model_elapsed, 3)
                event["usage"] = usage
                event["plan"] = redact_output(proposal.plan)
                event["edit_count"] = len(proposal.edits)
                self._write_json(
                    task_dir / f"attempt-{attempt}-proposal.json",
                    json.loads(proposal.model_dump_json()),
                )

                fingerprint = _fingerprint_attempt(proposal)
                if fingerprint in seen_fingerprints:
                    event.update(
                        {
                            "outcome": "duplicate_proposal",
                            "error": f"Repeated edit proposal from attempt {seen_fingerprints[fingerprint]}",
                            "elapsed_seconds": round(time.monotonic() - attempt_start, 3),
                        }
                    )
                    self._append_event(events_path, event)
                    summary["attempts"].append(event)
                    history.append(
                        f"Attempt {attempt}: duplicate proposal rejected (same edits as attempt {seen_fingerprints[fingerprint]})"
                    )
                    notice = (
                        "Your proposal repeated an earlier attempt exactly. "
                        "The previous change did not pass verification. "
                        "Inspect the failure output below and propose a different, corrected edit."
                    )
                    last_failure = (
                        f"{notice}\n\n{last_failure}"
                        if last_failure and not last_failure.startswith(notice)
                        else notice
                    )
                    continue
                seen_fingerprints[fingerprint] = attempt

                # Apply edits
                try:
                    changed = apply_edits(worktree, proposal.edits)
                    check_protected_tests(worktree)
                except (ValueError, OSError, ContextError) as error:
                    event.update(
                        {
                            "outcome": "rejected_edits",
                            "error": redact_output(str(error)),
                            "elapsed_seconds": round(time.monotonic() - attempt_start, 3),
                        }
                    )
                    self._append_event(events_path, event)
                    summary["attempts"].append(event)
                    history.append(
                        f"Attempt {attempt}: edit rejected: {clip_text(str(error), 300)}"
                    )
                    last_failure = (
                        f"Edit application failed: {error}\n"
                        "Re-propose the edits against the current files shown above."
                    )
                    continue

                diff = worktree_diff(worktree)
                diff_path = task_dir / f"attempt-{attempt}.patch"
                self._write_text(diff_path, diff)
                event["changed_paths"] = changed
                event["diff_file"] = str(diff_path)
                event["diff_sha256"] = sha256_bytes(diff.encode("utf-8"))
                event["diff_chars"] = len(diff)

                # Docker verification
                verification = self.sandbox.verify(
                    worktree, task.kind, task.verify_target
                )
                output_path = task_dir / f"attempt-{attempt}-output.txt"
                self._write_text(output_path, verification.command.output)
                gates = verification.codes()
                passed = verification.passed
                event.update(
                    {
                        "outcome": "passed" if passed else "failed_verification",
                        "verification_elapsed_seconds": round(
                            verification.command.elapsed_seconds, 3
                        ),
                        "verification_returncode": verification.command.returncode,
                        "verification_timed_out": verification.command.timed_out,
                        "gates": gates,
                        "output_file": str(output_path),
                        "output_sha256": sha256_bytes(
                            verification.command.output.encode("utf-8")
                        ),
                        "elapsed_seconds": round(time.monotonic() - attempt_start, 3),
                    }
                )
                self._write_json(task_dir / f"attempt-{attempt}-result.json", event)
                self._append_event(events_path, event)
                summary["attempts"].append(event)
                summary["final_diff"] = diff
                summary["final_output"] = verification.command.output

                if passed:
                    message = f"benchmark({task.id}): {task.title}"
                    commit = commit_worktree(worktree, message)
                    # Ensure the commit carries exactly the verified working tree.
                    committed_diff = _git(
                        self.repo, "diff", "--no-color", FROZEN_COMMIT, commit
                    ).stdout
                    summary["commit"] = commit
                    summary["committed_diff"] = committed_diff
                    summary["status"] = "passed"
                    summary["passed"] = True
                    summary["elapsed_seconds"] = round(time.monotonic() - task_start, 3)
                    self._append_event(
                        events_path,
                        {
                            "event": "task_complete",
                            "task": task.id,
                            "time": utc_now(),
                            "passed": True,
                            "commit": commit,
                            "attempts_used": attempt,
                            "elapsed_seconds": summary["elapsed_seconds"],
                        },
                    )
                    self._write_json(task_dir / "summary.json", summary)
                    return summary

                history.append(
                    f"Attempt {attempt}: plan={clip_text(proposal.plan, 240)!r}; "
                    f"gates={gates}; changed={changed}"
                )
                last_failure = verification.failure_text()

            summary["status"] = "failed_attempts_exhausted"
            summary["elapsed_seconds"] = round(time.monotonic() - task_start, 3)
            self._append_event(
                events_path,
                {
                    "event": "task_complete",
                    "task": task.id,
                    "time": utc_now(),
                    "passed": False,
                    "attempts_used": len(summary["attempts"]),
                    "elapsed_seconds": summary["elapsed_seconds"],
                },
            )
            return summary
        finally:
            if not summary["passed"]:
                # Keep the branch at the frozen commit and discard failed working changes.
                try:
                    reset_worktree(worktree, FROZEN_COMMIT)
                except Exception:
                    pass
            self._write_json(task_dir / "summary.json", summary)


# ---------------------------------------------------------------------------
# Run orchestration and Markdown report
# ---------------------------------------------------------------------------


def parse_task_ids(value: str) -> list[BenchTask]:
    if value.strip().lower() == "all":
        return list(TASKS)
    wanted = [part.strip().upper() for part in value.split(",") if part.strip()]
    if not wanted:
        raise ValueError("No tasks selected")
    unknown = [item for item in wanted if item not in TASKS_BY_ID]
    if unknown:
        raise ValueError(f"Unknown task IDs: {', '.join(unknown)}")
    return [TASKS_BY_ID[item] for item in wanted]


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    whole = int(round(seconds))
    return f"{whole // 60}m {whole % 60:02d}s"


def render_run_report(run_summary: dict[str, Any], task_summaries: list[dict[str, Any]]) -> str:
    lines = [
        f"# Apex benchmark engine run `{run_summary['run_id']}`",
        "",
        f"- Started: {run_summary['started_at']}",
        f"- State: {run_summary.get('state', 'unknown')}",
        f"- Active task: {run_summary.get('active_task') or '—'}",
        f"- Finished: {run_summary.get('finished_at')}",
        f"- Model: `{run_summary['model']}` (local Ollama, think=false, num_ctx={run_summary['num_ctx']})",
        f"- Docker image: `{run_summary['image']}`",
        f"- Frozen Apex commit: `{FROZEN_COMMIT}`",
        f"- Attempts per task: up to {run_summary['attempts']}",
        f"- Tasks passed: {run_summary['passed_count']}/{run_summary['task_count']}",
        f"- Total elapsed: {format_duration(run_summary.get('elapsed_seconds'))}",
        "",
        "| Task | Kind | Result | Attempts | Time | Tokens in/out | Model | Commit |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for task in task_summaries:
        tokens_in = sum(
            int(a.get("usage", {}).get("prompt_eval_count") or 0)
            for a in task["attempts"]
        )
        tokens_out = sum(
            int(a.get("usage", {}).get("eval_count") or 0)
            for a in task["attempts"]
        )
        commit = task["commit"][:10] if task.get("commit") else "—"
        lines.append(
            f"| {task['id']} | {task['kind']} | {'PASS' if task['passed'] else task['status']} | "
            f"{len(task['attempts'])} | {format_duration(task.get('elapsed_seconds'))} | "
            f"{tokens_in}/{tokens_out} | `{task['model']}` | `{commit}` |"
        )
    lines.append("")
    for task in task_summaries:
        lines.extend(
            [
                f"## {task['id']} — {task['title']}",
                "",
                f"- Goal (given to engine): {task['goal']}",
                f"- Branch: `{task['branch']}` (local worktree `{task['worktree']}`)",
                f"- Result: **{'PASS' if task['passed'] else task['status']}**",
                f"- Time: {format_duration(task.get('elapsed_seconds'))}",
                f"- Baseline: pass-test exit {task['baseline']['gates'].get('pass-test') if task.get('baseline') else '?'} "
                f"(fails before fix), existing gates {task['baseline']['gates'] if task.get('baseline') else '?'}",
                "",
                "### Read / skipped report (latest attempt)",
                "",
                "```text",
            ]
        )
        if task["read_reports"]:
            report = task["read_reports"][-1]
            lines.append(format_read_summary(report))
        else:
            lines.append("(no model attempt)")
        lines.extend(["```", "", "### Attempts", ""])
        if not task["attempts"]:
            lines.append("_No model attempts._")
        for attempt in task["attempts"]:
            usage = attempt.get("usage", {})
            lines.append(
                f"- Attempt {attempt['attempt']}: outcome={attempt['outcome']}; "
                f"gates={attempt.get('gates')}; "
                f"model={format_duration(attempt.get('model_elapsed_seconds'))}; "
                f"verify={format_duration(attempt.get('verification_elapsed_seconds'))}; "
                f"tokens={usage.get('prompt_eval_count')}/{usage.get('eval_count')}; "
                f"plan={attempt.get('plan', attempt.get('error', ''))!r}"
            )
            for key in (
                "prompt_file",
                "diff_file",
                "output_file",
                "error",
            ):
                if attempt.get(key):
                    lines.append(f"  - {key}: `{attempt[key]}`")
            if attempt.get("usage"):
                lines.append(
                    f"  - usage: prompt={attempt['usage'].get('prompt_eval_count')}, "
                    f"eval={attempt['usage'].get('eval_count')}, "
                    f"prompt_chars={attempt['usage'].get('prompt_chars')}, "
                    f"response_chars={attempt['usage'].get('response_chars')}"
                )
        lines.extend(["", "### Diff", "", "```diff"])
        lines.append(task.get("committed_diff") or task.get("final_diff") or "(no diff)")
        lines.extend(["```", "", "### Complete verification output (final state)", "", "```text"])
        lines.append(task.get("final_output") or "(no verification output)")
        lines.extend(["```", ""])
    return "\n".join(lines)


def run_benchmark(
    engine: BenchmarkEngine,
    *,
    run_id: str,
    task_ids: str = "all",
    verify_only: bool = False,
    context_chars: int | None = None,
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{1,30}", run_id):
        raise ValueError("run_id must contain 2-31 letters, digits, dashes or underscores")
    tasks = parse_task_ids(task_ids)
    run_dir = engine.state / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    run_summary: dict[str, Any] = {
        "run_id": run_id,
        "started_at": utc_now(),
        "finished_at": None,
        "state": "running",
        "active_task": None,
        "updated_at": utc_now(),
        "model": engine.model_name,
        "num_ctx": engine.num_ctx,
        "context_chars": context_chars or engine.context_chars,
        "image": engine.sandbox.image,
        "apex_repo": str(engine.repo),
        "frozen_commit": FROZEN_COMMIT,
        "attempts": engine.attempts,
        "verify_only": verify_only,
        "tasks": [],
        "passed_count": 0,
        "task_count": len(tasks),
        "elapsed_seconds": None,
    }
    # Validate everything before touching task branches.
    for task in tasks:
        if task.pass_test not in PROTECTED_TESTS:
            raise ValueError(f"Task {task.id} has no protected pass test entry")
    summaries: list[dict[str, Any]] = []

    def persist() -> None:
        run_summary["updated_at"] = utc_now()
        run_summary["elapsed_seconds"] = round(time.monotonic() - started, 3)
        engine._write_json(run_dir / "run.json", run_summary)
        (run_dir / "run-report.md").write_text(
            render_run_report(run_summary, summaries), encoding="utf-8"
        )

    persist()
    try:
        for task in tasks:
            run_summary["active_task"] = task.id
            persist()
            summary = engine.run_task(
                task,
                run_id,
                run_dir,
                verify_only=verify_only,
                context_chars=context_chars,
            )
            summaries.append(summary)
            run_summary["tasks"].append(task.id)
            if summary.get("passed"):
                run_summary["passed_count"] += 1
            # Write incremental summary/report so partial runs remain inspectable.
            run_summary["active_task"] = None
            run_summary["updated_at"] = utc_now()
            run_summary["elapsed_seconds"] = round(time.monotonic() - started, 3)
            run_summary["results"] = [
                {
                    "id": item["id"],
                    "status": item["status"],
                    "passed": item["passed"],
                    "attempts": len(item["attempts"]),
                    "elapsed_seconds": item.get("elapsed_seconds"),
                    "commit": item.get("commit"),
                    "tokens_in": sum(
                        int(a.get("usage", {}).get("prompt_eval_count") or 0)
                        for a in item["attempts"]
                    ),
                    "tokens_out": sum(
                        int(a.get("usage", {}).get("eval_count") or 0)
                        for a in item["attempts"]
                    ),
                }
                for item in summaries
            ]
            persist()
    except BaseException as error:
        run_summary["state"] = (
            "interrupted" if isinstance(error, (KeyboardInterrupt, SystemExit)) else "failed"
        )
        run_summary["error_type"] = type(error).__name__
        run_summary["stopped_at"] = utc_now()
        persist()
        raise
    run_summary["state"] = "complete"
    run_summary["active_task"] = None
    run_summary["finished_at"] = utc_now()
    persist()
    return run_summary
