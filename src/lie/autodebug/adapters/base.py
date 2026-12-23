"""Adapter contract shared by every Auto Debug language adapter."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SKIP_WALK_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "vendor",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    "build",
    "dist",
    "target",
    "out",
    ".next",
    ".nuxt",
    "coverage",
    ".idea",
    ".vs",
    ".gradle",
}


@dataclass(frozen=True)
class RunAnalysis:
    returncode: int
    failed_tests: tuple[str, ...] = ()
    error_tests: tuple[str, ...] = ()
    passed_count: int | None = None
    failed_count: int | None = None
    error_count: int | None = None
    assertion_failure: bool = False
    syntax_or_import_error: bool = False
    summary: str = ""
    assertion_failed_tests: tuple[str, ...] = ()
    passed_tests: tuple[str, ...] = ()
    skipped_tests: tuple[str, ...] = ()
    skipped_count: int | None = None

    @property
    def failed_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.failed_tests, *self.error_tests)))

    def to_dict(self) -> dict[str, object]:
        return {
            "returncode": self.returncode,
            "failed_tests": list(self.failed_tests),
            "error_tests": list(self.error_tests),
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "error_count": self.error_count,
            "assertion_failure": self.assertion_failure,
            "syntax_or_import_error": self.syntax_or_import_error,
            "summary": self.summary,
            "assertion_failed_tests": list(self.assertion_failed_tests),
            "passed_tests": list(self.passed_tests),
            "skipped_tests": list(self.skipped_tests),
            "skipped_count": self.skipped_count,
        }


def clip(text: str, limit: int = 280) -> str:
    cleaned = " ".join(text.split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 3] + "..."


def count_files(
    root: Path, suffixes: tuple[str, ...], *, max_files: int = 400
) -> int:
    count = 0
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(
            name
            for name in folders
            if name not in SKIP_WALK_DIRS and not name.startswith(".")
        )
        for name in names:
            if name.startswith("."):
                continue
            if Path(name).suffix.lower() in suffixes:
                count += 1
                if count >= max_files:
                    return count
    return count


def first_matching_relative(
    root: Path, suffixes: tuple[str, ...], *, exclude_dirs: set[str] | None = None
) -> str | None:
    excluded = exclude_dirs or set()
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(
            name
            for name in folders
            if name not in SKIP_WALK_DIRS
            and name not in excluded
            and not name.startswith(".")
        )
        for name in sorted(names):
            if name.startswith("."):
                continue
            if Path(name).suffix.lower() in suffixes:
                path = Path(directory) / name
                return path.relative_to(root).as_posix()
    return None


def read_text_bounded(path: Path, limit: int = 256 * 1024) -> str:
    try:
        if not path.is_file() or path.is_symlink():
            return ""
        with path.open("rb") as stream:
            raw = stream.read(limit)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


class Adapter(ABC):
    name: str
    display_name: str
    language: str
    source_suffixes: tuple[str, ...]
    default_image: str
    framework: str = ""

    @abstractmethod
    def detect(self, root: Path) -> int:
        """Return a positive confidence score when this adapter applies."""

    @abstractmethod
    def install_commands(self, root: Path) -> list[str]:
        """Return dependency install shell commands (only run with approval)."""

    @abstractmethod
    def test_commands(self, root: Path) -> list[str]:
        """Return test commands that run the whole suite from the repo root."""

    @abstractmethod
    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        """Extract failed tests, assertion status and syntax/import errors."""

    @abstractmethod
    def is_test_path(self, relative: str) -> bool:
        """Return True for test files that Auto Debug must never edit/delete."""

    @abstractmethod
    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        """Return the new proof test file path for a candidate bug."""

    @abstractmethod
    def proof_test_hint(self, root: Path, relative: str) -> str:
        """Return language/framework instructions for writing the new test."""

    def environment(self, root: Path) -> dict[str, str]:
        return {}

    def build_system(self, root: Path) -> str:
        """Return a short name for the detected build system."""
        return ""

    def build_commands(self, root: Path) -> list[str]:
        """Return project build commands run before tests (after install)."""
        return []

    def check_available(self, root: Path) -> str | None:
        """Return a reason when the project has no runnable test command."""
        if not self.test_commands(root):
            return "no test command was detected for this project"
        return None

    def is_source_path(self, relative: str) -> bool:
        suffix = PurePosixPath(relative).suffix.lower()
        return suffix in self.source_suffixes and not self.is_test_path(relative)

    def to_dict(self, root: Path | None = None) -> dict[str, object]:
        build_system = self.build_system(root) if root is not None else ""
        return {
            "name": self.name,
            "display_name": self.display_name,
            "language": self.language,
            "framework": self.framework,
            "build_system": build_system,
            "source_suffixes": list(self.source_suffixes),
            "default_image": self.default_image,
        }
