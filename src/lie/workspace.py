"""Bounded, source-only snapshots for the Python repair workflow."""

import difflib
import os
import stat
from pathlib import Path

MAX_FILE = 64 * 1024
MAX_TOTAL = 512 * 1024
EXCLUDED = {"venv", "node_modules", "build", "dist", "__pycache__", "secrets"}
PYTHON_TYPES = frozenset({".py"})
CODE_TYPES = PYTHON_TYPES | {
    ".pyi",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
}
PRIVATE_NAMES = {"credentials", "secret", "secrets", "passwords", "tokens"}


def read_source(
    root: Path, file_types: frozenset[str] = PYTHON_TYPES
) -> dict[str, str]:
    files = {}
    total = 0
    for directory, folders, names, directory_fd in os.fwalk(
        root, follow_symlinks=False
    ):
        folders[:] = sorted(
            name
            for name in folders
            if not name.startswith(".")
            and name not in EXCLUDED
            and not (Path(directory) / name).is_symlink()
        )
        for name in sorted(names):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if (
                name.startswith(".")
                or path.suffix not in file_types
                or path.stem.lower() in PRIVATE_NAMES
            ):
                continue
            if not stat.S_ISREG(
                os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode
            ):
                continue
            if any(character in relative for character in "\n\r\x00"):
                raise ValueError("Unsupported filename")
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
            )
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Repository changed during snapshot")
                raw = stream.read(MAX_FILE + 1)
            total += len(raw)
            if len(raw) > MAX_FILE or total > MAX_TOTAL or len(files) >= 256:
                raise ValueError("Repository exceeds source snapshot limits")
            files[relative] = raw.decode("utf-8")
    return files


def write_snapshot(root: Path, files: dict[str, str]) -> None:
    root.mkdir(mode=0o700)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        for directory in path.parents:
            if directory == root:
                break
            directory.chmod(0o755)
        path.write_bytes(content.encode("utf-8"))
        path.chmod(0o644)
    # The VM maps bind mounts independently of the sandbox's unprivileged UID.
    root.chmod(0o755)


def apply_proposal(files: dict[str, str], edits: dict[str, str]) -> dict[str, str]:
    if not edits or len(edits) > 12:
        raise ValueError("Expected one to twelve file replacements")
    for name, content in edits.items():
        filename = Path(name).name
        if (
            name not in files
            or filename.startswith("test")
            or filename.endswith("_test.py")
        ):
            raise ValueError("Proposal targets an unauthorized file")
        if {"test", "tests"} & set(Path(name).parts[:-1]):
            raise ValueError("Proposal targets an unauthorized test directory")
        if len(content.encode()) > MAX_FILE:
            raise ValueError("Replacement exceeds file size limit")
    candidate = files | edits
    if candidate == files:
        raise ValueError("Proposal has no changes")
    return candidate


def unified_diff(before: dict[str, str], after: dict[str, str]) -> str:
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for name in sorted(before)
        if before[name] != after[name]
        for line in difflib.unified_diff(
            before[name].splitlines(keepends=True),
            after[name].splitlines(keepends=True),
            "a/" + name,
            "b/" + name,
        )
    )
