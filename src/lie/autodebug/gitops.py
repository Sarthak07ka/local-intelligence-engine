"""Small local Git helpers for Auto Debug's private working copy.

All commits and branches stay inside the private copy under the run directory.
Nothing is ever pushed or merged into the user's original repository. Git
inherits no host configuration, hooks, templates or repository redirects.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from ..sandbox import redact_output

_GIT_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")


def _env() -> dict[str, str]:
    environment = {
        key: os.environ[key] for key in _GIT_ENV_KEYS if key in os.environ
    }
    environment.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_TERMINAL_PROMPT="0",
        GIT_LITERAL_PATHSPECS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    return environment


def git(
    repo: Path, *args: str, check: bool = True, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    command = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.autocrlf=false",
        "-c",
        "commit.gpgsign=false",
        "-C",
        str(repo),
        *args,
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            env=_env(),
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise RuntimeError("Git is unavailable") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0] if args else ''} timed out") from None
    if check and result.returncode != 0:
        detail = redact_output((result.stderr or result.stdout).strip())[:800]
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {detail}")
    return result


def init_repo(repo: Path) -> str:
    git(repo, "init", "-q", "--template=", "-b", "main")
    git(repo, "config", "user.name", "lie auto-debug")
    git(repo, "config", "user.email", "auto-debug@local")
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "config", "core.hooksPath", "/dev/null")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "chore(auto-debug): baseline snapshot")
    return head(repo)


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def current_branch(repo: Path) -> str:
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def switch(repo: Path, branch: str) -> None:
    git(repo, "switch", "-q", branch)


def switch_new_branch(repo: Path, branch: str) -> None:
    existing = git(
        repo,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/heads/{branch}",
        check=False,
    )
    if existing.returncode == 0:
        raise ValueError(f"Branch already exists: {branch}")
    git(repo, "switch", "-q", "-c", branch)


def delete_branch(repo: Path, branch: str) -> None:
    git(repo, "branch", "-D", "-q", branch, check=False)


def merge_ff(repo: Path, branch: str) -> None:
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "--ff-only", "-q", branch)


def reset_clean(repo: Path, ref: str = "HEAD") -> None:
    git(repo, "reset", "--hard", "-q", ref)
    git(repo, "clean", "-fdxq")


def changed_paths(repo: Path) -> list[str]:
    raw = git(repo, "status", "--porcelain=v1", "-z", "-uall").stdout
    tokens = raw.split("\0")
    paths: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token or len(token) < 4:
            continue
        status = token[:2]
        path = token[3:]
        if path:
            paths.append(path)
        if "R" in status or "C" in status:
            index += 1
    return sorted(set(paths))


def commit_allowed(
    repo: Path,
    message: str,
    *,
    allowed: set[str],
    protected_check=None,
) -> str:
    """Stage and commit only allowed paths; verify staged paths stay allowed."""
    if protected_check is not None:
        protected_check()
    changed = changed_paths(repo)
    unexpected = [path for path in changed if path not in allowed]
    if unexpected:
        raise ValueError(
            f"Refusing to commit unexpected paths: {', '.join(unexpected[:5])}"
        )
    if not changed:
        raise ValueError("No changes to commit")
    git(repo, "add", "-A", "--", *changed)
    staged = [
        path
        for path in git(repo, "diff", "--cached", "--name-only", "-z").stdout.split("\0")
        if path
    ]
    unexpected = [path for path in staged if path not in allowed]
    if unexpected:
        git(repo, "reset", "-q")
        raise ValueError(
            f"Refusing to commit unexpected staged paths: {', '.join(unexpected[:5])}"
        )
    if protected_check is not None:
        protected_check()
    git(repo, "commit", "-q", "-m", message)
    return head(repo)


def commit_single(repo: Path, path: str, message: str) -> str:
    git(repo, "add", "--", path)
    staged = [
        item
        for item in git(repo, "diff", "--cached", "--name-only", "-z").stdout.split("\0")
        if item
    ]
    if staged != [path]:
        git(repo, "reset", "-q")
        raise ValueError(f"Unexpected staged paths for proof commit: {staged}")
    git(repo, "commit", "-q", "-m", message)
    return head(repo)


def diff_between(repo: Path, base: str, head_ref: str) -> str:
    return git(repo, "diff", "--no-color", "--no-ext-diff", base, head_ref).stdout
