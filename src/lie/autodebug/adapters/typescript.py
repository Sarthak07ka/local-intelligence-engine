"""JavaScript/TypeScript language adapter for Auto Debug."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath

from .base import Adapter, RunAnalysis, clip, count_files, read_text_bounded

JS_TS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_TEST_BASENAME = re.compile(
    r"^(?:test_.*|.*_test|.*\.(?:test|spec))\.[cm]?[jt]sx?$"
)
_TEST_DIRS = {"tests", "test", "__tests__", "spec"}
_TRUTHY_START = re.compile(r"^\s*(?:not ok\s+\d+\s+-\s+)(.+?)\s*$")
_SPEC_FAIL = re.compile(r"^\s*✖\s+(.+?)\s*$")
_ASSERTION_MARKERS = (
    "ERR_ASSERTION",
    "AssertionError",
    "Expected values to be strictly equal",
    "Expected values to be deeply equal",
    "Expected values to not be equal",
    "Missing expected exception",
)
_SYNTAX_MARKERS = (
    "error TS",
    "TSError",
    "SyntaxError",
    "Transform failed",
    "ERR_MODULE_NOT_FOUND",
    "MODULE_NOT_FOUND",
    "Cannot find module",
    "Compilation error",
)


def _package_json(root: Path) -> dict:
    path = root / "package.json"
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(read_text_bounded(path))
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _tsconfig_out_dir(root: Path) -> str:
    path = root / "tsconfig.json"
    if not path.is_file():
        return "dist"
    text = read_text_bounded(path)
    stripped = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    stripped = re.sub(r"(?m)//.*$", "", stripped)
    stripped = re.sub(r",\s*([}\]])", r"\1", stripped)
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        parsed = None
    value = ""
    if isinstance(parsed, dict):
        options = parsed.get("compilerOptions")
        if isinstance(options, dict) and isinstance(options.get("outDir"), str):
            value = options["outDir"].strip()
    if not value:
        match = re.search(r'"outDir"\s*:\s*"([^"]*)"', text)
        value = match.group(1).strip() if match else ""
    if (
        value
        and re.fullmatch(r"[A-Za-z0-9._/-]+", value)
        and not value.startswith("/")
        and ".." not in PurePosixPath(value).parts
    ):
        return value
    return "dist"


class TypeScriptAdapter(Adapter):
    name = "typescript"
    display_name = "JavaScript/TypeScript"
    language = "javascript/typescript"
    source_suffixes = JS_TS_SUFFIXES
    default_image = "lie-apex-test:phase2-frozen"
    framework = "package script / tsc + node --test / node --test"

    def detect(self, root: Path) -> int:
        files = count_files(root, JS_TS_SUFFIXES)
        package = _package_json(root)
        score = min(files, 10)
        if (root / "package.json").is_file():
            score += 4
        if (root / "tsconfig.json").is_file():
            score += 3
        scripts = package.get("scripts")
        if isinstance(scripts, dict) and isinstance(scripts.get("test"), str):
            score += 1
        if (root / "node_modules").exists():
            score += 1
        return score if score > 0 and (files > 0 or bool(package)) else 0

    def install_commands(self, root: Path) -> list[str]:
        package = _package_json(root)
        has_dependencies = any(
            isinstance(package.get(section), dict) and bool(package[section])
            for section in (
                "dependencies",
                "devDependencies",
                "peerDependencies",
                "optionalDependencies",
            )
        )
        if not has_dependencies:
            return []
        if (root / "package-lock.json").is_file():
            return ["npm ci --no-audit --no-fund"]
        return ["npm install --no-audit --no-fund"]

    def _has_ts_sources(self, root: Path) -> bool:
        if (root / "tsconfig.json").is_file():
            return True
        return count_files(root, (".ts", ".tsx", ".mts", ".cts")) > 0

    def test_commands(self, root: Path) -> list[str]:
        package = _package_json(root)
        scripts = package.get("scripts")
        script = scripts.get("test") if isinstance(scripts, dict) else None
        if (
            isinstance(script, str)
            and script.strip()
            and "no test specified" not in script
        ):
            return ["npm test"]
        if self._has_ts_sources(root):
            out_dir = _tsconfig_out_dir(root)
            if (root / "tsconfig.json").is_file():
                compile_cmd = "tsc -p tsconfig.json"
            else:
                compile_cmd = (
                    "tsc --outDir .autodebug-build --module commonjs --target es2020 "
                    "--moduleResolution node --skipLibCheck --esModuleInterop "
                    "$(find . -name '*.ts' -not -path './node_modules/*' "
                    "-not -path './.autodebug-build/*')"
                )
                out_dir = ".autodebug-build"
            run_cmd = (
                f"find {out_dir} -type f \\( -name '*.test.js' -o -name '*.spec.js' "
                "-o -name 'test_*.js' -o -name '*_test.js' \\) -print0 "
                "| xargs -0 -r node --test --test-reporter=tap"
            )
            return [compile_cmd, run_cmd]
        return ["node --test --test-reporter=tap"]

    def environment(self, root: Path) -> dict[str, str]:
        return {
            "NODE_PATH": "/opt/apex/node_modules",
            "npm_config_update_notifier": "false",
            "npm_config_fund": "false",
            "npm_config_audit": "false",
        }

    def read_errors(self, output: str, returncode: int) -> RunAnalysis:
        failed: list[str] = []
        for line in output.splitlines():
            match = _TRUTHY_START.match(line)
            if match:
                name = match.group(1).strip()
                if name and name not in failed:
                    failed.append(name)
                continue
            spec = _SPEC_FAIL.match(line)
            if spec:
                name = spec.group(1).strip()
                if name and not name.startswith("failing tests") and name not in failed:
                    failed.append(name)
        passed_tap = re.search(r"(?m)^# pass (\d+)", output)
        failed_tap = re.search(r"(?m)^# fail (\d+)", output)
        passed_spec = re.search(r"ℹ pass (\d+)", output)
        failed_spec = re.search(r"ℹ fail (\d+)", output)
        passed_match = passed_tap or passed_spec
        failed_match = failed_tap or failed_spec
        passed = int(passed_match.group(1)) if passed_match else None
        failed_count = int(failed_match.group(1)) if failed_match else None
        assertion = any(marker in output for marker in _ASSERTION_MARKERS)
        syntax = any(marker in output for marker in _SYNTAX_MARKERS)
        relevant = [
            line.strip()
            for line in output.splitlines()
            if "error TS" in line
            or line.strip().startswith("not ok ")
            or "ERR_ASSERTION" in line
            or "ℹ fail" in line
            or line.strip().startswith("# fail ")
        ]
        if relevant:
            summary = clip(" | ".join(relevant[:3]))
        else:
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            summary = clip(lines[-1]) if lines else ""
        return RunAnalysis(
            returncode=returncode,
            failed_tests=tuple(failed),
            error_tests=(),
            passed_count=passed,
            failed_count=failed_count,
            error_count=0 if failed_count == 0 else None,
            assertion_failure=assertion,
            syntax_or_import_error=syntax,
            summary=summary,
        )

    def is_source_path(self, relative: str) -> bool:
        # Ambient declaration files describe external APIs; they are read as
        # context but are not editable product source.
        if relative.lower().endswith(".d.ts"):
            return False
        return super().is_source_path(relative)

    def is_test_path(self, relative: str) -> bool:
        parts = PurePosixPath(relative).parts
        if any(part.lower() in _TEST_DIRS for part in parts[:-1]):
            return True
        lowered = parts[-1].lower() if parts else ""
        return bool(_TEST_BASENAME.fullmatch(lowered))

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        suffix = ".test.ts" if self._has_ts_sources(root) else ".test.js"
        return f"tests/autodebug_{index}_{slug}{suffix}"

    def proof_test_hint(self, root: Path, relative: str) -> str:
        if not self._has_ts_sources(root):
            return (
                f"Write a complete NEW JavaScript test file at `{relative}`. It is run by "
                "Node's built-in test runner (`node --test --test-reporter=tap`). Use "
                "`const test = require('node:test'); const assert = require('node:assert/strict');` "
                "and a test body that asserts the correct expected behavior. Import the code "
                "under test with a relative `require` from the tests directory (for example "
                "`require('../src/pricing')`). The test must fail on the current buggy code and "
                "pass once the bug is fixed. Do not modify any existing file."
            )
        return (
            f"Write a complete NEW TypeScript test file at `{relative}`. It is compiled by "
            "the project's `tsc` build and run by Node's built-in test runner with TAP output. "
            "Start with `import test from \"node:test\";` and "
            "`import assert from \"node:assert/strict\";` and import the code under test "
            "with a relative import from tests to source (for example "
            "`import { applyDiscount } from \"../src/pricing\";`). Use "
            "`assert.equal`, `assert.strictEqual`, `assert.deepEqual`, `assert.ok` or "
            "`assert.throws`; keep to simple TypeScript compatible with the project's tsconfig. "
            "The test must fail on the current buggy code because it asserts the correct "
            "expected behavior, and must pass once the bug is fixed. Do not modify any existing file."
        )
