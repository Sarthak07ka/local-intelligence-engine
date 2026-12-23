"""C/C++ language adapter for Auto Debug (adapter implemented; Docker proof pending)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files, read_text_bounded

CPP_SUFFIXES = (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx")
_CPP_SUFFIXES = (".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx")
_COMPILE_ERROR = re.compile(
    r"(?m)(?:^|\n)[^\n]*\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx):\d+(?::\d+)?:\s*(?:fatal )?error:"
)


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

    def _makefile(self, root: Path) -> Path | None:
        for name in ("GNUmakefile", "Makefile", "makefile"):
            candidate = root / name
            if candidate.is_file():
                return candidate
        return None

    def build_system(self, root: Path) -> str:
        if (root / "CMakeLists.txt").is_file():
            return "CMake"
        if self._makefile(root) is not None:
            return "Make"
        return ""

    def install_commands(self, root: Path) -> list[str]:
        return []

    def build_commands(self, root: Path) -> list[str]:
        if (root / "CMakeLists.txt").is_file():
            return ["cmake -S . -B build", "cmake --build build"]
        makefile = self._makefile(root)
        if makefile is not None:
            text = read_text_bounded(makefile)
            if re.search(r"(?m)^build\s*:", text):
                return ["make build"]
            if re.search(r"(?m)^all\s*:", text):
                return ["make"]
        return []

    def test_commands(self, root: Path) -> list[str]:
        if (root / "CMakeLists.txt").is_file():
            return ["ctest --test-dir build --output-on-failure"]
        makefile = self._makefile(root)
        if makefile is not None:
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
        passed_tests: list[str] = []
        patterns = (
            r"\[  FAILED  \]\s+(?!\d+\s+tests?\b)([^\s(]+)",
            r"\[       OK \]\s+([^\s(]+)",
            r"(?m)^FAIL\s+([^\s:]+)",
            r"(?m)^FAILED[:\s]+([^\s:]+)",
        )
        for index, pattern in enumerate(patterns):
            for match in re.finditer(pattern, output):
                name = match.group(1)
                target = passed_tests if pattern.startswith(r"\[       OK") else failed
                if name not in target:
                    target.append(name)
        failed = [
            name
            for name in failed
            if not name.lower().startswith("tests") and not name.isdigit()
        ]
        passed_tests = [
            name
            for name in passed_tests
            if not name.lower().startswith("tests") and not name.isdigit()
        ]

        passed_total: int | None = None
        failed_total: int | None = None
        passed_match = re.search(r"\[  PASSED  \]\s+(\d+)\s+tests?", output)
        failed_match = re.search(r"\[  FAILED  \]\s+(\d+)\s+tests?", output)
        ctest_match = re.search(
            r"(\d+)%\s+tests passed,\s+(\d+)\s+tests failed out of\s+(\d+)", output
        )
        if ctest_match:
            total = int(ctest_match.group(3))
            failures_num = int(ctest_match.group(2))
            failed_total = failures_num
            passed_total = max(0, total - failures_num)
        elif passed_match or failed_match:
            passed_total = int(passed_match.group(1)) if passed_match else 0
            failed_total = int(failed_match.group(1)) if failed_match else 0
        elif passed_tests or failed:
            passed_total = len(passed_tests)
            failed_total = len(failed)
        elif returncode == 0:
            passed_total = 0
            failed_total = 0

        syntax = any(
            marker in output
            for marker in (
                "undefined reference",
                "fatal error:",
                "No such file or directory",
                "ld returned",
                "collect2: error",
                "CMake Error",
                "make: ***",
            )
        ) or bool(_COMPILE_ERROR.search(output))
        assertion = any(
            marker in output
            for marker in ("Assertion", "assertion", "FAIL", "failed")
        ) and not syntax
        assertion_failed = tuple(failed) if assertion else ()
        meaningful = [line.strip() for line in output.splitlines() if line.strip()]
        summary = ""
        for line in reversed(meaningful):
            if "error" in line.lower() or "fail" in line.lower() or "assert" in line.lower():
                summary = clip(line)
                break
        if not summary and meaningful:
            summary = clip(meaningful[-1])
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=(),
            passed_count=passed_total,
            failed_count=failed_total,
            error_count=0 if returncode == 0 else None,
            assertion_failure=bool(assertion_failed),
            syntax_or_import_error=syntax,
            summary=summary,
            assertion_failed_tests=assertion_failed,
            passed_tests=tuple(passed_tests),
            skipped_tests=(),
            skipped_count=0 if (passed_total is not None or failed_total is not None) else None,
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
        if (root / "CMakeLists.txt").is_file():
            runner = (
                "The project uses CMake: configure/build commands run first and then "
                "`ctest --test-dir build --output-on-failure`."
            )
        else:
            runner = (
                "The project uses a Makefile test target (`make test`); the new test must be "
                "wired into existing test discovery by the repository itself."
            )
        return (
            f"Write a complete NEW {language} test source file at `{relative}`. Include the "
            "public header(s) from `src/...` and call the public functions directly. Use "
            "`assert(...)` from `<cassert>`/`<assert.h>` or a check that prints `FAIL <test name>` "
            "and exits nonzero on a wrong result. "
            + runner
            + " The test must compile, fail on the current buggy code with an assertion failure, "
            "and pass once the bug is fixed. Do not modify any existing file or build/test "
            "configuration."
        )
