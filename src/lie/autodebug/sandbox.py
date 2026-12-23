"""Docker-only execution for Auto Debug.

Code from a repository is only ever executed inside a local Docker container.
The working copy is bind-mounted read-only, copied into a writable tmpfs, and
run as an unprivileged user with no network unless the user explicitly approved
dependency installation. Images are never pulled (``--pull=never``).
"""

from __future__ import annotations

import math
import os
import re
import selectors
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..sandbox import docker_host, redact_output
from .adapters.base import Adapter
from .project_config import (
    ProjectConfigError,
    is_protected_env_name,
    validate_image_name,
)

DEFAULT_TEST_TIMEOUT = 120.0
DEFAULT_OUTPUT_LIMIT = 4 * 1024 * 1024
DOCKER_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_ENV_VALUE_CHARS = 4000
DAEMON_ERROR_MARKERS = (
    "Cannot connect to the Docker daemon",
    "Is the docker daemon running",
    "error during connect",
    "permission denied while trying to connect",
)
IMAGE_MISSING_MARKERS = (
    "No such image",
    "Unable to find image",
    "pull access denied",
    "manifest unknown",
    "repository does not exist",
)


class SandboxError(RuntimeError):
    """Docker execution could not be completed."""


class SandboxUnavailable(SandboxError):
    """Docker, the image, or a required toolchain is not available locally."""


@dataclass(frozen=True)
class SandboxResult:
    returncode: int
    output: str
    elapsed_seconds: float
    timed_out: bool
    commands: tuple[str, ...]
    image: str
    install_ran: bool = False


