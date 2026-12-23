"""Inspect local prerequisites without starting services or downloading images."""

import platform
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from .sandbox import IMAGE, docker_host


def inspect_environment() -> dict:
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE fts_probe USING fts5(content)")
            fts5 = True
        except sqlite3.OperationalError:
            fts5 = False

    docker = shutil.which("docker")
    host = docker_host() if docker else None
    local_socket = bool(
        host
        and host.startswith("unix://")
        and Path(host.removeprefix("unix://")).is_socket()
    )
    image = False
    if docker and local_socket:
        try:
            probe = subprocess.run(
                [docker, "--host", host, "image", "inspect", IMAGE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        else:
            image = probe.returncode == 0
    return {
        "architecture": platform.machine(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "fts5": fts5,
        "git_cli": bool(shutil.which("git")),
        "ollama_cli": bool(shutil.which("ollama")),
        "docker_cli": bool(docker),
        "docker_host": host,
        "docker_socket": local_socket,
        "docker_test_image": image,
        "repair_ready": bool(docker and local_socket and image and fts5),
    }
