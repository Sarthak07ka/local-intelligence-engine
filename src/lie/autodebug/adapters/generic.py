"""Generic project adapter for Auto Debug.

Used when no built-in language adapter matches, or when a project explicitly
selects the generic adapter. It detects common build systems and project test
commands from files such as Makefile, CMakeLists.txt, Rakefile, mix.exs,
Package.swift, build.zig, Cargo-free projects, composer.json, justfile and
simple test scripts. If no local image/toolchain is available or no test
command can be found, the run is labeled ``untested`` rather than treated as a
failed bug hunt.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePosixPath

from .base import (
    SKIP_WALK_DIRS,
    Adapter,
    RunAnalysis,
    clip,
    read_text_bounded,
)

BUILTIN_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".java",
    ".go",
    ".rs",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
    ".hpp",
    ".hh",
    ".hxx",
}
COMMON_SOURCE_SUFFIXES = (
    ".rb",
    ".rake",
    ".php",
    ".pl",
    ".pm",
    ".t",
    ".lua",
    ".swift",
    ".kt",
    ".kts",
    ".scala",
    ".sc",
    ".cs",
    ".fs",
    ".fsx",
    ".vb",
    ".dart",
    ".ex",
    ".exs",
    ".erl",
    ".hrl",
    ".clj",
    ".cljs",
    ".cljc",
    ".hs",
    ".ml",
    ".mli",
    ".r",
    ".jl",
    ".nim",
    ".zig",
    ".v",
    ".sv",
    ".m",
    ".mm",
    ".asm",
    ".s",
    ".sql",
    ".sh",
    ".bash",
    ".zsh",
    ".ps1",
    ".vue",
    ".svelte",
    ".astro",
    ".sol",
    ".tf",
    ".nix",
    ".groovy",
)
METADATA_SUFFIXES = {
    ".md",
    ".markdown",
    ".rst",
    ".adoc",
    ".txt",
    ".json",
    ".jsonc",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".sass",
    ".less",
    ".csv",
    ".tsv",
    ".lock",
    ".log",
    ".ini",
    ".cfg",
    ".conf",
    ".properties",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
}
MARKERS = {
    "CMakeLists.txt": 5,
    "meson.build": 5,
    "Makefile": 5,
    "makefile": 5,
    "GNUmakefile": 5,
    "Rakefile": 5,
    "Gemfile": 2,
    "mix.exs": 5,
    "Package.swift": 5,
    "build.zig": 5,
    "dune-project": 5,
    "build.sbt": 5,
    "composer.json": 4,
    "phpunit.xml": 4,
    "phpunit.xml.dist": 4,
    "Makefile.PL": 4,
    "justfile": 4,
    "Justfile": 4,
    "WORKSPACE": 4,
    "WORKSPACE.bazel": 4,
    "MODULE.bazel": 4,
    "BUILD": 2,
    "BUILD.bazel": 4,
    "Dockerfile": 1,
}
TEST_SCRIPT_CANDIDATES = (
    "scripts/test.sh",
    "test.sh",
    "run_tests.sh",
    "scripts/run_tests.sh",
    "tests/run.sh",
    "scripts/test",
    "test",
)
BUILD_SCRIPT_CANDIDATES = (
    "scripts/build.sh",
    "build.sh",
    "scripts/build",
    "build",
)
NOT_FOUND_RE = re.compile(r"(?m)(?:^|:\s)(?:[\w./-]+:\s*)?(?:command )?not found$")
_ASSERTION_RE = re.compile(
    r"(?im)"
    r"\b(?:assertionerror|assertionfailederror|assertion\s+failed|err_assertion|comparisonfailure|expectationnotmeterror)\b"
    r"|\bassert(?:ion)?(?:_eq|_ne|_true|_false|_equal|_raises)?!\("
    r"|\bexpected:\s*<|\bexpected\s+.*?\s+to\s+(?:be|equal|match|throw|contain)\b"
    r"|^\s*(?:expected|actual):(?:\s|$)"
    r"|^\s*assert\s+.+$"
)
_SYNTAX_PATTERNS = (
    re.compile(r"(?im)^(?:SyntaxError|LoadError|Gem::LoadError)\b"),
    re.compile(r"(?im)^(?:cannot load such file|compilation error|compilation failed|compilation terminated)"),
    re.compile(r"(?im)^[^\n]*(?:\:\d+(?::\d+)?:\s*(?:fatal )?error:|undefined reference to\b|error ts\d+:|error\[e\d+\])"),
    re.compile(r"(?im)^(?:cmake error|build failure|build failed|failed to build|cannot find package)\b"),
    re.compile(r"(?im)^(?:sh|bash|zsh|make|env):\s*[^\n]*(?:command not found|no such file or directory)"),
    re.compile(r"(?im)^fatal:\s+(?!.*assertion)"),
)
_TEST_ID_TOKEN_RE = re.compile(r"(?:^test|^Test|::|[.#/()_])")
_TEST_FILE_RE = re.compile(
    r"^(?:"
    r"(?:test|tests|spec|specs|spec_helper|rails_helper)(?:\.[a-z0-9]+)+$"
    r"|test_.+\.[a-z0-9]+(?:\.[a-z0-9]+)*$"
    r"|.+[_.-](?:test|tests|spec|specs)(?:\.[a-z0-9]+)+$"
    r"|.+[a-z0-9](?:Test|Tests|Spec|Specs)(?:\.[a-zA-Z0-9]+)+$"
    r"|test_.+\.(?:t|feature)$"
    r"|.+?\.(?:t|feature)$"
    r")$"
)


def _has_file_with_suffix(root: Path, suffixes: tuple[str, ...]) -> bool:
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(
            name
            for name in folders
            if name not in SKIP_WALK_DIRS and not name.startswith(".")
        )
        for name in sorted(names):
            if name.startswith("."):
                continue
            if Path(name).suffix.lower() in suffixes:
                return True
    return False


def _read_optional(path: Path) -> str:
    return read_text_bounded(path) if path.is_file() else ""


def _make_targets(text: str) -> set[str]:
    return {
        match.group(1)
        for match in re.finditer(r"(?m)^([A-Za-z0-9_.-]+)\s*:(?![=:])", text)
    }


class GenericAdapter(Adapter):
    name = "generic"
    display_name = "Generic project"
    language = "unknown"
    source_suffixes = COMMON_SOURCE_SUFFIXES
    default_image = "debian:bookworm-slim"
    framework = "project build/test commands"

    def _source_suffix_counts(self, root: Path) -> dict[str, int]:
        counts: dict[str, int] = {}
        for directory, folders, names in os.walk(root, followlinks=False):
            folders[:] = sorted(
                name
                for name in folders
                if name not in SKIP_WALK_DIRS and not name.startswith(".")
            )
            for name in sorted(names):
                if name.startswith("."):
                    continue
                relative = (Path(directory) / name).relative_to(root).as_posix()
                if Path(relative).name in MARKERS:
                    continue
                suffix = Path(name).suffix.lower()
                if not suffix or suffix in METADATA_SUFFIXES:
                    continue
                counts[suffix] = counts.get(suffix, 0) + 1
        return counts

    def detect(self, root: Path) -> int:
        counts = self._source_suffix_counts(root)
        source_count = sum(counts.values())
        marker_score = sum(
            weight for marker, weight in MARKERS.items() if (root / marker).is_file()
        )
        if _has_file_with_suffix(root, (".sln", ".csproj", ".fsproj", ".vbproj")):
            marker_score += 4
        if _has_file_with_suffix(root, (".bazel", ".bzl")):
            marker_score += 2
        if counts:
            ranked = sorted(counts, key=lambda suffix: (-counts[suffix], suffix))[:64]
            self.source_suffixes = tuple(sorted(ranked))
        else:
            self.source_suffixes = tuple(COMMON_SOURCE_SUFFIXES)
        if source_count == 0 and marker_score == 0:
            return 0
        return min(source_count, 10) + min(marker_score, 20)

    def _makefile(self, root: Path) -> Path | None:
        for name in ("GNUmakefile", "Makefile", "makefile"):
            candidate = root / name
            if candidate.is_file():
                return candidate
        return None

    def _rake_commands(self, root: Path) -> tuple[list[str], list[str]]:
        rake = root / "Rakefile"
        text = _read_optional(rake)
        tests_exist = _has_file_with_suffix(
            root / "test", (".rb",)
        ) if (root / "test").is_dir() else False
        specs_exist = _has_file_with_suffix(
            root / "spec", (".rb",)
        ) if (root / "spec").is_dir() else False
        if rake.is_file():
            targets = set(re.findall(r"(?m)^task\s+:(\w+)", text))
            if "test" in targets or tests_exist or "minitest" in text.lower() or "rake/testtask" in text:
                return [], ["rake test"]
            if "spec" in targets or specs_exist or "rspec" in text.lower():
                return [], ["rake spec"]
            return [], []
        if not (root / "Gemfile").is_file() and not tests_exist and not specs_exist:
            return [], []
        if tests_exist:
            command = (
                "ruby -Ilib:test -e 'Dir[\"test/**/*_test.rb\"].sort.each "
                "{ |f| require File.expand_path(f) }'"
            )
            return [], [command]
        if specs_exist:
            return [], ["rspec"]
        return [], []

    def _composer_commands(self, root: Path) -> tuple[list[str], list[str]]:
        package_path = root / "composer.json"
        if package_path.is_file():
            try:
                package = json.loads(read_text_bounded(package_path))
            except (ValueError, TypeError):
                package = {}
            scripts = package.get("scripts") if isinstance(package, dict) else None
            if isinstance(scripts, dict) and scripts.get("test"):
                return [], ["composer test"]
        if (root / "phpunit.xml").is_file() or (root / "phpunit.xml.dist").is_file():
            if (root / "vendor" / "bin" / "phpunit").is_file():
                return [], ["vendor/bin/phpunit"]
            return [], ["phpunit"]
        return [], []

    def _detect_build_candidates(self, root: Path) -> list[tuple[str, list[str], list[str]]]:
        candidates: list[tuple[str, list[str], list[str]]] = []
        if (root / "CMakeLists.txt").is_file():
            candidates.append(
                (
                    "CMake",
                    ["cmake -S . -B build", "cmake --build build"],
                    ["ctest --test-dir build --output-on-failure"],
                )
            )
        if (root / "meson.build").is_file():
            candidates.append(
                (
                    "Meson",
                    ["meson setup build", "meson compile -C build"],
                    ["meson test -C build"],
                )
            )
        if (
            (root / "WORKSPACE").is_file()
            or (root / "WORKSPACE.bazel").is_file()
            or (root / "MODULE.bazel").is_file()
            or _has_file_with_suffix(root, (".bazel", ".bzl"))
        ):
            candidates.append(
                (
                    "Bazel",
                    ["bazel build //..."],
                    ["bazel test //..."],
                )
            )
        makefile = self._makefile(root)
        if makefile is not None:
            targets = _make_targets(read_text_bounded(makefile))
            build: list[str] = []
            if "build" in targets:
                build = ["make build"]
            elif "all" in targets:
                build = ["make"]
            tests: list[str] = []
            if "test" in targets:
                tests = ["make test"]
            elif "check" in targets:
                tests = ["make check"]
            candidates.append(("Make", build, tests))
        if (root / "justfile").is_file() or (root / "Justfile").is_file():
            path = root / "justfile" if (root / "justfile").is_file() else root / "Justfile"
            targets = _make_targets(read_text_bounded(path))
            candidates.append(
                (
                    "Just",
                    ["just build"] if "build" in targets else [],
                    ["just test"] if "test" in targets else [],
                )
            )
        if (root / "Rakefile").is_file() or (root / "Gemfile").is_file():
            build, tests = self._rake_commands(root)
            if tests:
                candidates.append(("Rake / Ruby", build, tests))
        if (root / "mix.exs").is_file():
            candidates.append(("Mix", ["mix compile"], ["mix test"]))
        if (root / "Package.swift").is_file():
            candidates.append(("SwiftPM", ["swift build"], ["swift test"]))
        if (root / "build.zig").is_file():
            candidates.append(("Zig", ["zig build"], ["zig build test"]))
        if (root / "dune-project").is_file():
            candidates.append(("Dune", ["dune build"], ["dune runtest"]))
        if (root / "build.sbt").is_file():
            candidates.append(("sbt", ["sbt compile"], ["sbt test"]))
        if _has_file_with_suffix(root, (".sln", ".csproj", ".fsproj", ".vbproj")):
            candidates.append(("dotnet", ["dotnet build"], ["dotnet test"]))
        if (root / "composer.json").is_file() or (root / "phpunit.xml").is_file() or (
            root / "phpunit.xml.dist"
        ).is_file():
            build, tests = self._composer_commands(root)
            if tests:
                candidates.append(("Composer / PHP", build, tests))
        has_perl = (root / "Makefile.PL").is_file() or (
            (root / "t").is_dir() and _has_file_with_suffix(root / "t", (".t", ".pl", ".pm"))
        ) or _has_file_with_suffix(root, (".pl", ".pm", ".t"))
        if has_perl:
            build = ["perl Makefile.PL", "make"] if (root / "Makefile.PL").is_file() else []
            tests = ["prove -lr t"] if (root / "t").is_dir() else ["make test"]
            if tests == ["make test"] and not (root / "Makefile.PL").is_file():
                tests = []
            if tests:
                candidates.append(("Perl", build, tests))
        for relative in TEST_SCRIPT_CANDIDATES:
            if (root / relative).is_file() and not (root / relative).is_symlink():
                build: list[str] = []
                for build_relative in BUILD_SCRIPT_CANDIDATES:
                    if (root / build_relative).is_file() and not (root / build_relative).is_symlink():
                        build = [f"sh {build_relative}"]
                        break
                candidates.append(("script", build, [f"sh {relative}"]))
                break
        return candidates

    def _detect_build(self, root: Path) -> tuple[str, list[str], list[str]]:
        candidates = self._detect_build_candidates(root)
        for system, build, tests in candidates:
            if tests:
                return system, build, tests
        if candidates:
            system, build, _ = candidates[0]
            return system, build, []
        return "", [], []

    def build_system(self, root: Path) -> str:
        return self._detect_build(root)[0]

    def install_commands(self, root: Path) -> list[str]:
        system = self.build_system(root)
        if system == "Rake / Ruby":
            if (root / "Gemfile").is_file():
                return ["bundle install"]
            return []
        if system == "Mix":
            return ["mix deps.get"]
        if system == "SwiftPM":
            return ["swift package resolve"]
        if system == "dotnet":
            return ["dotnet restore"]
        if system == "Composer / PHP":
            return ["composer install --no-interaction --no-progress"]
        return []

    def build_commands(self, root: Path) -> list[str]:
        return self._detect_build(root)[1]

    def test_commands(self, root: Path) -> list[str]:
        return self._detect_build(root)[2]

    def check_available(self, root: Path) -> str | None:
        if not self.test_commands(root):
            system = self.build_system(root)
            if system:
                return f"no test command was detected for this {system} project"
            return "no test command was detected and no recognized build system was found"
        return None

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        lines = output.splitlines()
        failed: list[str] = []
        errors: list[str] = []
        passed: list[str] = []
        skipped: list[str] = []
        assertion_failed: list[str] = []
        events: list[tuple[int, str, str, str]] = []

        def add_event(index: int, kind: str, name: str, tail: str = "") -> None:
            name = name.strip().strip(",;")
            if not name:
                return
            events.append((index, kind, name, tail))
            target = {
                "fail": failed,
                "error": errors,
                "pass": passed,
                "skip": skipped,
            }[kind]
            if name not in target:
                target.append(name)

        for index, raw in enumerate(lines):
            line = raw.rstrip()
            stripped = line.strip()
            match = re.match(r"^(FAILED|ERROR)\s+(\S+)(?:\s+-\s+(.*))?$", stripped)
            if match:
                token = match.group(2)
                tail = match.group(3) or ""
                if tail or _TEST_ID_TOKEN_RE.search(token):
                    kind = "fail" if match.group(1) == "FAILED" else "error"
                    add_event(index, kind, token, tail)
                    continue
            match = re.match(r"^PASSED\s+(\S+)(?:\s+-\s+.*)?$", stripped)
            if match and _TEST_ID_TOKEN_RE.search(match.group(1)):
                add_event(index, "pass", match.group(1))
                continue
            match = re.match(r"^\s*not ok\s+\d+\s*(?:-\s*)?(.+?)\s*$", line)
            if match:
                raw_name = match.group(1)
                skip = re.search(r"\s+#\s*SKIP\b", raw_name, re.IGNORECASE)
                if skip:
                    add_event(index, "skip", raw_name[: skip.start()].strip())
                else:
                    add_event(index, "fail", raw_name)
                continue
            match = re.match(r"^\s*ok\s+\d+\s*(?:-\s*)?(.+?)\s*$", line)
            if match:
                raw_name = match.group(1)
                skip = re.search(r"\s+#\s*SKIP\b", raw_name, re.IGNORECASE)
                if skip:
                    add_event(index, "skip", raw_name[: skip.start()].strip())
                else:
                    add_event(index, "pass", raw_name)
                continue
            match = re.match(r"^---\s+(PASS|FAIL|SKIP):\s+(\S+)", stripped)
            if match:
                kind = {"PASS": "pass", "FAIL": "fail", "SKIP": "skip"}[match.group(1)]
                add_event(index, kind, match.group(2))
                continue
            match = re.match(r"^test\s+(.+?)\s+\.\.\.\s+(ok|FAILED|ignored)(?:\s|$)", stripped)
            if match:
                kind = {"ok": "pass", "FAILED": "fail", "ignored": "skip"}[match.group(2)]
                add_event(index, kind, match.group(1))
                continue
            match = re.match(r"^\s*[✖✔]\s+(.+?)\s*$", line)
            if match:
                kind = "fail" if "✖" in line else "pass"
                add_event(index, kind, match.group(1))
                continue
            match = re.match(r"^rspec\s+(\./\S+)", stripped)
            if match:
                add_event(index, "fail", match.group(1))
                continue
            match = re.match(r"^\d+\)\s+(\S+::\S+)", stripped)
            if match:
                add_event(index, "fail", match.group(1))
                continue
            match = re.match(r"^([A-Za-z_][\w:]*#\w+)\s+\[[^\]]+\]:", stripped)
            if match:
                add_event(index, "fail", match.group(1))
                continue
            match = re.match(
                r"^Test\s+#\d+:\s+(\S+)\s+\.\.\.\s+(?:\*\*\*)?(Passed|Failed)", stripped
            )
            if match:
                add_event(index, "pass" if match.group(2) == "Passed" else "fail", match.group(1))
                continue
            match = re.match(r"^FAIL:\s*(\S+)", stripped)
            if match:
                add_event(index, "fail", match.group(1))
                continue
            match = re.match(r"^PASS:\s*(\S+)", stripped)
            if match:
                add_event(index, "pass", match.group(1))
                continue

        # Attribute assertion failures per failing test using its detail tail
        # or body lines (excluding the failure header itself).
        for position, (index, kind, name, tail) in enumerate(events):
            if kind not in {"fail", "error"}:
                continue
            end = events[position + 1][0] if position + 1 < len(events) else len(lines)
            body = "\n".join(lines[index + 1 : end])
            if tail and _ASSERTION_RE.search(tail):
                if name not in assertion_failed:
                    assertion_failed.append(name)
            elif body and _ASSERTION_RE.search(body):
                if name not in assertion_failed:
                    assertion_failed.append(name)

        passed_count: int | None = None
        failed_count: int | None = None
        error_count: int | None = None
        skipped_count: int | None = None

        def set_count(attr: str, value: int) -> None:
            nonlocal passed_count, failed_count, error_count, skipped_count
            if attr == "passed":
                passed_count = value
            elif attr == "failed":
                failed_count = value
            elif attr == "error":
                error_count = value
            elif attr == "skipped":
                skipped_count = value

        counters = (
            ("passed", r"(?m)^(?:[=#*\s-]*|Tests:\s*)?(\d+)\s+passed\b"),
            ("failed", r"(?m)^(?:[=#*\s-]*|Tests:\s*[^,\n]*,\s*)?(\d+)\s+failed\b"),
            ("error", r"(?m)^(?:[=#*\s-]*|Tests:\s*[^,\n]*,\s*)?(\d+)\s+errors?\b"),
            ("skipped", r"(?m)^(?:[=#*\s-]*|Tests:\s*[^,\n]*,\s*)?(\d+)\s+(?:skipped|pending|ignored)\b"),
            ("passed", r"(?m)^#\s*pass\s+(\d+)\s*$"),
            ("failed", r"(?m)^#\s*fail\s+(\d+)\s*$"),
            ("skipped", r"(?m)^#\s*skipped\s+(\d+)\s*$"),
        )
        for attr, pattern in counters:
            matches = re.findall(pattern, output)
            if matches:
                set_count(attr, int(matches[-1]))
        minitest = re.search(
            r"(?m)^(\d+)\s+runs,\s*\d+\s+assertions,\s*(\d+)\s+failures,\s*(\d+)\s+errors,\s*(\d+)\s+skips",
            output,
        )
        if minitest:
            total, failures, errors_num, skips = (int(value) for value in minitest.groups())
            failed_count = failures
            error_count = errors_num
            skipped_count = skips
            passed_count = max(0, total - failures - errors_num - skips)
        rspec = re.search(
            r"(?m)^(\d+)\s+examples?,\s*(\d+)\s+failures?(?:,\s*(\d+)\s+pending)?",
            output,
        )
        if rspec:
            total = int(rspec.group(1))
            failures = int(rspec.group(2))
            pending = int(rspec.group(3) or 0)
            failed_count = failures
            skipped_count = pending
            passed_count = max(0, total - failures - pending)
        phpunit_ok = re.search(r"(?m)^OK\s*\((\d+)\s+tests?", output)
        if phpunit_ok and returncode == 0 and not failed and not errors:
            passed_count = int(phpunit_ok.group(1))
            failed_count = 0
            error_count = 0
            skipped_count = 0
        phpunit_summary = re.search(
            r"Tests:\s*(\d+),\s*Assertions:\s*\d+(.*)", output
        )
        if phpunit_summary:
            total = int(phpunit_summary.group(1))
            rest = phpunit_summary.group(2)
            failures_match = re.search(r"Failures:\s*(\d+)", rest)
            errors_match = re.search(r"Errors:\s*(\d+)", rest)
            skipped_match = re.search(r"Skipped:\s*(\d+)", rest)
            failures = int(failures_match.group(1)) if failures_match else 0
            errors_num = int(errors_match.group(1)) if errors_match else 0
            skips = int(skipped_match.group(1)) if skipped_match else 0
            failed_count = failures
            error_count = errors_num
            skipped_count = skips
            passed_count = max(0, total - failures - errors_num - skips)
        ctest = re.search(
            r"(\d+)%\s+tests passed,\s*(\d+)\s+tests failed out of\s*(\d+)", output
        )
        if ctest:
            total = int(ctest.group(3))
            failures = int(ctest.group(2))
            failed_count = failures
            passed_count = max(0, total - failures)
            skipped_count = 0

        if passed_count is None and (passed or failed or errors or skipped):
            passed_count = len(passed)
        if failed_count is None and (passed or failed or errors or skipped):
            failed_count = len(failed)
        if error_count is None and (passed or failed or errors or skipped):
            error_count = len(errors)
        if skipped_count is None and (passed or failed or errors or skipped):
            skipped_count = len(skipped)

        syntax = any(pattern.search(output) for pattern in _SYNTAX_PATTERNS) or bool(
            NOT_FOUND_RE.search(output)
        )
        assertion = bool(assertion_failed) and not syntax
        if syntax:
            assertion_failed = []

        summary = ""
        for line in reversed(lines):
            stripped = line.strip()
            if not stripped:
                continue
            if re.search(
                r"(?:passed|failed|tests?|examples?|assertions?|runs|failures|errors|ok\b|test result)",
                stripped,
                re.IGNORECASE,
            ):
                summary = clip(stripped)
                break
        if not summary:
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
            passed_tests=tuple(passed),
            skipped_tests=tuple(skipped),
            skipped_count=skipped_count,
        )

    def is_test_path(self, relative: str) -> bool:
        parts = PurePosixPath(relative).parts
        if not parts:
            return False
        if any(
            part.lower() in {"test", "tests", "spec", "specs", "__tests__", "t", "features"}
            for part in parts[:-1]
        ):
            return True
        name = parts[-1]
        return bool(_TEST_FILE_RE.match(name)) or bool(_TEST_FILE_RE.match(name.lower()))

    def _preferred_suffix(self, root: Path) -> str:
        counts = self._source_suffix_counts(root)
        for header in (".h", ".hh", ".hpp", ".hxx", ".mli", ".hrl"):
            counts.pop(header, None)
        if counts:
            suffix = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
            return suffix.lstrip(".")
        suffixes = [
            suffix
            for suffix in self.source_suffixes
            if suffix not in {".h", ".hh", ".hpp", ".hxx", ".mli", ".hrl"}
        ]
        if suffixes:
            return suffixes[0].lstrip(".")
        return "txt"

    def _primary_language(self, root: Path) -> str:
        suffixes = set(self._source_suffix_counts(root))
        if ".rb" in suffixes or (root / "Rakefile").is_file() or (root / "Gemfile").is_file():
            return "ruby"
        if ".php" in suffixes or (root / "composer.json").is_file():
            return "php"
        if ".ex" in suffixes or ".exs" in suffixes or (root / "mix.exs").is_file():
            return "elixir"
        if ".swift" in suffixes or (root / "Package.swift").is_file():
            return "swift"
        if ".zig" in suffixes or (root / "build.zig").is_file():
            return "zig"
        if ".lua" in suffixes:
            return "lua"
        if ".cs" in suffixes or _has_file_with_suffix(
            root, (".csproj", ".sln", ".fsproj", ".vbproj")
        ):
            return "csharp"
        if (
            ".sh" in suffixes
            or ".bash" in suffixes
            or ".zsh" in suffixes
            or self.build_system(root) == "script"
        ):
            return "shell"
        return "generic"

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        language = self._primary_language(root)
        snake = slug.replace("-", "_")
        pascal = "".join(part.capitalize() for part in re.split(r"[^A-Za-z0-9]+", slug) if part)
        if language == "ruby":
            return f"test/autodebug_{index}_{snake}_test.rb"
        if language == "php":
            return f"tests/AutoDebug{index}{pascal or 'Bug'}Test.php"
        if language == "elixir":
            return f"test/autodebug_{index}_{snake}_test.exs"
        if language == "swift":
            return f"Tests/AutoDebugTests/autodebug_{index}_{snake}_test.swift"
        if language == "csharp":
            return f"tests/AutoDebug{index}{pascal or 'Bug'}Tests.cs"
        suffix = self._preferred_suffix(root)
        return f"tests/autodebug_{index}_{snake}_test.{suffix}"

    def proof_test_hint(self, root: Path, relative: str) -> str:
        commands = self.test_commands(root)
        rendered = ", ".join(f"`{command}`" for command in commands) or "(none detected)"
        return (
            f"Write a complete NEW test file at `{relative}` using the project's existing "
            "test framework and conventions (read any existing test files and build/test "
            f"configuration shown in the context). The project test command(s) are {rendered}; "
            "the new file must be discovered and executed by them. Use the language's normal "
            "assertion facility so the test fails with an assertion failure on the current "
            "code and passes once the change is made. Do not modify any existing file, test "
            "or build configuration."
        )
