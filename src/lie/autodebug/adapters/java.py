"""Java language adapter for Auto Debug (adapter implemented; Docker proof pending)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files

JAVA_SUFFIXES = (".java",)
_TEST_BASENAME = re.compile(r"^(?:Test.*|.*Tests?|.*IT|.*Spec)\.java$")


class JavaAdapter(Adapter):
    name = "java"
    display_name = "Java"
    language = "java"
    source_suffixes = JAVA_SUFFIXES
    default_image = "maven:3.9-eclipse-temurin-21"
    framework = "Maven / Gradle"

    def detect(self, root: Path) -> int:
        files = count_files(root, JAVA_SUFFIXES)
        if files == 0:
            return 0
        score = min(files, 12)
        for marker, weight in (
            ("pom.xml", 5),
            ("build.gradle", 4),
            ("build.gradle.kts", 4),
            ("gradlew", 3),
        ):
            if (root / marker).is_file():
                score += weight
        return score

    def install_commands(self, root: Path) -> list[str]:
        if (root / "pom.xml").is_file():
            return ["mvn -q -DskipTests dependency:go-offline"]
        if (root / "gradlew").is_file():
            return ["./gradlew --no-daemon dependencies"]
        if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
            return ["gradle --no-daemon dependencies"]
        return []

    def test_commands(self, root: Path) -> list[str]:
        if (root / "gradlew").is_file():
            return ["./gradlew --no-daemon test"]
        if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
            return ["gradle --no-daemon test"]
        return ["mvn -q test"]

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        for match in re.finditer(r"<<< (?:FAILURE|ERROR)!\s*--\s*in\s+([\w.$]+)", output):
            name = match.group(1)
            if name not in failed:
                failed.append(name)
        for match in re.finditer(
            r"\[ERROR\]\s+([\w.$]+)\.(\w+)\s+--\s+Time elapsed", output
        ):
            name = f"{match.group(1)}.{match.group(2)}"
            if name not in failed:
                failed.append(name)
        failed_count: int | None = None
        error_count: int | None = None
        passed_count: int | None = None
        run_matches = re.findall(
            r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+)", output
        )
        if run_matches:
            total, failures, errors = (int(value) for value in run_matches[-1])
            failed_count = failures
            error_count = errors
            passed_count = max(0, total - failures - errors)
        syntax = any(
            marker in output
            for marker in (
                "COMPILATION ERROR",
                "cannot find symbol",
                "package does not exist",
                "Failed to execute goal",
            )
        )
        assertion = any(
            marker in output
            for marker in ("AssertionFailedError", "AssertionError", "expected: <")
        )
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        summary = clip(lines[-1]) if lines else ""
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=(),
            passed_count=passed_count,
            failed_count=failed_count,
            error_count=error_count,
            assertion_failure=assertion,
            syntax_or_import_error=syntax,
            summary=summary,
        )

    def is_test_path(self, relative: str) -> bool:
        parts = PurePosixPath(relative).parts
        if "src/test" in PurePosixPath(relative).as_posix() or (
            len(parts) >= 2 and parts[0] == "src" and parts[1] == "test"
        ):
            return True
        if any(part in {"test", "tests"} for part in parts[:-1]):
            return True
        return bool(_TEST_BASENAME.fullmatch(parts[-1])) if parts else False

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        pascal = "".join(part.capitalize() for part in re.split(r"[^A-Za-z0-9]+", slug) if part)
        return f"src/test/java/AutoDebug{index}{pascal or 'Bug'}Test.java"

    def proof_test_hint(self, root: Path, relative: str) -> str:
        return (
            f"Write a complete NEW JUnit 5 test file at `{relative}` in the default package "
            "(no `package` declaration). Import the class under test with its existing "
            "fully-qualified name shown in the source files, and use "
            "`org.junit.jupiter.api.Test` plus static `org.junit.jupiter.api.Assertions.*` "
            "assertions. Maven Surefire discovers `*Test.java` files and runs the whole suite "
            "with `mvn -q test`. The test must fail on the current buggy code and pass once the "
            "bug is fixed. Do not modify any existing file."
        )
