"""Python language adapter for Auto Debug."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files, read_text_bounded

PY_SUFFIXES = (".py",)
_TEST_BASENAME = re.compile(r"^(?:test_.*|.*_test|conftest)\.py$")
_STATUS_LINE = re.compile(
    r"^(FAILED|ERROR)\s+(?:\[[^\]]+\]\s+)?(\S+)(?:\s+-\s+(.*))?$", re.MULTILINE
)
_PASSED_LINE = re.compile(
    r"^PASSED\s+(?:\[[^\]]+\]\s+)?(\S+)(?:\s+-\s+.*)?$", re.MULTILINE
)
_SKIPPED_LINE = re.compile(r"^SKIPPED\s+(?:\[[^\]]+\]\s+)?(.+)$", re.MULTILINE)
_COLLECT_ERROR = re.compile(r"^ERROR collecting (\S+)", re.MULTILINE)
_ASSERT_LINE = re.compile(r"^E\s+(?:assert\b|AssertionError\b)", re.MULTILINE)
_ASSERTION_TAIL = re.compile(
    r"(?:AssertionError|DID NOT RAISE|^assert\b|\bassert\s+\S)", re.IGNORECASE
)
_SYNTAX_MARKERS = (
    "SyntaxError",
    "IndentationError",
    "ImportError",
    "ModuleNotFoundError",
    "ERROR collecting",
    "ERROR: file or directory not found",
)


class PythonAdapter(Adapter):
    name = "python"
    display_name = "Python"
    language = "python"
    source_suffixes = PY_SUFFIXES
    default_image = "python:3.12-slim"
    framework = "pytest"

    def detect(self, root: Path) -> int:
        files = count_files(root, PY_SUFFIXES)
        if files == 0:
            return 0
        markers = 0
        for marker in (
            "pyproject.toml",
            "requirements.txt",
            "setup.py",
            "setup.cfg",
            "pytest.ini",
            "tox.ini",
            "tests",
        ):
            if (root / marker).exists():
                markers += 1
        return min(files, 12) + markers * 2

    def build_system(self, root: Path) -> str:
        for marker in ("pyproject.toml", "setup.py", "setup.cfg"):
            if (root / marker).is_file():
                return "python packaging + pytest"
        return "pytest"

    def install_commands(self, root: Path) -> list[str]:
        requirements = root / "requirements.txt"
        if requirements.is_file():
            text = read_text_bounded(requirements)
            lines = [
                line.strip()
                for line in text.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            if lines:
                return ["python -m pip install --no-cache-dir -r requirements.txt"]
        pyproject = root / "pyproject.toml"
        if pyproject.is_file():
            text = read_text_bounded(pyproject)
            dependencies = re.search(
                r"(?ms)^\s*dependencies\s*=\s*\[(.*?)\]", text
            )
            if dependencies and dependencies.group(1).strip():
                return ["python -m pip install --no-cache-dir -e ."]
        if (root / "setup.py").is_file() or (root / "setup.cfg").is_file():
            return ["python -m pip install --no-cache-dir -e ."]
        return []

    def test_commands(self, root: Path) -> list[str]:
        # -rA prints one PASSED/FAILED/SKIPPED summary line per test, so the
        # engine can verify that the new proof test itself passed after a fix.
        return ["python -m pytest -q -rA"]

    def environment(self, root: Path) -> dict[str, str]:
        paths = ["."]
        if (root / "src").is_dir():
            paths.append("src")
        return {
            "PYTHONPATH": ":".join(paths),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        errors: list[str] = []
        assertion_failed: list[str] = []
        for kind, name, tail in _STATUS_LINE.findall(output):
            target = failed if kind == "FAILED" else errors
            if name not in target:
                target.append(name)
            if kind == "FAILED" and tail and _ASSERTION_TAIL.search(tail.strip()):
                if name not in assertion_failed:
                    assertion_failed.append(name)
        for name in _COLLECT_ERROR.findall(output):
            if name not in errors:
                errors.append(name)
        passed_tests: list[str] = []
        for name in _PASSED_LINE.findall(output):
            if name not in passed_tests:
                passed_tests.append(name)
        skipped_tests: list[str] = []
        for raw in _SKIPPED_LINE.findall(output):
            content = raw.strip()
            reference = content.split(" - ", 1)[0].strip()
            if ":" in reference:
                reference = reference.split(":", 1)[0].strip()
            if reference and reference not in skipped_tests:
                skipped_tests.append(reference)
        passed = re.search(r"(\d+) passed", output)
        failed_count = re.search(r"(\d+) failed", output)
        error_count = re.search(r"(\d+) error", output)
        skipped_count = re.search(r"(\d+) skipped", output)
        assertion = bool(assertion_failed) or "AssertionError" in output or bool(
            _ASSERT_LINE.search(output)
        )
        syntax = any(marker in output for marker in _SYNTAX_MARKERS)
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        summary = clip(lines[-1]) if lines else ""
        skipped_total: int | None = None
        if skipped_count:
            skipped_total = int(skipped_count.group(1))
        elif passed or failed_count or error_count:
            skipped_total = 0
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=tuple(errors),
            passed_count=int(passed.group(1)) if passed else None,
            failed_count=int(failed_count.group(1)) if failed_count else None,
            error_count=int(error_count.group(1)) if error_count else None,
            assertion_failure=assertion,
            syntax_or_import_error=syntax,
            summary=summary,
            assertion_failed_tests=tuple(assertion_failed),
            passed_tests=tuple(passed_tests),
            skipped_tests=tuple(skipped_tests),
            skipped_count=skipped_total,
        )

    def is_test_path(self, relative: str) -> bool:
        parts = PurePosixPath(relative).parts
        if any(part in {"tests", "test", "__tests__"} for part in parts[:-1]):
            return True
        return bool(_TEST_BASENAME.fullmatch(parts[-1])) if parts else False

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        return f"tests/test_autodebug_{index}_{slug}.py"

    def proof_test_hint(self, root: Path, relative: str) -> str:
        return (
            f"Write a complete NEW pytest test file at `{relative}`. It will be run with "
            "`python -m pytest -q -rA` from the repository root. Import the code under test "
            "with the repository's normal package imports (for example "
            "`from inventory.pricing import apply_discount`). Use plain `assert` statements "
            "or `pytest.raises`. The test must fail on the current buggy code because it "
            "asserts the correct expected behavior, and must pass once the bug is fixed. "
            "Do not modify any existing file."
        )
