"""C/C++ language adapter for Auto Debug (adapter implemented; Docker proof pending)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files, read_text_bounded

CPP_SUFFIXES = (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx")
_CPP_SUFFIXES = (".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx")


class CppAdapter(Adapter):
    name = "cpp"
    display_name = "C/C++"
    language = "c/c++"
    source_suffixes = CPP_SUFFIXES
    default_image = "gcc:14"
    framework = "CMake/CTest or Makefile test target"

    def detect(self, root: Path) -> int:
        files = count_files(root, CPP_SUFFIXES)
        if files == 0:
            return 0
        score = min(files, 12)
        if (root / "CMakeLists.txt").is_file():
            score += 4
        if (root / "Makefile").is_file() or (root / "makefile").is_file():
            score += 3
        return score

    def install_commands(self, root: Path) -> list[str]:
        return []

    def test_commands(self, root: Path) -> list[str]:
        if (root / "CMakeLists.txt").is_file():
            return [
                "cmake -S . -B build",
                "cmake --build build",
                "ctest --test-dir build --output-on-failure",
            ]
        makefile = root / "Makefile" if (root / "Makefile").is_file() else root / "makefile"
        if makefile.is_file():
            text = read_text_bounded(makefile)
            if re.search(r"(?m)^test\s*:", text):
                return ["make test"]
            if re.search(r"(?m)^check\s*:", text):
                return ["make check"]
        return ["make test"]

    def environment(self, root: Path) -> dict[str, str]:
        return {"CC": "cc", "CXX": "c++"}

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        patterns = (
            r"\[  FAILED  \]\s+([^\s(]+)",
            r"(?m)^FAIL\s+([^\s:]+)",
            r"(?m)^FAILED[:\s]+([^\s:]+)",
        )
        for pattern in patterns:
            for match in re.finditer(pattern, output):
                name = match.group(1)
                if name not in failed:
                    failed.append(name)
        syntax = any(
            marker in output
            for marker in (
                "error:",
                "undefined reference",
                "fatal error:",
                "No such file or directory",
                "ld returned",
                "collect2: error",
            )
        )
        assertion = any(
            marker in output
            for marker in ("Assertion", "assertion", "FAIL", "failed")
        )
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        summary = ""
        for line in reversed(lines):
            if "error" in line.lower() or "fail" in line.lower() or "assert" in line.lower():
                summary = clip(line)
                break
        if not summary and lines:
            summary = clip(lines[-1])
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=(),
            passed_count=None,
            failed_count=len(failed) if failed else (0 if returncode == 0 else None),
            error_count=0 if returncode == 0 else None,
            assertion_failure=assertion,
            syntax_or_import_error=syntax,
            summary=summary,
        )

    def is_test_path(self, relative: str) -> bool:
        parts = PurePosixPath(relative).parts
        if not parts:
            return False
        if any(part in {"test", "tests", "__tests__"} for part in parts[:-1]):
            return True
        lowered = parts[-1].lower()
        return (
            lowered.startswith("test_")
            or lowered.endswith("_test.c")
            or lowered.endswith("_test.cpp")
            or lowered.endswith("_test.cc")
            or bool(re.search(r"(?:Test|Tests?)\.(?:c|cc|cpp|cxx)$", parts[-1]))
        )

    def _prefer_cpp(self, root: Path) -> bool:
        return count_files(root, _CPP_SUFFIXES) > 0

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        suffix = ".cpp" if self._prefer_cpp(root) else ".c"
        return f"tests/autodebug_{index}_{slug}{suffix}"

    def proof_test_hint(self, root: Path, relative: str) -> str:
        language = "C++" if self._prefer_cpp(root) else "C"
        return (
            f"Write a complete NEW {language} test source file at `{relative}`. For the "
            "Makefile-based fixture the test build compiles every `tests/*.c` (or `.cpp`) file "
            "together with the `src/` sources, so include the public header(s) from `src/...` "
            "and call the public functions directly. Use `assert(...)` or a check that prints "
            "`FAIL <test name>` and exits nonzero on a wrong result. For CMake projects, assume "
            "the project's test target discovers the new test only if that is already configured; "
            "do not edit build or test configuration. The test must compile, fail on the current "
            "buggy code, and pass once the bug is fixed. Do not modify any existing file."
        )
