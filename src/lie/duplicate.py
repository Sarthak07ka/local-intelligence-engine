"""Create an independent Git checkout for a development agent."""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

AGENT_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class Duplicate:
    path: str
    branch: str
    base_commit: str
    source_has_local_changes: bool


def _git(directory: Path, *arguments: str) -> str:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(directory), *arguments],
            env=environment,
            capture_output=True,
            text=True,
            timeout=90,
            check=True,
        )
    except subprocess.CalledProcessError:
        raise ValueError(f"Git {arguments[0]} failed in {directory}") from None
    except subprocess.TimeoutExpired:
        raise ValueError(f"Git {arguments[0]} timed out in {directory}") from None
    return result.stdout.strip()


def duplicate_repository(
    repository: Path, destination: Path, agent: str, *, ref: str = "HEAD"
) -> Duplicate:
    if len(agent) > 48 or not AGENT_NAME.fullmatch(agent):
        raise ValueError(
            "Agent name must use lowercase letters, digits, and single hyphens"
        )
    source = repository.resolve(strict=True)
    if Path(_git(source, "rev-parse", "--show-toplevel")).resolve() != source:
        raise ValueError("Select the root of a Git checkout")
    parent = destination.parent.resolve(strict=True)
    if any(path.samefile(source) for path in (parent, *parent.parents)):
        raise ValueError("Choose a destination outside the original repository")
    target = parent / destination.name
    branch = f"agent/{agent}"
    commit = _git(
        source, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"
    )
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit):
        raise ValueError("Git returned an invalid commit ID")
    object_format = _git(source, "rev-parse", "--show-object-format")
    # Optional locks can refresh the source index during status.
    dirty = bool(_git(source, "--no-optional-locks", "status", "--porcelain"))
    try:
        target.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("Destination already exists") from None

    try:
        _git(
            target,
            "init",
            "--template=",
            f"--initial-branch={branch}",
            f"--object-format={object_format}",
        )
        _git(
            target,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--",
            str(source),
            commit,
        )
        _git(target, "switch", "--no-guess", "-C", branch, commit)
    except ValueError as error:
        raise ValueError(f"{error}. Partial duplicate retained at {target}") from None
    return Duplicate(str(target), branch, commit, dirty)
