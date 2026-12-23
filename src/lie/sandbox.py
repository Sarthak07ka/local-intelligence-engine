"""Docker is the only production test executor."""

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

IMAGE = "python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14"
DEFAULT_DOCKER_HOST = "unix:///var/run/docker.sock"


def _docker_context_host(env: dict[str, str] | None = None) -> str | None:
    try:
        probe = subprocess.run(
            [
                "docker",
                "context",
                "inspect",
                "--format",
                "{{.Endpoints.docker.Host}}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    host = probe.stdout.strip()
    if (
        probe.returncode == 0
        and host.startswith("unix://")
        and Path(host.removeprefix("unix://")).is_socket()
    ):
        return host
    return None


def docker_host() -> str | None:
    """Resolve the active local Docker unix socket without trusting host client config.

    Order: explicit unix DOCKER_HOST, the default socket, then the active Docker
    context (for runtimes such as Colima that expose a per-user socket). If a
    custom DOCKER_CONFIG has no usable local context, fall back to the user's
    default Docker configuration.
    """
    configured = os.environ.get("DOCKER_HOST", "")
    if configured.startswith("unix://"):
        return configured if Path(configured.removeprefix("unix://")).is_socket() else None
    if Path(DEFAULT_DOCKER_HOST.removeprefix("unix://")).is_socket():
        return DEFAULT_DOCKER_HOST
    host = _docker_context_host()
    if host:
        return host
    if "DOCKER_CONFIG" in os.environ:
        env = dict(os.environ)
        env.pop("DOCKER_CONFIG", None)
        return _docker_context_host(env)
    return None


@dataclass(frozen=True)
class TestResult:
    returncode: int
    output: str
    elapsed_seconds: float | None = None


class SandboxError(RuntimeError):
    pass


def redact_output(value: str) -> str:
    for key, secret in os.environ.items():
        if len(secret) >= 6 and any(
            marker in key.upper() for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD")
        ):
            value = value.replace(secret, "[redacted]")
    value = re.sub(r"(?i)(bearer\s+)[^\s]+", r"\1[redacted]", value)
    return "".join(
        char if char in "\n\t" or char.isprintable() else "?" for char in value
    )


class DockerSandbox:
    image = IMAGE
    test_command = ("python", "-m", "unittest", "discover", "-v")

    def __init__(self, timeout: float = 45):
        if not math.isfinite(timeout) or not 1 <= timeout <= 120:
            raise ValueError("Sandbox timeout must be between one and 120 seconds")
        self.timeout = timeout

    def test(self, workspace: Path) -> TestResult:
        with tempfile.TemporaryDirectory(prefix="lie-docker-") as config:
            return self.run_tests(workspace, config)

    def run_tests(self, workspace: Path, config: str) -> TestResult:
        mount = workspace.resolve().as_posix()
        if any(char in mount for char in ',\n"\r'):
            raise SandboxError("Unsupported Docker mount path")
        name = "lie-" + uuid.uuid4().hex
        host = docker_host()
        if host is None:
            raise SandboxError(
                "Docker socket is unavailable; start Docker or set DOCKER_HOST"
            )
        client = ["docker", "--config", config, "--host", host]
        command = [
            *client,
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
            "--cpus=1",
            "--memory=384m",
            "--memory-swap=384m",
            "--pids-limit=64",
            "--ulimit",
            "fsize=1048576:1048576",
            "--log-driver=none",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777",
            "--mount",
            f"type=bind,src={mount},dst=/workspace,readonly",
            "--workdir",
            "/workspace",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "HOME=/tmp",
            "--entrypoint",
            "/usr/bin/timeout",
            self.image,
            "--kill-after=2s",
            f"{self.timeout + 2:g}s",
            *self.test_command,
        ]
        start = time.monotonic()
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "LANG", "LC_ALL", "TMPDIR"}
        }
        completed = False
        process: subprocess.Popen[bytes] | None = None
        try:
            with tempfile.TemporaryFile() as output:
                # Bound output written by the host Docker client too.
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=environment,
                )
                assert process.stdout is not None
                deadline = start + self.timeout
                with process.stdout, selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while time.monotonic() < deadline:
                        if not selector.select(max(0, deadline - time.monotonic())):
                            break
                        data = os.read(process.stdout.fileno(), 8192)
                        if not data:
                            remaining = max(0.1, deadline - time.monotonic())
                            code = process.wait(timeout=remaining)
                            output.seek(0)
                            log = redact_output(output.read().decode(errors="replace"))
                            if code == 124:
                                raise SandboxError(
                                    "Docker command timed out in the container"
                                )
                            if code in (125, 126, 127) or code < 0:
                                raise SandboxError(
                                    f"Docker execution failed (exit {code}). Check the daemon and local image."
                                )
                            completed = True
                            return TestResult(code, log, time.monotonic() - start)
                        if output.tell() + len(data) > 64 * 1024:
                            raise SandboxError("Docker command exceeded output limit")
                        output.write(data)
                    raise SandboxError("Docker command timed out")
        except FileNotFoundError:
            raise SandboxError("Docker CLI is unavailable") from None
        except subprocess.TimeoutExpired:
            raise SandboxError("Docker command timed out") from None
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            if process is not None and not completed:
                try:
                    subprocess.run(
                        client + ["rm", "-f", name],
                        env=environment,
                        capture_output=True,
                        timeout=8,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass
