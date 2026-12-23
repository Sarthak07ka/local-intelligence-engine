"""Rust language adapter for Auto Debug (adapter implemented; Docker proof pending)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files, read_text_bounded

RUST_SUFFIXES = (".rs",)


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

    def test_commands(self, root: Path) -> list[str]:
        return ["cargo test --offline"]

    def environment(self, root: Path) -> dict[str, str]:
        return {
            "CARGO_HOME": "/tmp/cargo",
            "CARGO_TARGET_DIR": "/tmp/autodebug-target",
        }

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        for match in re.finditer(r"(?m)^test\s+(.+?)\s+\.\.\.\s+FAILED$", output):
            name = match.group(1).strip()
            if name not in failed:
                failed.append(name)
        passed_count: int | None = None
        failed_count: int | None = None
        result_matches = re.findall(
            r"test result:\s*(?:ok|FAILED)\.\s*(\d+)\s+passed;\s*(\d+)\s+failed;",
            output,
        )
        if result_matches:
            passed = sum(int(item[0]) for item in result_matches)
            failed_num = sum(int(item[1]) for item in result_matches)
            passed_count = passed
            failed_count = failed_num
        syntax = any(
            marker in output
            for marker in (
                "error[E",
                "could not compile",
                "error: could not compile",
                "error: failed to",
                "no such file or directory",
            )
        )
        assertion = any(
            marker in output
            for marker in (
                "assertion `left == right` failed",
                "assertion failed",
                "assertion `left != right` failed",
                "AssertionError",
            )
        )
        test_result_lines = [
            line.strip() for line in output.splitlines() if "test result:" in line
        ]
        error_lines = [
            line.strip() for line in output.splitlines() if line.strip().startswith("error")
        ]
        summary = clip(" | ".join((test_result_lines + error_lines)[:2])) if (test_result_lines or error_lines) else ""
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
