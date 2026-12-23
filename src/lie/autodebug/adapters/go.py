"""Go language adapter for Auto Debug (adapter implemented; Docker proof pending)."""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from .base import (
    Adapter,
    RunAnalysis,
    clip,
    count_files,
    first_matching_relative,
    read_text_bounded,
)

GO_SUFFIXES = (".go",)
_TEST_RESULT_LINE = re.compile(r"^\s*---\s+(PASS|FAIL|SKIP):\s+(\S+)")
_ASSERTION_HINTS = (
    "got ",
    "want ",
    "expected",
    "assert",
    "error",
    "Error",
    "fatal",
)
_SYNTAX_MARKERS = (
    "[build failed]",
    "cannot find package",
    "undefined:",
    "syntax error",
    "expected 'package'",
    "no required module provides package",
    "failed to build",
    "setup failed",
    "no Go files",
)


class GoAdapter(Adapter):
    name = "go"
    display_name = "Go"
    language = "go"
    source_suffixes = GO_SUFFIXES
    default_image = "golang:1.23"
    framework = "go test"

    def detect(self, root: Path) -> int:
        files = count_files(root, GO_SUFFIXES)
        if files == 0:
            return 0
        score = min(files, 12)
        if (root / "go.mod").is_file():
            score += 5
        if (root / "go.sum").is_file():
            score += 1
        return score

    def build_system(self, root: Path) -> str:
        if (root / "go.mod").is_file():
            return "go modules"
        return "go toolchain"

    def install_commands(self, root: Path) -> list[str]:
        go_mod = root / "go.mod"
        if not go_mod.is_file():
            return []
        text = read_text_bounded(go_mod)
        if re.search(r"(?m)^\s*require\s*(?:\(|\S)", text):
            return ["go mod download"]
        return []

    def build_commands(self, root: Path) -> list[str]:
        return ["go build ./..."]

    def test_commands(self, root: Path) -> list[str]:
        return ["go test -v ./..."]

    def environment(self, root: Path) -> dict[str, str]:
        return {
            "GOCACHE": "/tmp/go-cache",
            "GOPATH": "/tmp/go",
            "GOTOOLCHAIN": "local",
        }

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        passed_tests: list[str] = []
        skipped_tests: list[str] = []
        assertion_failed: list[str] = []
        lines = output.splitlines()
        positions: list[tuple[int, str, str]] = []
        for index, line in enumerate(lines):
            match = _TEST_RESULT_LINE.match(line)
            if not match:
                continue
            status, name = match.groups()
            positions.append((index, status, name))
            if status == "FAIL" and name not in failed:
                failed.append(name)
            elif status == "PASS" and name not in passed_tests:
                passed_tests.append(name)
            elif status == "SKIP" and name not in skipped_tests:
                skipped_tests.append(name)

        for position, (index, status, name) in enumerate(positions):
            if status != "FAIL":
                continue
            end = positions[position + 1][0] if position + 1 < len(positions) else len(lines)
            segment = "\n".join(lines[index + 1 : end])
            looks_panic = "panic:" in segment and not any(
                hint in segment for hint in _ASSERTION_HINTS
            )
            if segment.strip() and not looks_panic:
                if name not in assertion_failed:
                    assertion_failed.append(name)
            elif not segment.strip():
                # A failure with no diagnostic still came from testing.T failing.
                if name not in assertion_failed:
                    assertion_failed.append(name)

        syntax = any(marker in output for marker in _SYNTAX_MARKERS)
        if syntax:
            assertion_failed = []
        assertion = bool(failed) and bool(assertion_failed) and not syntax
        failed_count = len(failed) if failed else (0 if returncode == 0 else None)
        passed_count = len(passed_tests) if (passed_tests or failed or skipped_tests) else None
        skipped_count = len(skipped_tests) if (passed_tests or failed or skipped_tests) else None
        meaningful = [line.strip() for line in lines if line.strip()]
        summary = clip(meaningful[-1]) if meaningful else ""
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=(),
            passed_count=passed_count,
            failed_count=failed_count,
            error_count=0 if returncode == 0 else None,
            assertion_failure=assertion,
            syntax_or_import_error=syntax,
            summary=summary,
            assertion_failed_tests=tuple(assertion_failed),
            passed_tests=tuple(passed_tests),
            skipped_tests=tuple(skipped_tests),
            skipped_count=skipped_count,
        )

    def is_test_path(self, relative: str) -> bool:
        parts = PurePosixPath(relative).parts
        if not parts:
            return False
        if any(part in {"test", "tests", "testdata"} for part in parts[:-1]):
            return True
        return parts[-1].endswith("_test.go")

    def _first_package(self, root: Path) -> tuple[str, str]:
        candidate = first_matching_relative(root, (".go",))
        if not candidate:
            return ".", "main"
        path = root / candidate
        if path.name.endswith("_test.go"):
            candidate = None
            for directory, folders, names in os.walk(root, followlinks=False):
                folders[:] = sorted(
                    name
                    for name in folders
                    if name.lower() not in {".git", "vendor", "testdata"}
                    and not name.startswith(".")
                )
                match = next(
                    (
                        name
                        for name in sorted(names)
                        if name.endswith(".go")
                        and not name.endswith("_test.go")
                        and not name.startswith(".")
                    ),
                    None,
                )
                if match:
                    candidate = (Path(directory) / match).relative_to(root).as_posix()
                    break
        if not candidate:
            return ".", "main"
        text = read_text_bounded(root / candidate)
        match = re.search(r"(?m)^\s*package\s+([A-Za-z_]\w*)", text)
        package = match.group(1) if match else "main"
        directory = PurePosixPath(candidate).parent
        return directory.as_posix(), package

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        directory, _ = self._first_package(root)
        prefix = "" if directory in {"", "."} else directory + "/"
        return f"{prefix}autodebug_{index}_{slug}_test.go"

    def proof_test_hint(self, root: Path, relative: str) -> str:
        directory, package = self._first_package(root)
        module = ""
        go_mod = root / "go.mod"
        if go_mod.is_file():
            match = re.search(r"(?m)^\s*module\s+(\S+)", read_text_bounded(go_mod))
            if match:
                module = match.group(1)
        import_note = (
            f" The module path is `{module}` and this file is in directory `{directory}`."
            if module
            else ""
        )
        return (
            f"Write a complete NEW Go test file at `{relative}` using `package {package}` "
            f"(same package as the existing files in `{directory}`), so package functions can "
            "be called directly. Write `func TestAutoDebug... (t *testing.T) { ... }` using the "
            "standard `testing` package and `t.Fatalf` for a clear assertion failure. The whole "
            "suite runs with `go test -v ./...`. The test must fail on the current buggy code and "
            f"pass once the bug is fixed. Do not modify any existing file.{import_note}"
        )
