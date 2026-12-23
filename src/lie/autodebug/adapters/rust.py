"""Rust language adapter for Auto Debug (adapter implemented; Docker proof pending)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files, read_text_bounded

RUST_SUFFIXES = (".rs",)
_TEST_LINE = re.compile(r"^test\s+(.+?)\s+\.\.\.\s+(ok|FAILED|ignored)(?:\s|$)")
_ASSERTION_MARKERS = (
    "assertion `left == right` failed",
    "assertion `left != right` failed",
    "assertion failed",
    "AssertionError",
    "assert_eq!",
    "assert_ne!",
)
_SYNTAX_MARKERS = (
    "could not compile",
    "error: could not compile",
    "error: failed to",
    "no such file or directory",
)
_SYNTAX_PATTERN = re.compile(r"error\[E\d+\]")


class RustAdapter(Adapter):
    name = "rust"
    display_name = "Rust"
    language = "rust"
    source_suffixes = RUST_SUFFIXES
    default_image = "rust:1.83-slim"
    framework = "cargo test"

    def detect(self, root: Path) -> int:
        files = count_files(root, RUST_SUFFIXES)
        if files == 0:
            return 0
        score = min(files, 12)
        if (root / "Cargo.toml").is_file():
            score += 5
        if (root / "Cargo.lock").is_file():
            score += 1
        return score

    def build_system(self, root: Path) -> str:
        return "cargo" if (root / "Cargo.toml").is_file() else ""

    def _has_dependencies(self, root: Path) -> bool:
        cargo = root / "Cargo.toml"
        if not cargo.is_file():
            return False
        text = read_text_bounded(cargo)
        in_section = False
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("["):
                in_section = line.strip("[] ") in {
                    "dependencies",
                    "dev-dependencies",
                    "build-dependencies",
                }
                continue
            if in_section and "=" in line:
                return True
        return False

    def install_commands(self, root: Path) -> list[str]:
        if not self._has_dependencies(root):
            return []
        if (root / "Cargo.lock").is_file():
            return ["cargo fetch --locked"]
        return ["cargo fetch"]

    def build_commands(self, root: Path) -> list[str]:
        return ["cargo build --offline"]

    def test_commands(self, root: Path) -> list[str]:
        return ["cargo test --offline"]

    def environment(self, root: Path) -> dict[str, str]:
        return {
            "CARGO_HOME": "/tmp/cargo",
            "CARGO_TARGET_DIR": "/tmp/autodebug-target",
        }

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        passed_tests: list[str] = []
        skipped_tests: list[str] = []
        assertion_failed: list[str] = []
        lines = output.splitlines()
        events: list[tuple[int, str, str]] = []
        for index, line in enumerate(lines):
            match = _TEST_LINE.match(line.strip())
            if not match:
                continue
            name, status = match.groups()
            events.append((index, name, status))
            if status == "FAILED" and name not in failed:
                failed.append(name)
            elif status == "ok" and name not in passed_tests:
                passed_tests.append(name)
            elif status == "ignored" and name not in skipped_tests:
                skipped_tests.append(name)

        stdout_blocks: dict[str, str] = {}
        block_re = re.compile(r"^----\s+(.+?)\s+stdout\s+----\s*$")
        current_block: str | None = None
        current_lines: list[str] = []
        for raw in lines:
            stripped = raw.strip()
            header = block_re.match(stripped)
            if header:
                if current_block is not None:
                    stdout_blocks[current_block] = "\n".join(current_lines)
                current_block = header.group(1).strip()
                current_lines = []
                continue
            if current_block is not None:
                if stripped in {"failures:", "error: test failed"} or stripped.startswith("test result:"):
                    stdout_blocks[current_block] = "\n".join(current_lines)
                    current_block = None
                    current_lines = []
                else:
                    current_lines.append(raw)
        if current_block is not None:
            stdout_blocks[current_block] = "\n".join(current_lines)

        for position, (index, name, status) in enumerate(events):
            if status != "FAILED":
                continue
            if name in stdout_blocks:
                segment = stdout_blocks[name]
            else:
                end = events[position + 1][0] if position + 1 < len(events) else len(lines)
                segment_lines: list[str] = []
                for raw in lines[index + 1 : end]:
                    stripped = raw.strip()
                    if stripped.startswith("test result:") or block_re.match(stripped):
                        break
                    segment_lines.append(raw)
                segment = "\n".join(segment_lines)
            if any(marker in segment for marker in _ASSERTION_MARKERS):
                if name not in assertion_failed:
                    assertion_failed.append(name)

        passed_total: int | None = None
        failed_total: int | None = None
        skipped_total: int | None = None
        result_matches = re.findall(
            r"test result:\s*(?:ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;\s*(\d+)\s+ignored",
            output,
        )
        if result_matches:
            passed_total = sum(int(item[0]) for item in result_matches)
            failed_total = sum(int(item[1]) for item in result_matches)
            skipped_total = sum(int(item[2]) for item in result_matches)
        elif passed_tests or failed or skipped_tests:
            passed_total = len(passed_tests)
            failed_total = len(failed)
            skipped_total = len(skipped_tests)

        syntax = any(marker in output for marker in _SYNTAX_MARKERS) or bool(
            _SYNTAX_PATTERN.search(output)
        )
        assertion = bool(assertion_failed) and not syntax
        test_result_lines = [
            line.strip() for line in lines if "test result:" in line
        ]
        error_lines = [
            line.strip() for line in lines if line.strip().startswith("error")
        ]
        summary = (
            clip(" | ".join((test_result_lines + error_lines)[:2]))
            if (test_result_lines or error_lines)
            else ""
        )
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=(),
            passed_count=passed_total,
            failed_count=failed_total,
            error_count=0 if returncode == 0 else None,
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
        if not parts:
            return False
        if any(part in {"tests", "test", "benches"} for part in parts[:-1]):
            return True
        return parts[-1].endswith("_test.rs") or parts[-1].startswith("test_")

    def _crate_name(self, root: Path) -> str:
        cargo = root / "Cargo.toml"
        if cargo.is_file():
            text = read_text_bounded(cargo)
            in_package = False
            for raw in text.splitlines():
                line = raw.strip()
                if line.startswith("["):
                    in_package = line == "[package]"
                    continue
                if in_package:
                    match = re.match(r'name\s*=\s*"([^"]+)"', line)
                    if match:
                        return match.group(1).replace("-", "_")
        return "crate"

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        return f"tests/autodebug_{index}_{slug}.rs"

    def proof_test_hint(self, root: Path, relative: str) -> str:
        crate = self._crate_name(root)
        return (
            f"Write a complete NEW Rust integration test file at `{relative}`. It is compiled as "
            f"its own crate and can use the library's public API with `use {crate}::...;`. Write "
            "`#[test] fn ...() { ... }` using `assert_eq!`, `assert_ne!`, or `assert!` so a wrong "
            "result produces a clear assertion failure. The whole suite runs with "
            "`cargo test --offline`. The test must fail on the current buggy code and pass once "
            "the bug is fixed. Do not modify any existing file."
        )
