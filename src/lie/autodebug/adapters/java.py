"""Java language adapter for Auto Debug (adapter implemented; Docker proof pending)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files

JAVA_SUFFIXES = (".java",)
_TEST_BASENAME = re.compile(r"^(?:Test.*|.*Tests?|.*IT|.*Spec)\.java$")
_FAILURE_LINE = re.compile(
    r"^\[ERROR\]\s+([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\.([A-Za-z_$][\w$]*)"
    r"(?::\d+)?\s+(?:--\s+)?Time elapsed:.*<<<\s*(FAILURE|ERROR)!"
)
_SUREFIRE_LINE = re.compile(
    r"^\[ERROR\]\s{1,6}([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\.([A-Za-z_$][\w$]*)"
    r"(?::\d+)?(?:\s+(.*))?$"
)
_ASSERTION_MARKERS = (
    "AssertionFailedError",
    "AssertionError",
    "ComparisonFailure",
    "expected: <",
    "expected:<",
)
_SYNTAX_MARKERS = (
    "COMPILATION ERROR",
    "Compilation failure",
    "cannot find symbol",
    "COMPILATION FAILED",
)
_SYNTAX_PATTERNS = (
    re.compile(r"package\s+\S+\s+does not exist"),
    re.compile(r"Failed to execute goal .*maven-compiler-plugin"),
    re.compile(r"Execution failed for task ['\"]?:compile(?:Java|TestJava|Kotlin)"),
    re.compile(r"error:\s", re.MULTILINE),
)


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

    @staticmethod
    def _exe(root: Path, wrapper: str, fallback: str) -> str:
        return f"./{wrapper}" if (root / wrapper).is_file() else fallback

    def build_system(self, root: Path) -> str:
        if (root / "pom.xml").is_file() or (root / "mvnw").is_file():
            return "Maven"
        if (
            (root / "build.gradle").is_file()
            or (root / "build.gradle.kts").is_file()
            or (root / "gradlew").is_file()
        ):
            return "Gradle"
        return ""

    def install_commands(self, root: Path) -> list[str]:
        if (root / "pom.xml").is_file() or (root / "mvnw").is_file():
            exe = self._exe(root, "mvnw", "mvn")
            return [f"{exe} -q -DskipTests dependency:go-offline"]
        if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file() or (
            root / "gradlew"
        ).is_file():
            exe = self._exe(root, "gradlew", "gradle")
            return [f"{exe} --no-daemon dependencies"]
        return []

    def build_commands(self, root: Path) -> list[str]:
        if (root / "pom.xml").is_file() or (root / "mvnw").is_file():
            exe = self._exe(root, "mvnw", "mvn")
            return [f"{exe} -q -DskipTests test-compile"]
        if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file() or (
            root / "gradlew"
        ).is_file():
            exe = self._exe(root, "gradlew", "gradle")
            return [f"{exe} --no-daemon testClasses"]
        return []

    def test_commands(self, root: Path) -> list[str]:
        if (root / "pom.xml").is_file() or (root / "mvnw").is_file():
            exe = self._exe(root, "mvnw", "mvn")
            return [f"{exe} -q test"]
        if (root / "gradlew").is_file():
            return ["./gradlew --no-daemon test"]
        if (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
            return ["gradle --no-daemon test"]
        return ["mvn -q test"]

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        errors: list[str] = []
        assertion_failed: list[str] = []
        lines = output.splitlines()
        current_failure: str | None = None
        block_has_assertion = False

        def flush() -> None:
            nonlocal current_failure, block_has_assertion
            if current_failure and block_has_assertion and current_failure not in assertion_failed:
                assertion_failed.append(current_failure)
            current_failure = None
            block_has_assertion = False

        failure_positions: list[tuple[int, str, bool, bool]] = []
        for index, line in enumerate(lines):
            line = line.rstrip()
            match = _FAILURE_LINE.match(line)
            if match:
                identifier = f"{match.group(1)}.{match.group(2)}"
                failure_positions.append((index, identifier, match.group(3) == "ERROR", False))
                continue
            surefire = _SUREFIRE_LINE.match(line)
            if surefire:
                identifier = f"{surefire.group(1)}.{surefire.group(2)}"
                tail = surefire.group(3) or ""
                if not tail.lstrip().startswith(
                    ("Tests run:", "Failed to execute goal", "BUILD", "For more information")
                ):
                    failure_positions.append((index, identifier, False, False))
                continue
            # Class-level summary markers (`-- in ExampleTest`) are only used if
            # no method-level record was reported for that class.
            for legacy in re.finditer(r"<<< (FAILURE|ERROR)!\s*--\s*in\s+([\w.$]+)", line):
                failure_positions.append((index, legacy.group(2), legacy.group(1) == "ERROR", True))

        method_classes = {
            ident.rsplit(".", 1)[0]
            for _, ident, _, is_class_summary in failure_positions
            if not is_class_summary and "." in ident
        }
        # Also record error outcomes declared in the final Errors: section.
        in_errors_section = False
        error_section_ids: set[str] = set()
        for line in lines:
            stripped = line.strip()
            if stripped == "[ERROR] Errors:":
                in_errors_section = True
                continue
            if stripped in {"[ERROR] Failures:", "[INFO]"} or stripped.startswith("[INFO] Tests run:"):
                in_errors_section = False
                continue
            if in_errors_section:
                sec = _SUREFIRE_LINE.match(line.rstrip())
                if sec:
                    error_section_ids.add(f"{sec.group(1)}.{sec.group(2)}")

        # Deduplicate positions and order them by line.
        seen_positions: set[tuple[int, str]] = set()
        ordered: list[tuple[int, str, bool]] = []
        for index, identifier, is_error, is_class_summary in sorted(
            failure_positions, key=lambda value: value[0]
        ):
            if is_class_summary and identifier in method_classes:
                continue
            key = (index, identifier)
            if key in seen_positions:
                continue
            seen_positions.add(key)
            ordered.append((index, identifier, is_error or identifier in error_section_ids))

        error_ids = {ident for _, ident, is_error in ordered if is_error}
        for position, (index, identifier, is_error) in enumerate(ordered):
            end = ordered[position + 1][0] if position + 1 < len(ordered) else len(lines)
            segment = "\n".join(lines[index:end])
            if identifier in error_ids:
                if identifier not in errors:
                    errors.append(identifier)
            elif identifier not in failed:
                failed.append(identifier)
            if any(marker in segment for marker in _ASSERTION_MARKERS):
                if identifier not in assertion_failed:
                    assertion_failed.append(identifier)

        skipped_count: int | None = None
        failed_count: int | None = None
        error_count: int | None = None
        passed_count: int | None = None
        run_matches = re.findall(
            r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+)"
            r"(?:,\s*Skipped:\s*(\d+))?",
            output,
        )
        if run_matches:
            total_text, failures_text, errors_text, skipped_text = run_matches[-1]
            total = int(total_text)
            failures = int(failures_text)
            errors_num = int(errors_text)
            skipped = int(skipped_text) if skipped_text else 0
            failed_count = failures
            error_count = errors_num
            skipped_count = skipped
            passed_count = max(0, total - failures - errors_num - skipped)
        elif failed or errors:
            failed_count = len(failed)
            error_count = len(errors)
            skipped_count = 0
            passed_count = 0

        syntax = any(marker in output for marker in _SYNTAX_MARKERS) or any(
            pattern.search(output) for pattern in _SYNTAX_PATTERNS
        )
        assertion = bool(assertion_failed) and not syntax
        meaningful = [line.strip() for line in lines if line.strip()]
        summary = clip(meaningful[-1]) if meaningful else ""
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=tuple(errors),
            passed_count=passed_count,
            failed_count=failed_count,
            error_count=error_count,
            assertion_failure=assertion,
            syntax_or_import_error=syntax,
            summary=summary,
            assertion_failed_tests=tuple(assertion_failed),
            passed_tests=(),
            skipped_tests=(),
            skipped_count=skipped_count,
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
            f"with `{self.test_commands(root)[0]}`. The test must fail on the current buggy code "
            "and pass once the bug is fixed. Do not modify any existing file."
        )