class AutoDebugSandbox:
    def __init__(
        self,
        image: str,
        *,
        timeout: float = DEFAULT_TEST_TIMEOUT,
        output_limit: int = DEFAULT_OUTPUT_LIMIT,
        allow_install: bool = False,
        memory: str = "1500m",
        work_tmpfs: str = "512m",
        tmp_tmpfs: str = "256m",
        cpus: str = "2",
        pids_limit: int = 256,
    ) -> None:
        try:
            self.image = validate_image_name(image)
        except ProjectConfigError as error:
            raise ValueError("Unsupported Docker image name") from error
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Sandbox timeout must be positive and finite")
        self.timeout = float(timeout)
        self.output_limit = output_limit
        self.allow_install = allow_install
        self.memory = memory
        self.work_tmpfs = work_tmpfs
        self.tmp_tmpfs = tmp_tmpfs
        self.cpus = cpus
        self.pids_limit = pids_limit

    def run_tests(
        self, workspace: Path, adapter: Adapter, root: Path | None = None
    ) -> SandboxResult:
        """Run the adapter's install (only if approved) and full test commands."""
        if root is None:
            root = workspace
        test_commands = adapter.test_commands(root)
        if not test_commands:
            raise SandboxError(f"{adapter.display_name} adapter produced no test command")
        install_commands = adapter.install_commands(root)
        build_commands = adapter.build_commands(root)
        install_ran = bool(self.allow_install and install_commands)
        commands = (
            (install_commands if install_ran else [])
            + build_commands
            + test_commands
        )
        environment = adapter.environment(root)
        return self._run(workspace, commands, environment, install_ran=install_ran)

    @staticmethod
    def _container_environment(environment: dict[str, str]) -> dict[str, str]:
        base_env = {
            "HOME": "/tmp",
            "TMPDIR": "/tmp",
            "PATH": DOCKER_PATH,
            "CI": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "TERM": "dumb",
        }
        for key, value in environment.items():
            if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key):
                raise SandboxError(f"Unsupported environment variable name: {key!r}")
            if is_protected_env_name(key):
                raise SandboxError(f"Protected environment variable override rejected: {key}")
            if not isinstance(value, str) or len(value) > MAX_ENV_VALUE_CHARS:
                raise SandboxError(f"Unsupported environment value for {key}")
            if any(char in value for char in ("\x00", "\n", "\r")):
                raise SandboxError(f"Unsupported environment value for {key}")
            base_env[key] = value
        base_env["PYTHONDONTWRITEBYTECODE"] = "1"
        return base_env

    def _run(
        self,
        workspace: Path,
        commands: list[str],
        environment: dict[str, str],
        *,
        install_ran: bool,
    ) -> SandboxResult:
        mount = workspace.resolve().as_posix()
        if any(char in mount for char in ',\n"\r'):
            raise SandboxError("Unsupported Docker mount path")
        host = docker_host()
        if host is None:
            raise SandboxUnavailable(
                "Docker socket is unavailable; start Docker or set DOCKER_HOST"
            )
        script_lines = [
            "set -e",
            "cp -R /workspace-ro/. /work/",
            "find /work -mindepth 1 -exec chmod u+rwX {} +",
            "cd /work",
            *commands,
        ]
        script = "\n".join(script_lines)
        name = "lie-autodebug-" + uuid.uuid4().hex
        base_env = self._container_environment(environment)
        network = "bridge" if install_ran else "none"
        host_environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "LANG", "LC_ALL", "TMPDIR"}
        }
        docker_command = [
            "docker",
            "--host",
            host,
            "run",
            "--name",
            name,
            "--rm",
            "--pull=never",
            f"--network={network}",
            "--read-only",
            "--user=65534:65534",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--cpus={self.cpus}",
            "--memory",
            self.memory,
            "--memory-swap",
            self.memory,
            f"--pids-limit={self.pids_limit}",
            "--log-driver=none",
            "--ulimit",
            "fsize=16777216:16777216",
            "--tmpfs",
            f"/work:rw,exec,nosuid,nodev,size={self.work_tmpfs},mode=1777",
            "--tmpfs",
            f"/tmp:rw,exec,nosuid,nodev,size={self.tmp_tmpfs},mode=1777",
            "--mount",
            f"type=bind,src={mount},dst=/workspace-ro,readonly",
            "--workdir",
            "/work",
        ]
        for key in sorted(base_env):
            docker_command.extend(["--env", f"{key}={base_env[key]}"])
        docker_command.extend(
            [
                "--entrypoint",
                "/usr/bin/timeout",
                self.image,
                "--kill-after=2s",
                f"{self.timeout:g}s",
                "/bin/sh",
                "-c",
                script,
            ]
        )
        start = time.monotonic()
        process: subprocess.Popen[bytes] | None = None
        finished = False
        failed_cleanup = False
        with tempfile.TemporaryDirectory(prefix="lie-autodebug-docker-") as config:
            docker_command[1:1] = ["--config", config]
            self._preflight_image(host, config, host_environment)
            try:
                process = subprocess.Popen(
                    docker_command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=host_environment,
                )
                assert process.stdout is not None
                deadline = start + self.timeout + 20
                output = bytearray()
                with process.stdout, selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            failed_cleanup = True
                            raise SandboxError(
                                "Docker command timed out on the host"
                                + self._partial(output)
                            )
                        if not selector.select(remaining):
                            failed_cleanup = True
                            raise SandboxError(
                                "Docker command timed out on the host"
                                + self._partial(output)
                            )
                        data = os.read(process.stdout.fileno(), 65536)
                        if not data:
                            break
                        output.extend(data)
                        if len(output) > self.output_limit:
                            failed_cleanup = True
                            raise SandboxError(
                                "Docker command exceeded output limit"
                                + self._partial(output)
                            )
                remaining = max(0.1, deadline - time.monotonic())
                code = process.wait(timeout=remaining)
                elapsed = time.monotonic() - start
                log = redact_output(output.decode("utf-8", errors="replace"))
                if code == 125:
                    raise SandboxUnavailable(
                        "Docker could not start the container. Check the daemon "
                        "and local image. " + log.strip()[-1200:]
                    )
                if code in (126, 127):
                    raise SandboxUnavailable(
                        f"Container command could not start (exit {code}). "
                        "The local image may be missing a required toolchain. "
                        + log.strip()[-1200:]
                    )
                if code < 0:
                    raise SandboxError(
                        f"Docker execution failed (exit {code}). Check the daemon and local image. "
                        + log.strip()[-1200:]
                    )
                finished = True
                timed_out = code == 124 or (code == 137 and elapsed >= self.timeout)
                return SandboxResult(
                    returncode=code,
                    output=log,
                    elapsed_seconds=elapsed,
                    timed_out=timed_out,
                    commands=tuple(commands),
                    image=self.image,
                    install_ran=install_ran,
                )
            except FileNotFoundError:
                raise SandboxUnavailable("Docker CLI is unavailable") from None
            except subprocess.TimeoutExpired:
                failed_cleanup = True
                raise SandboxError("Docker command timed out on the host") from None
            finally:
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait()
                    failed_cleanup = True
                if process is not None and (failed_cleanup or not finished):
                    try:
                        subprocess.run(
                            [
                                "docker",
                                "--config",
                                config,
                                "--host",
                                host,
                                "rm",
                                "-f",
                                name,
                            ],
                            env=host_environment,
                            capture_output=True,
                            timeout=8,
                            check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        pass

    @staticmethod
    def _partial(output: bytearray, limit: int = 1600) -> str:
        if not output:
            return ""
        text = redact_output(bytes(output[-limit * 4 :]).decode("utf-8", errors="replace"))
        return f" (tail: {text[-limit:]})"

    def _preflight_image(
        self, host: str, config: str, host_environment: dict[str, str]
    ) -> None:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "--config",
                    config,
                    "--host",
                    host,
                    "image",
                    "inspect",
                    "--format",
                    "{{.Id}}",
                    self.image,
                ],
                env=host_environment,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except FileNotFoundError:
            raise SandboxUnavailable("Docker CLI is unavailable") from None
        except subprocess.TimeoutExpired:
            raise SandboxUnavailable("Docker daemon did not respond") from None
        if result.returncode == 0:
            return
        detail = redact_output((result.stderr or result.stdout).strip())[:1200]
        if any(marker in detail for marker in DAEMON_ERROR_MARKERS):
            raise SandboxUnavailable(
                "Docker daemon is unavailable. Check Docker and the local socket. "
                + detail
            )
        if any(marker in detail for marker in IMAGE_MISSING_MARKERS) or "image" in detail.lower():
            raise SandboxUnavailable(
                f"Docker image '{self.image}' is not available locally. "
                "Downloading images requires your approval."
            )
        raise SandboxUnavailable(
            f"Docker image '{self.image}' could not be inspected locally. " + detail
        )

    def describe(self) -> dict[str, object]:
        return {
            "image": self.image,
            "timeout_seconds": self.timeout,
            "allow_install": self.allow_install,
            "runner": "docker",
            "network": "bridge (install approved)" if self.allow_install else "none",
        }
