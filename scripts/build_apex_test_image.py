#!/usr/bin/env python3
"""Build the local Docker test image for the frozen Apex benchmark commit.

The build context is staged from the frozen Apex commit (requirements.txt,
frontend/package.json, frontend/package-lock.json) plus docker/apex-test.
The image installs Apex's Python requirements, Node/npm from Debian, and a
Linux node_modules tree so backend pytest, frontend vitest and the frontend
build can all run inside Docker with no network and without host installs.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKER_DIR = ROOT / "docker" / "apex-test"
BASE_IMAGE = (
    "python:3.12-slim@sha256:"
    "d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14"
)
FROZEN_COMMIT = "a606c9f2218531121ca6b6ed680369ab5923f055"
DEFAULT_IMAGE = "lie-apex-test:phase2-frozen"
DEFAULT_APEX = Path.home() / ".lie-workspaces" / "apex-intelligence"


def git_show(repo: Path, revision: str, path: str) -> bytes:
    return subprocess.check_output(
        ["git", "-C", str(repo), "show", f"{revision}:{path}"]
    )


def docker_host() -> str | None:
    """Resolve a local unix Docker socket without trusting remote endpoints."""
    import os

    configured = os.environ.get("DOCKER_HOST", "")
    if configured.startswith("unix://"):
        return configured
    default = "/var/run/docker.sock"
    if Path(default).is_socket():
        return "unix://" + default
    attempts = [None]
    if "DOCKER_CONFIG" in os.environ:
        stripped = dict(os.environ)
        stripped.pop("DOCKER_CONFIG", None)
        attempts.append(stripped)
    for env in attempts:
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
                timeout=8,
                check=False,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        host = probe.stdout.strip()
        if (
            probe.returncode == 0
            and host.startswith("unix://")
            and Path(host[7:]).is_socket()
        ):
            return host
    return None


def stage_context(apex: Path, revision: str) -> Path:
    context = Path(tempfile.mkdtemp(prefix="lie-apex-image-"))
    (context / "requirements.txt").write_bytes(
        git_show(apex, revision, "backend/requirements.txt")
    )
    (context / "package.json").write_bytes(
        git_show(apex, revision, "frontend/package.json")
    )
    (context / "package-lock.json").write_bytes(
        git_show(apex, revision, "frontend/package-lock.json")
    )
    shutil.copy2(DOCKER_DIR / "Dockerfile", context / "Dockerfile")
    shutil.copy2(DOCKER_DIR / "lie-test", context / "lie-test")
    return context


def build_image(apex: Path, revision: str, tag: str) -> None:
    host = docker_host()
    if host is None:
        raise SystemExit("No local Docker unix socket is available")
    context = stage_context(apex, revision)
    try:
        command = [
            "docker",
            "--host",
            host,
            "build",
            "--pull=false",
            "--build-arg",
            f"BASE_IMAGE={BASE_IMAGE}",
            "-t",
            tag,
            "-f",
            str(context / "Dockerfile"),
            str(context),
        ]
        print("+ " + " ".join(command), flush=True)
        subprocess.run(command, check=True)
    finally:
        shutil.rmtree(context, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apex", type=Path, default=DEFAULT_APEX)
    parser.add_argument("--revision", default=FROZEN_COMMIT)
    parser.add_argument("--tag", default=DEFAULT_IMAGE)
    args = parser.parse_args()
    build_image(args.apex, args.revision, args.tag)


if __name__ == "__main__":
    main()
