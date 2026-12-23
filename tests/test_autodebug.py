"""Tests for the Auto Debug engine, adapters, safety rules and artifacts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest

from lie.autodebug import context as context_module
from lie.autodebug import engine as engine_module
from lie.autodebug import gitops
from lie.autodebug.adapters import adapter_by_name, build_adapters
from lie.autodebug.adapters.base import RunAnalysis
from lie.autodebug.context import (
    build_review_units,
    collect_inventory,
    copy_repository,
    select_prompt_context,
    snapshot_tree_digest,
    summarize_readable,
)
from lie.autodebug.engine import (
    AutoDebugEngine,
    EditValidationError,
    ProtectedTestError,
    snapshot_protected_tests,
    validate_fix_outcome,
    validate_proof_outcome,
)
from lie.autodebug.model import ModelResponse, Usage
from lie.autodebug.models import FixProposal
from lie.autodebug.sandbox import AutoDebugSandbox, SandboxResult, SandboxUnavailable
from lie.model import ModelError
from lie.sandbox import docker_host

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures" / "autodebug"
GROUND_TRUTH = FIXTURES / "ground_truth"
APEX_IMAGE = "lie-apex-test:phase2-frozen"

CALC_SOURCE = (
    '"""Small arithmetic helpers."""\n'
    "\n"
    "\n"
    "def double(value: int) -> int:\n"
    '    """Return twice the value."""\n'
    "    if value > 0:\n"
    "        return value + value + 1\n"
    "    return value + value\n"
)
EXISTING_TEST = (
    "from pkg.calc import double\n"
    "\n"
    "\n"
    "def test_double_zero():\n"
    "    assert double(0) == 0\n"
    "\n"
    "\n"
    "def test_double_negative():\n"
    "    assert double(-2) == -4\n"
)
PROOF_TEST = (
    "from pkg.calc import double\n"
    "\n"
    "\n"
    "def test_double_positive():\n"
    "    assert double(2) == 4\n"
)
PROOF_PATH = "tests/test_autodebug_1_double-off-by-one.py"
BRANCH_NAME = "autodebug/demo/bug-01-double-off-by-one"
BUG = {
    "file": "pkg/calc.py",
    "line": 7,
    "title": "Double off by one",
    "description": "Positive values return one more than twice the value.",
    "confidence": "high",
}


class ScriptedModel:
    model_name = "scripted"

    def __init__(
        self,
        *,
        reviews: list[object] | None = None,
        proofs: list[object] | None = None,
        fixes: list[object] | None = None,
        usages: list[tuple[int, int]] | None = None,
    ) -> None:
        self.queues = {
            "ReviewResult": deque(reviews or []),
            "ProofProposal": deque(proofs or []),
            "FixProposal": deque(fixes or []),
        }
        self.usages = deque(usages or [])
        self.calls: list[dict[str, object]] = []

    def generate(
        self,
        prompt: str,
        schema: dict[str, object],
        *,
        seed: int = 0,
        max_tokens: int = 2048,
    ) -> ModelResponse:
        title = str(schema.get("title", ""))
        self.calls.append(
            {
                "title": title,
                "prompt": prompt,
                "seed": seed,
                "max_tokens": max_tokens,
            }
        )
        queue = self.queues.get(title)
        if queue:
            item = queue.popleft()
        elif title == "ReviewResult":
            item = {"bugs": []}
        else:
            raise AssertionError(f"Unexpected model call: {title}")
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict):
            item = json.dumps(item)
        assert isinstance(item, str)
        prompt_tokens, completion_tokens = (
            self.usages.popleft() if self.usages else (10, 5)
        )
        return ModelResponse(
            text=item,
            usage=Usage(prompt_tokens, completion_tokens, {}),
            elapsed_seconds=0.001,
        )


class ScriptedSandbox:
    def __init__(
        self, results: list[object], *, image: str = "fake-image"
    ) -> None:
        self.image = image
        self.results = deque(results)
        self.calls: list[str] = []

    def run_tests(self, workspace: Path, adapter, root: Path | None = None):
        self.calls.append(adapter.name)
        if not self.results:
            raise AssertionError("Unexpected sandbox test run")
        item = self.results.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    def describe(self) -> dict[str, object]:
        return {
            "runner": "scripted",
            "image": self.image,
            "allow_install": False,
        }


def _sandbox_result(
    returncode: int, output: str, *, timed_out: bool = False
) -> SandboxResult:
    return SandboxResult(
        returncode=returncode,
        output=output,
        elapsed_seconds=0.01,
        timed_out=timed_out,
        commands=("fake",),
        image="fake-image",
        install_ran=False,
    )


def _baseline(output: str = "2 passed in 0.01s") -> SandboxResult:
    return _sandbox_result(0, output)


def _proof_failure(
    proof_path: str = PROOF_PATH,
    test_name: str = "test_double_positive",
    message: str = "assert 5 == 4",
) -> str:
    return (
        f"FAILED {proof_path}::{test_name} - AssertionError: {message}\n"
        "1 failed, 2 passed in 0.02s\n"
    )


def _review_payload(*bugs: dict[str, object]) -> dict[str, object]:
    return {"bugs": list(bugs)}


def _bug(**overrides: object) -> dict[str, object]:
    bug = dict(BUG)
    bug.update(overrides)
    return bug


def _proof_payload(
    test_content: str = PROOF_TEST, plan: str = "Add a failing proof test"
) -> dict[str, object]:
    return {"plan": plan, "test_content": test_content}


def _edit(
    old: str = "        return value + value + 1",
    new: str = "        return value + value",
    *,
    path: str = "pkg/calc.py",
    action: str = "replace",
) -> dict[str, object]:
    return {"path": path, "action": action, "old": old, "new": new}


def _fix_payload(
    edits: list[dict[str, object]] | None = None,
    plan: str = "Fix the off-by-one calculation",
) -> dict[str, object]:
    return {"plan": plan, "edits": list(edits or [_edit()])}


def _make_project(
    tmp_path: Path, extra: dict[str, str] | None = None
) -> Path:
    project = tmp_path / "project"
    (project / "pkg").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "pkg" / "__init__.py").write_text(
        '"""Fixture package."""\n', encoding="utf-8"
    )
    (project / "pkg" / "calc.py").write_text(CALC_SOURCE, encoding="utf-8")
    (project / "tests" / "test_calc.py").write_text(
        EXISTING_TEST, encoding="utf-8"
    )
    for relative, content in (extra or {}).items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return project


def _prepared_engine(tmp_path: Path) -> tuple[AutoDebugEngine, Path, dict]:
    project = _make_project(tmp_path)
    engine = AutoDebugEngine(
        tmp_path / "state",
        model=ScriptedModel(),
        sandbox=ScriptedSandbox([_baseline()]),
    )
    run = engine.run(project, run_id="prepare")
    assert run["status"] == "completed"
    assert run["stop_reason"] == "no_bugs_found"
    assert engine._repo is not None
    return engine, project, run


def _write_files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _list_files(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file()
    )


def _local_image_available(image: str) -> bool:
    if shutil.which("docker") is None:
        return False
    host = docker_host()
    if host is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "--host", host, "image", "inspect", image],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


ADAPTER_SPECS = {
    "python": {
        "files": {
            "pyproject.toml": "[project]\nname = 'fixture'\nversion = '0.1.0'\n",
            "requirements.txt": "pytest\n",
            "pkg/app.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_app.py": (
                "from pkg.app import add\n\n\n"
                "def test_add():\n    assert add(1, 2) == 3\n"
            ),
        },
        "install": ["python -m pip install --no-cache-dir -r requirements.txt"],
        "tests": ["python -m pytest -q"],
        "proof": "tests/test_autodebug_4_fix-x.py",
        "hint": "pytest",
        "env_key": "PYTHONPATH",
        "source": "pkg/app.py",
        "test": "tests/test_app.py",
    },
    "typescript": {
        "files": {
            "package.json": json.dumps(
                {
                    "scripts": {"test": "node --test"},
                    "devDependencies": {"typescript": "^5.0.0"},
                }
            ),
            "tsconfig.json": json.dumps({"compilerOptions": {"outDir": "build"}}),
            "src/app.ts": (
                "export function add(a: number, b: number): number {\n"
                "  return a + b;\n"
                "}\n"
            ),
            "tests/app.test.ts": "import test from 'node:test';\n",
        },
        "install": ["npm install --no-audit --no-fund"],
        "tests": ["npm test"],
        "proof": "tests/autodebug_4_fix-x.test.ts",
        "hint": "TypeScript",
        "env_key": "NODE_PATH",
        "source": "src/app.ts",
        "test": "tests/app.test.ts",
    },
    "java": {
        "files": {
            "pom.xml": "<project></project>\n",
            "src/main/java/App.java": (
                "public class App {\n"
                "  public static int add(int a, int b) { return a + b; }\n"
                "}\n"
            ),
            "src/test/java/AppTest.java": "class AppTest {}\n",
        },
        "install": ["mvn -q -DskipTests dependency:go-offline"],
        "tests": ["mvn -q test"],
        "proof": "src/test/java/AutoDebug4FixXTest.java",
        "hint": "JUnit 5",
        "env_key": None,
        "source": "src/main/java/App.java",
        "test": "src/test/java/AppTest.java",
    },
    "go": {
        "files": {
            "go.mod": (
                "module example.com/app\n\n"
                "go 1.22\n\n"
                "require example.com/dep v1.0.0\n"
            ),
            "app.go": (
                "package main\n\n"
                "func Add(a int, b int) int {\n"
                "  return a + b\n"
                "}\n"
            ),
            "app_test.go": "package main\n",
        },
        "install": ["go mod download"],
        "tests": ["go test ./..."],
        "proof": "autodebug_4_fix-x_test.go",
        "hint": "package main",
        "env_key": "GOCACHE",
        "source": "app.go",
        "test": "app_test.go",
    },
    "rust": {
        "files": {
            "Cargo.toml": (
                "[package]\n"
                'name = "my-crate"\n'
                'version = "0.1.0"\n\n'
                "[dependencies]\n"
                'serde = "1"\n'
            ),
            "src/lib.rs": "pub fn add(a: i32, b: i32) -> i32 {\n    a + b\n}\n",
            "tests/it.rs": "#[test]\nfn it_works() {}\n",
        },
        "install": ["cargo fetch"],
        "tests": ["cargo test --offline"],
        "proof": "tests/autodebug_4_fix-x.rs",
        "hint": "my_crate",
        "env_key": "CARGO_HOME",
        "source": "src/lib.rs",
        "test": "tests/it.rs",
    },
    "cpp": {
        "files": {
            "CMakeLists.txt": (
                "cmake_minimum_required(VERSION 3.16)\n"
                "project(fixture)\n"
            ),
            "Makefile": "test:\n\tctest\n",
            "src/math.cpp": "int add(int a, int b) { return a + b; }\n",
            "tests/test_math.cpp": "int main() { return 0; }\n",
        },
        "install": [],
        "tests": [
            "cmake -S . -B build",
            "cmake --build build",
            "ctest --test-dir build --output-on-failure",
        ],
        "proof": "tests/autodebug_4_fix-x.cpp",
        "hint": "C++",
        "env_key": "CXX",
        "source": "src/math.cpp",
        "test": "tests/test_math.cpp",
    },
}


def _adapter_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _write_files(root, files)
    return root


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


def test_adapter_registry_and_aliases():
    names = [adapter.name for adapter in build_adapters()]
    assert names == [
        "python",
        "typescript",
        "java",
        "go",
        "rust",
        "cpp",
    ]
    aliases = {
        "py": "python",
        "python": "python",
        "ts": "typescript",
        "js": "typescript",
        "jsx": "typescript",
        "tsx": "typescript",
        "javascript": "typescript",
        "typescript": "typescript",
        "java": "java",
        "go": "go",
        "golang": "go",
        "rust": "rust",
        "rs": "rust",
        "c": "cpp",
        "c++": "cpp",
        "cpp": "cpp",
        "cxx": "cpp",
    }
    for alias, expected in aliases.items():
        adapter = adapter_by_name(alias)
        assert adapter is not None
        assert adapter.name == expected
    assert adapter_by_name(" TypeScript ") is not None
    assert adapter_by_name("ruby") is None
    assert adapter_by_name("") is None


@pytest.mark.parametrize("name", sorted(ADAPTER_SPECS))
def test_adapter_detection_commands_paths_and_hints(tmp_path, name):
    spec = ADAPTER_SPECS[name]
    adapter = adapter_by_name(name)
    assert adapter is not None
    root = _adapter_repo(tmp_path, spec["files"])
    assert adapter.detect(root) > 0
    assert adapter.install_commands(root) == spec["install"]
    assert adapter.test_commands(root) == spec["tests"]
    if spec["env_key"]:
        assert spec["env_key"] in adapter.environment(root)
    assert adapter.is_source_path(spec["source"])
    assert not adapter.is_source_path(spec["test"])
    assert adapter.is_test_path(spec["test"])
    assert adapter.proof_test_path(root, 4, "fix-x") == spec["proof"]
    assert adapter.is_test_path(spec["proof"])
    assert spec["hint"] in adapter.proof_test_hint(root, spec["proof"])
    if name == "typescript":
        assert not adapter.is_source_path("types/node-shim.d.ts")
        assert adapter.is_test_path("src/app.test.ts")
        assert adapter.is_test_path("src/app.spec.ts")
        assert adapter.is_source_path("src/app.js")
    if name == "cpp":
        assert adapter.is_test_path("tests/math_test.cpp")
        assert adapter.is_test_path("tests/test_math.c")


@pytest.mark.parametrize("name", sorted(ADAPTER_SPECS))
def test_engine_auto_detects_each_adapter_without_bugs(tmp_path, name):
    root = _adapter_repo(tmp_path, ADAPTER_SPECS[name]["files"])
    model = ScriptedModel()
    sandbox = ScriptedSandbox([_baseline("ok\n")])
    engine = AutoDebugEngine(tmp_path / "state", model=model, sandbox=sandbox)
    result = engine.run(root, run_id=f"detect-{name}")
    assert result["adapter"]["name"] == name
    assert result["status"] == "completed"
    assert result["stop_reason"] == "no_bugs_found"
    assert result["summary"]["candidates"] == 0
    assert result["original_unchanged"] is True
    assert result["baseline"]["ran"] is True
    assert len(model.calls) == result["review"]["unit_count"]
    assert model.model_name == "scripted"
    assert result["model"] == "scripted"


ADAPTER_ERROR_CASES = [
    pytest.param(
        "python",
        "FAILED tests/test_a.py::test_one - AssertionError: assert 1 == 2\n"
        "1 failed, 2 passed in 0.1s\n",
        1,
        ("tests/test_a.py::test_one",),
        (),
        2,
        1,
        True,
        False,
        id="python-failure",
    ),
    pytest.param(
        "python",
        "ERROR collecting tests/test_b.py\n"
        "ImportError while importing test module\n",
        2,
        (),
        ("tests/test_b.py",),
        None,
        None,
        False,
        True,
        id="python-collect-error",
    ),
    pytest.param(
        "typescript",
        "TAP version 13\n"
        "not ok 1 - adds numbers\n"
        "  ---\n"
        "  code: 'ERR_ASSERTION'\n"
        "  name: 'AssertionError'\n"
        "  ...\n"
        "# pass 2\n"
        "# fail 1\n",
        1,
        ("adds numbers",),
        (),
        2,
        1,
        True,
        False,
        id="typescript-tap-failure",
    ),
    pytest.param(
        "typescript",
        "src/app.ts(3,1): error TS2322: Type 'string' is not assignable to type 'number'.\n",
        2,
        (),
        (),
        None,
        None,
        False,
        True,
        id="typescript-compile-error",
    ),
    pytest.param(
        "java",
        "[ERROR] Tests run: 2, Failures: 1, Errors: 0, Skipped: 0\n"
        "[ERROR] CalculatorTest.testAdd -- Time elapsed: 0.01 s <<< FAILURE!\n"
        "java.lang.AssertionError: expected: <3> but was: <4>\n",
        1,
        ("CalculatorTest.testAdd",),
        (),
        1,
        1,
        True,
        False,
        id="java-failure",
    ),
    pytest.param(
        "java",
        "[ERROR] COMPILATION ERROR\n"
        "[ERROR] /src/App.java:[3,1] cannot find symbol\n",
        1,
        (),
        (),
        None,
        None,
        False,
        True,
        id="java-compile-error",
    ),
    pytest.param(
        "go",
        "--- FAIL: TestAdd (0.00s)\n"
        "    app_test.go:10: got 3 want 4\n"
        "FAIL\n"
        "FAIL\texample.com/app\t0.010s\n",
        1,
        ("TestAdd",),
        (),
        0,
        1,
        True,
        False,
        id="go-failure",
    ),
    pytest.param(
        "go",
        "# example.com/app\n"
        "./app.go:3:1: undefined: missing\n",
        1,
        (),
        (),
        None,
        None,
        False,
        True,
        id="go-build-error",
    ),
    pytest.param(
        "rust",
        "running 1 test\n"
        "test tests::add_works ... FAILED\n"
        "assertion `left == right` failed\n"
        "test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; "
        "0 filtered out; finished in 0.00s\n",
        1,
        ("tests::add_works",),
        (),
        0,
        1,
        True,
        False,
        id="rust-failure",
    ),
    pytest.param(
        "rust",
        "error[E0425]: cannot find value `x` in this scope\n",
        1,
        (),
        (),
        None,
        None,
        False,
        True,
        id="rust-compile-error",
    ),
    pytest.param(
        "cpp",
        "[  FAILED  ] MathTest.Adds\n"
        "Assertion failed: add(2, 2) == 4\n",
        1,
        ("MathTest.Adds",),
        (),
        None,
        1,
        True,
        False,
        id="cpp-failure",
    ),
    pytest.param(
        "cpp",
        "src/math.cpp:3:12: error: 'x' was not declared in this scope\n",
        1,
        (),
        (),
        None,
        None,
        False,
        True,
        id="cpp-compile-error",
    ),
]


@pytest.mark.parametrize(
    "adapter_name, output, returncode, failed, errors, passed, failed_count, "
    "assertion, syntax",
    ADAPTER_ERROR_CASES,
)
def test_adapter_read_errors(
    adapter_name,
    output,
    returncode,
    failed,
    errors,
    passed,
    failed_count,
    assertion,
    syntax,
):
    adapter = adapter_by_name(adapter_name)
    assert adapter is not None
    analysis = adapter.read_errors(output, returncode)
    assert analysis.failed_tests == failed
    assert analysis.error_tests == errors
    assert analysis.passed_count == passed
    assert analysis.failed_count == failed_count
    assert analysis.assertion_failure is assertion
    assert analysis.syntax_or_import_error is syntax


# ---------------------------------------------------------------------------
# Context, copy safety and chunked verified reads
# ---------------------------------------------------------------------------


def test_copy_repository_filters_secrets_symlinks_and_limits(
    tmp_path, monkeypatch
):
    source = tmp_path / "source"
    _write_files(
        source,
        {
            "README.md": "hello\n",
            "src/app.py": "print('ok')\n",
            ".env": "API_KEY=secret\n",
            ".hidden/secret.txt": "hidden\n",
            "node_modules/pkg/index.js": "module.exports = 1;\n",
            ".git/config": "[core]\n",
            "cert.pem": "not-a-real-cert\n",
        },
    )
    os.symlink(source / "src" / "app.py", source / "link.py")
    os.symlink(source / "src", source / "linkdir")
    destination = tmp_path / "private-copy"
    result = copy_repository(source, destination)
    assert result.copied == ["README.md", "src/app.py"]
    assert result.total_bytes == len("hello\n") + len("print('ok')\n")
    reasons = {item["path"]: item["reason"] for item in result.skipped}
    assert reasons[".env"] == "possible secret or credential file"
    assert reasons["cert.pem"] == "possible secret or credential file"
    assert reasons["link.py"] == "symlink"
    assert reasons["linkdir"] == "symlink"
    assert reasons[".hidden/"] == "hidden directory"
    assert reasons["node_modules/"] == "excluded directory (dependencies, VCS, build, cache or tool state)"
    assert reasons[".git/"] == "excluded directory (dependencies, VCS, build, cache or tool state)"
    assert (destination / "src/app.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert not (destination / "link.py").exists()
    with pytest.raises(ValueError, match="outside the source"):
        copy_repository(source, source / "nested-copy")
    with pytest.raises(ValueError, match="outside the source"):
        copy_repository(source, source)
    not_dir = tmp_path / "file.txt"
    not_dir.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        copy_repository(not_dir, tmp_path / "dest-file")

    monkeypatch.setattr(context_module, "MAX_COPY_FILE", 5)
    small_dest = tmp_path / "small-file-copy"
    small = copy_repository(source, small_dest)
    skipped_small = {item["path"]: item["reason"] for item in small.skipped}
    assert "src/app.py" in skipped_small
    assert "exceeds" in skipped_small["src/app.py"]
    assert small.copied == []

    monkeypatch.setattr(context_module, "MAX_COPY_FILE", 1024 * 1024)
    monkeypatch.setattr(context_module, "MAX_COPY_BYTES", 5)
    with pytest.raises(ValueError, match="snapshot limits"):
        copy_repository(source, tmp_path / "total-limit-copy")

    monkeypatch.setattr(context_module, "MAX_COPY_BYTES", 1024 * 1024)
    monkeypatch.setattr(context_module, "MAX_COPY_FILES", 1)
    with pytest.raises(ValueError, match="snapshot limits"):
        copy_repository(source, tmp_path / "file-count-copy")


def test_collect_inventory_chunks_and_review_units(tmp_path):
    root = tmp_path / "repo"
    lines = [f"VALUE_{index} = {index}" for index in range(1, 201)]
    _write_files(
        root,
        {
            "pkg/big.py": "\n".join(lines) + "\n",
            "pkg/small.py": "X = 1\n",
        },
    )
    (root / "assets").mkdir()
    (root / "assets/logo.png").write_bytes(b"\x89PNG\r\n")
    adapter = adapter_by_name("python")
    assert adapter is not None
    inventory = collect_inventory(root, chunk_lines=80)
    assert set(inventory.readable) == {"pkg/big.py", "pkg/small.py"}
    skipped = {item["path"]: item["reason"] for item in inventory.skipped}
    assert skipped == {"assets/logo.png": "binary or unsupported type"}
    record = inventory.readable["pkg/big.py"]
    assert record.lines == 200
    assert record.chunks == 3
    assert record.coverage == 1.0
    summary = summarize_readable(inventory.readable, adapter)
    assert summary["read_count"] == 2
    assert summary["read_chunks"] == 4
    assert summary["coverage_verified"] is True
    kinds = {item["path"]: item["kind"] for item in summary["files"]}
    assert kinds == {"pkg/big.py": "source", "pkg/small.py": "source"}

    units = build_review_units(adapter, inventory.readable, chunk_lines=80)
    assert [unit["unit_index"] for unit in units] == list(
        range(1, len(units) + 1)
    )
    chunk_units = [unit for unit in units if unit["kind"] == "chunk"]
    assert [
        (unit["files"][0]["line_start"], unit["files"][0]["line_end"])
        for unit in chunk_units
    ] == [(1, 80), (81, 160), (161, 200)]
    assert all(unit["files"][0]["path"] == "pkg/big.py" for unit in chunk_units)
    assert all(unit["files"][0]["excerpt"] for unit in chunk_units)
    assert "EXCERPT showing verified chunk lines 1-80 of 200" in chunk_units[0]["blocks"][0]
    assert "1: VALUE_1 = 1" in chunk_units[0]["blocks"][0]
    assert "81: VALUE_81 = 81" in chunk_units[1]["blocks"][0]
    assert "161: VALUE_161 = 161" in chunk_units[2]["blocks"][0]
    file_units = [unit for unit in units if unit["kind"] == "files"]
    assert any(
        [item["path"] for item in unit["files"]] == ["pkg/small.py"]
        for unit in file_units
    )
    # Every verified source file is covered by the review units.
    reviewed_paths = {
        item["path"]
        for unit in units
        for item in unit["files"]
    }
    assert reviewed_paths == {"pkg/big.py", "pkg/small.py"}


def test_select_prompt_context_prioritizes_target_proof_and_budget(tmp_path):
    root = tmp_path / "repo"
    target_lines = [
        f'VALUE_{index:03d} = "' + "x" * 60 + '"'
        for index in range(1, 201)
    ]
    target_lines[119] = 'BUG_LINE = "the suspicious marker"'
    _write_files(
        root,
        {
            "pkg/target.py": "\n".join(target_lines) + "\n",
            "pkg/helper.py": "def helper():\n    return 1\n",
            "tests/test_existing.py": "def test_existing():\n    assert True\n",
            "tests/test_autodebug_1_example.py": (
                "def test_proof_example():\n    assert False\n"
            ),
        },
    )
    adapter = adapter_by_name("python")
    assert adapter is not None
    readable = collect_inventory(root, chunk_lines=80).readable
    context = select_prompt_context(
        adapter,
        readable,
        "pkg/target.py",
        focus_line=120,
        max_chars=20_000,
        proof_path="tests/test_autodebug_1_example.py",
        chunk_lines=80,
    )
    assert context["target_shown"] is True
    assert context["chars"] <= 20_000
    shown = context["files_shown"]
    kinds = [item["kind"] for item in shown]
    assert kinds[0] == "target"
    assert kinds[1] == "proof_test"
    assert "existing_test" in kinds
    assert "source_context" in kinds
    target_info = shown[0]
    assert target_info["excerpted"] is True
    assert target_info["line_start"] == 1
    assert target_info["line_end"] == 160
    assert "BUG_LINE" in context["blocks"]
    assert "tests/test_autodebug_1_example.py" in context["blocks"]

    small = select_prompt_context(
        adapter,
        readable,
        "pkg/target.py",
        focus_line=120,
        max_chars=500,
        proof_path="tests/test_autodebug_1_example.py",
        chunk_lines=80,
    )
    assert small["chars"] <= 500
    assert small["target_shown"] is False
    assert all(item["kind"] != "target" for item in small["files_shown"])


# ---------------------------------------------------------------------------
# Edit validation and protected tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "edit, message",
    [
        pytest.param(
            _edit(
                old="assert double(0) == 0",
                new="assert True",
                path="tests/test_calc.py",
            ),
            "tests are protected",
            id="existing-test",
        ),
        pytest.param(
            _edit(old="x", new="y", path=PROOF_PATH),
            "tests are protected",
            id="proof-test",
        ),
        pytest.param(
            _edit(old="x", new="y", action="create"),
            "only action 'replace'",
            id="create-action",
        ),
        pytest.param(
            _edit(old="x", new="y", path="../outside.py"),
            "unsafe path",
            id="path-traversal",
        ),
        pytest.param(
            _edit(old="x", new="y", path="./pkg/calc.py"),
            "normalized relative path",
            id="non-normalized",
        ),
        pytest.param(
            _edit(old="x", new="y", path=".hidden/x.py"),
            "not an editable source file",
            id="hidden-path",
        ),
        pytest.param(
            _edit(old="x", new="y", path="config/settings.py"),
            "not an editable source file",
            id="blocked-config-dir",
        ),
        pytest.param(
            _edit(old="x", new="y", path="README.md"),
            "not an editable source file",
            id="non-source-file",
        ),
        pytest.param(
            _edit(old="x", new="y", path="pkg/missing.py"),
            "not an editable source file",
            id="missing-file",
        ),
        pytest.param(
            _edit(old="return value + value + 99", new="return value * 2"),
            "old text was not found",
            id="old-not-found",
        ),
        pytest.param(
            _edit(old="return value + value", new="return value * 2"),
            "occurs 2 times",
            id="old-not-unique",
        ),
        pytest.param(
            _edit(
                old="    return value + value\n",
                new="    return value + value\n",
            ),
            "identical to old text",
            id="no-op",
        ),
    ],
)
def test_edit_validation_rejects_protected_and_invalid_edits(
    tmp_path, edit, message
):
    engine, _project, _run = _prepared_engine(tmp_path)
    assert engine._repo is not None
    proposal = FixProposal.model_validate(
        {"plan": "Try an invalid edit", "edits": [edit]}
    )
    with pytest.raises(EditValidationError, match=message):
        engine._validate_and_build_edits(engine._repo, proposal, PROOF_PATH)
    assert (engine._repo / "pkg/calc.py").read_text(encoding="utf-8") == CALC_SOURCE


def test_edit_validation_accepts_sequential_edits_and_enforces_size(
    tmp_path, monkeypatch
):
    engine, _project, _run = _prepared_engine(tmp_path)
    assert engine._repo is not None
    proposal = FixProposal.model_validate(
        {
            "plan": "Change two lines in one file",
            "edits": [
                _edit(old="    if value > 0:\n", new="    if value >= 0:\n"),
                _edit(),
            ],
        }
    )
    changed, summaries = engine._validate_and_build_edits(
        engine._repo, proposal, PROOF_PATH
    )
    assert list(changed) == ["pkg/calc.py"]
    assert "    if value >= 0:\n" in changed["pkg/calc.py"]
    assert "        return value + value\n" in changed["pkg/calc.py"]
    assert "value + value + 1" not in changed["pkg/calc.py"]
    assert len(summaries) == 2
    assert all(item["action"] == "replace" for item in summaries)
    assert (engine._repo / "pkg/calc.py").read_text(encoding="utf-8") == CALC_SOURCE

    monkeypatch.setattr(
        engine_module, "MAX_EDIT_FILE_BYTES", len(CALC_SOURCE.encode("utf-8")) - 1
    )
    with pytest.raises(EditValidationError, match="exceeds the source size limit"):
        engine._validate_and_build_edits(engine._repo, proposal, PROOF_PATH)

    monkeypatch.setattr(
        engine_module, "MAX_EDIT_FILE_BYTES", len(CALC_SOURCE.encode("utf-8")) + 10
    )
    too_big = FixProposal.model_validate(
        {
            "plan": "Produce an oversized file",
            "edits": [
                _edit(
                    old="    return value + value\n",
                    new="    return value + value  # " + "x" * 200 + "\n",
                )
            ],
        }
    )
    with pytest.raises(EditValidationError, match="result exceeds"):
        engine._validate_and_build_edits(engine._repo, too_big, PROOF_PATH)


def test_protected_test_snapshot_detects_changes(tmp_path):
    engine, _project, _run = _prepared_engine(tmp_path)
    assert engine._repo is not None
    assert engine._adapter is not None
    original = snapshot_protected_tests(engine._repo, engine._adapter)
    assert set(original) == {"tests/test_calc.py"}
    assert original == engine._original_test_hashes
    (engine._repo / "tests" / "test_calc.py").write_text(
        "tampered\n", encoding="utf-8"
    )
    with pytest.raises(ProtectedTestError, match="Existing test file changed"):
        engine._verify_protected()


# ---------------------------------------------------------------------------
# Proof and fix outcome validation
# ---------------------------------------------------------------------------


def test_validate_proof_outcome_rules():
    proof_path = PROOF_PATH
    content = PROOF_TEST
    baseline_pass = RunAnalysis(returncode=0)
    proof_id = f"{proof_path}::test_double_positive"
    cases = [
        (
            "timeout",
            _sandbox_result(124, "...", timed_out=True),
            RunAnalysis(returncode=124),
            "",
            False,
            "timeout",
        ),
        (
            "proof passed",
            _sandbox_result(0, "3 passed in 0.01s"),
            RunAnalysis(returncode=0, passed_count=3),
            "3 passed in 0.01s",
            False,
            "proof_passed",
        ),
        (
            "syntax error",
            _sandbox_result(1, "SyntaxError: invalid syntax"),
            RunAnalysis(returncode=1, syntax_or_import_error=True),
            "SyntaxError: invalid syntax",
            False,
            "syntax_or_import_error",
        ),
        (
            "not assertion",
            _sandbox_result(1, f"FAILED {proof_id} - ValueError: boom"),
            RunAnalysis(returncode=1, failed_tests=(proof_id,)),
            f"FAILED {proof_id} - ValueError: boom",
            False,
            "not_assertion_failure",
        ),
        (
            "not proof",
            _sandbox_result(1, "FAILED tests/test_other.py::test_x - AssertionError"),
            RunAnalysis(
                returncode=1,
                failed_tests=("tests/test_other.py::test_x",),
                assertion_failure=True,
            ),
            "FAILED tests/test_other.py::test_x - AssertionError",
            False,
            "proof_not_identified",
        ),
        (
            "unrelated",
            _sandbox_result(
                1,
                f"FAILED {proof_id} - AssertionError\n"
                "FAILED tests/test_other.py::test_x - AssertionError\n",
            ),
            RunAnalysis(
                returncode=1,
                failed_tests=(proof_id, "tests/test_other.py::test_x"),
                assertion_failure=True,
            ),
            f"FAILED {proof_id} - AssertionError\n"
            "FAILED tests/test_other.py::test_x - AssertionError\n",
            False,
            "unrelated_new_failures",
        ),
        (
            "valid",
            _sandbox_result(1, _proof_failure()),
            RunAnalysis(
                returncode=1,
                failed_tests=(proof_id,),
                assertion_failure=True,
            ),
            _proof_failure(),
            True,
            "failed_as_expected",
        ),
    ]
    for label, result, analysis, output, expected_valid, expected_reason in cases:
        valid, reason = validate_proof_outcome(
            result,
            analysis,
            baseline_pass,
            proof_path,
            content,
            output,
        )
        assert (valid, reason) == (expected_valid, expected_reason), label

    # An existing baseline failure is recorded but is not a new unrelated one.
    baseline_pre_failure = RunAnalysis(
        returncode=1, failed_tests=("tests/test_old.py::test_old",)
    )
    output = (
        "FAILED tests/test_old.py::test_old - AssertionError\n"
        + _proof_failure()
    )
    analysis = RunAnalysis(
        returncode=1,
        failed_tests=("tests/test_old.py::test_old", proof_id),
        assertion_failure=True,
    )
    valid, reason = validate_proof_outcome(
        _sandbox_result(1, output),
        analysis,
        baseline_pre_failure,
        proof_path,
        content,
        output,
    )
    assert (valid, reason) == (True, "failed_as_expected")


def test_validate_fix_outcome_rules():
    proof_path = PROOF_PATH
    content = PROOF_TEST
    proof_id = f"{proof_path}::test_double_positive"
    baseline_pass = RunAnalysis(returncode=0)
    baseline_fail = RunAnalysis(
        returncode=1, failed_tests=("tests/test_old.py::test_old",)
    )
    cases = [
        (
            "timeout",
            _sandbox_result(124, "...", timed_out=True),
            RunAnalysis(returncode=124),
            baseline_pass,
            True,
            "",
            False,
            "timeout",
        ),
        (
            "syntax",
            _sandbox_result(1, "SyntaxError: invalid syntax"),
            RunAnalysis(returncode=1, syntax_or_import_error=True),
            baseline_pass,
            True,
            "SyntaxError: invalid syntax",
            False,
            "syntax_or_import_error",
        ),
        (
            "proof still fails",
            _sandbox_result(1, _proof_failure()),
            RunAnalysis(
                returncode=1,
                failed_tests=(proof_id,),
                assertion_failure=True,
            ),
            baseline_pass,
            True,
            _proof_failure(),
            False,
            "proof_still_failing",
        ),
        (
            "regression",
            _sandbox_result(
                1,
                "FAILED tests/test_calc.py::test_double_zero - AssertionError: assert 1 == 0\n",
            ),
            RunAnalysis(
                returncode=1,
                failed_tests=("tests/test_calc.py::test_double_zero",),
                assertion_failure=True,
            ),
            baseline_pass,
            True,
            "FAILED tests/test_calc.py::test_double_zero - AssertionError: assert 1 == 0\n",
            False,
            "new_failures",
        ),
        (
            "bench baseline nonzero without ids",
            _sandbox_result(1, "internal harness error"),
            RunAnalysis(returncode=1),
            baseline_pass,
            True,
            "internal harness error",
            False,
            "tests_failed",
        ),
        (
            "passed",
            _sandbox_result(0, "3 passed in 0.01s"),
            RunAnalysis(returncode=0, passed_count=3),
            baseline_pass,
            True,
            "3 passed in 0.01s",
            True,
            "passed",
        ),
        (
            "preexisting failure unchanged",
            _sandbox_result(
                1,
                "FAILED tests/test_old.py::test_old - AssertionError\n"
                "1 failed, 2 passed in 0.01s\n",
            ),
            RunAnalysis(
                returncode=1,
                failed_tests=("tests/test_old.py::test_old",),
                assertion_failure=True,
            ),
            baseline_fail,
            False,
            "FAILED tests/test_old.py::test_old - AssertionError\n1 failed, 2 passed in 0.01s\n",
            True,
            "passed",
        ),
        (
            "preexisting plus new failure",
            _sandbox_result(
                1,
                "FAILED tests/test_old.py::test_old - AssertionError\n"
                "FAILED tests/test_new.py::test_new - AssertionError\n",
            ),
            RunAnalysis(
                returncode=1,
                failed_tests=(
                    "tests/test_old.py::test_old",
                    "tests/test_new.py::test_new",
                ),
                assertion_failure=True,
            ),
            baseline_fail,
            False,
            "FAILED tests/test_old.py::test_old - AssertionError\n"
            "FAILED tests/test_new.py::test_new - AssertionError\n",
            False,
            "new_failures",
        ),
    ]
    for (
        label,
        result,
        analysis,
        baseline,
        baseline_passed,
        output,
        expected_valid,
        expected_reason,
    ) in cases:
        valid, reason = validate_fix_outcome(
            result,
            analysis,
            baseline,
            baseline_passed,
            proof_path,
            content,
            output,
        )
        assert (valid, reason) == (expected_valid, expected_reason), label


# ---------------------------------------------------------------------------
# Engine state machine with scripted model and sandbox
# ---------------------------------------------------------------------------


def test_engine_full_flow_fixes_bug_and_keeps_original_untouched(tmp_path):
    project = _make_project(tmp_path)
    original_before = snapshot_tree_digest(project)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[_fix_payload()],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(0, "3 passed in 0.02s"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox)
    result = engine.run(project, run_id="demo")
    run_dir = state / "runs" / "demo"
    repo = run_dir / "repo"

    assert result["model"] == "scripted"
    assert result["status"] == "completed"
    assert result["stop_reason"] == "all_candidates_processed"
    assert result["summary"] == {
        "fixed": 1,
        "proven_unfixed": 0,
        "guess": 0,
        "not_checked": 0,
        "proven": 1,
        "candidates": 1,
    }
    assert result["original_unchanged"] is True
    assert result["original_digest_before"] == original_before
    assert result["original_digest_after"] == original_before
    assert result["tokens"] == {
        "prompt_tokens": 30,
        "completion_tokens": 15,
        "total_tokens": 45,
        "limit": 300_000,
    }
    assert result["model_calls"] == 3
    assert result["image"] == "fake-image"
    assert sandbox.calls == ["python", "python", "python"]
    # The original project was never edited.
    assert (project / "pkg" / "calc.py").read_text(encoding="utf-8") == CALC_SOURCE
    assert not (project / "tests" / "test_autodebug_1_double-off-by-one.py").exists()
    assert snapshot_tree_digest(project) == original_before

    candidate = result["candidates"][0]
    assert candidate["title"] == "Double off by one"
    assert candidate["status"] == "fixed"
    assert candidate["reason"] is None
    assert candidate["branch"] == BRANCH_NAME
    assert candidate["proof_test_path"] == PROOF_PATH
    assert candidate["proof_commit"] is not None
    assert candidate["fix_commit"] is not None
    assert candidate["proof_attempts"][0]["status"] == "valid"
    assert candidate["proof_attempts"][0]["reason"] == "failed_as_expected"
    assert candidate["fix_attempts"][0]["status"] == "passed"
    assert candidate["fix_attempts"][0]["reason"] == "passed"
    assert candidate["proof_test_sha256"]
    # Private repo: main contains the baseline, proof test and fix commits.
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == candidate["fix_commit"]
    assert gitops.git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "3"
    branch_check = gitops.git(
        repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{BRANCH_NAME}"
    )
    assert branch_check.returncode == 0
    repo_source = (repo / "pkg" / "calc.py").read_text(encoding="utf-8")
    assert "        return value + value\n" in repo_source
    assert "value + value + 1" not in repo_source
    assert (repo / PROOF_PATH).read_text(encoding="utf-8") == PROOF_TEST
    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == EXISTING_TEST
    diff = gitops.diff_between(
        repo, result["baseline_commit"], candidate["fix_commit"]
    )
    assert "+++ b/pkg/calc.py" in diff
    assert f"+++ b/{PROOF_PATH}" in diff
    assert "+        return value + value" in diff

    # Artifacts and report.
    assert (run_dir / "run.json").is_file()
    assert (run_dir / "report.md").is_file()
    assert (run_dir / "events.jsonl").is_file()
    assert (run_dir / "calls.jsonl").is_file()
    assert (run_dir / "review.jsonl").is_file()
    stored = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert stored["summary"] == result["summary"]
    calls = [
        json.loads(line)
        for line in (run_dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [call["phase"] for call in calls] == ["review", "proof", "fix"]
    assert all(call["model"] == "scripted" for call in calls)
    assert [item["title"] for item in model.calls] == [
        "ReviewResult",
        "ProofProposal",
        "FixProposal",
    ]
    review_prompt = str(model.calls[0]["prompt"])
    proof_prompt = str(model.calls[1]["prompt"])
    fix_prompt = str(model.calls[2]["prompt"])
    assert "report every clear concrete correctness bug" in review_prompt
    assert "Respect documented input domains and invariants" in review_prompt
    assert "do not invent behavior for invalid, fractional or out-of-domain inputs" in proof_prompt
    assert "ONLY inputs allowed by the documented/evident contract" in proof_prompt
    assert "double-check every expected value in assertions" in proof_prompt
    assert "Do not repeat edits identical to an earlier attempt" in fix_prompt
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    event_types = [event["type"] for event in events]
    for expected in (
        "run_started",
        "baseline",
        "review_unit_done",
        "candidate_started",
        "proof_valid",
        "fix_success",
        "run_finished",
    ):
        assert expected in event_types
    review_records = [
        json.loads(line)
        for line in (run_dir / "review.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert len(review_records) == 1
    assert review_records[0]["bugs"][0]["title"] == "Double off by one"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    for heading in (
        "## What was wrong",
        "## What got fixed",
        "## Proof",
        "## What failed",
        "## What it couldn't check",
        "## Tokens and time",
        "## Baseline",
        "## Repository review and skipped files",
        "## Candidates",
        "## Artifacts",
    ):
        assert heading in report
    assert "**Bug 01 — Double off by one**" in report
    assert PROOF_PATH in report
    assert f"branch `{BRANCH_NAME}`" in report
    assert "- **Model calls:** 3" in report
    assert "No failures or guesses to report." in report


def test_engine_unproven_guess_deletes_branch_and_is_not_fixed(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[
            _proof_payload(),
            _proof_payload(PROOF_TEST + "\n# second attempt\n"),
        ],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(0, "3 passed in 0.01s"),
            _sandbox_result(1, "SyntaxError: invalid syntax\n"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state,
        model=model,
        sandbox=sandbox,
        proof_attempts=2,
        fix_attempts=2,
    )
    result = engine.run(project, run_id="guess")
    run_dir = state / "runs" / "guess"
    repo = run_dir / "repo"
    candidate = result["candidates"][0]
    branch = "autodebug/guess/bug-01-double-off-by-one"
    assert result["status"] == "completed"
    assert result["stop_reason"] == "all_candidates_processed"
    assert result["summary"]["guess"] == 1
    assert result["summary"]["fixed"] == 0
    assert result["summary"]["proven"] == 0
    assert candidate["status"] == "guess"
    assert candidate["reason"] == "proof_attempts_exhausted"
    assert candidate["branch"] is None
    assert candidate["deleted_branch"] == branch
    assert candidate["proof_commit"] is None
    assert candidate["fix_commit"] is None
    assert candidate["fix_attempts"] == []
    assert [item["status"] for item in candidate["proof_attempts"]] == [
        "invalid",
        "invalid",
    ]
    assert [item["reason"] for item in candidate["proof_attempts"]] == [
        "proof_passed",
        "syntax_or_import_error",
    ]
    assert len(model.calls) == 3
    assert sandbox.calls == ["python", "python", "python"]
    assert gitops.current_branch(repo) == "main"
    assert gitops.git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"
    check = gitops.git(
        repo,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/heads/{branch}",
        check=False,
    )
    assert check.returncode != 0
    assert not (repo / PROOF_PATH).exists()
    assert (repo / "pkg" / "calc.py").read_text(encoding="utf-8") == CALC_SOURCE
    assert result["original_unchanged"] is True
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "unproven guess" in report
    assert "(unconfirmed)" in report
    assert "(false alarm)" not in report
    assert "No bugs were fixed." in report
    assert "Proof attempts:" in report


def test_engine_rolls_back_regression_then_fixes(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[
            _fix_payload([_edit(new="        return value + 99")]),
            _fix_payload(),
        ],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(
                1,
                "FAILED tests/test_calc.py::test_double_zero - AssertionError: "
                "assert 99 == 0\n1 failed, 2 passed in 0.02s\n",
            ),
            _sandbox_result(0, "3 passed in 0.02s"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state,
        model=model,
        sandbox=sandbox,
        proof_attempts=2,
        fix_attempts=2,
    )
    result = engine.run(project, run_id="rollback")
    repo = state / "runs" / "rollback" / "repo"
    candidate = result["candidates"][0]
    assert candidate["status"] == "fixed"
    assert candidate["fix_commit"] is not None
    assert [item["status"] for item in candidate["fix_attempts"]] == [
        "failed",
        "passed",
    ]
    assert [item["reason"] for item in candidate["fix_attempts"]] == [
        "new_failures",
        "passed",
    ]
    assert candidate["fix_attempts"][0]["attempt"] == 1
    assert candidate["fix_attempts"][1]["attempt"] == 2
    assert len(model.calls) == 4
    assert sandbox.calls == ["python", "python", "python", "python"]
    repo_source = (repo / "pkg" / "calc.py").read_text(encoding="utf-8")
    assert "return value + 99" not in repo_source
    assert "        return value + value\n" in repo_source
    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == EXISTING_TEST
    assert result["summary"]["fixed"] == 1
    assert result["original_unchanged"] is True


def test_engine_rejects_duplicate_fix_edits_before_docker_and_continues(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[
            _fix_payload(
                [_edit(new="        return value + 10")], plan="first fix"
            ),
            _fix_payload(
                [_edit(new="        return value + 10")],
                plan="same edits with a different plan",
            ),
            _fix_payload([_edit(new="        return value + 20")], plan="new approach"),
        ],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(1, _proof_failure(message="assert 12 == 4")),
            _sandbox_result(0, "3 passed in 0.02s"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state,
        model=model,
        sandbox=sandbox,
        proof_attempts=2,
        fix_attempts=3,
    )
    result = engine.run(project, run_id="duplicate-fix")
    candidate = result["candidates"][0]
    assert candidate["status"] == "fixed"
    assert candidate["reason"] is None
    assert [item["status"] for item in candidate["fix_attempts"]] == [
        "failed",
        "duplicate_edits",
        "passed",
    ]
    assert [item["reason"] for item in candidate["fix_attempts"]] == [
        "proof_still_failing",
        "duplicate_proposal",
        "passed",
    ]
    assert [item["attempt"] for item in candidate["fix_attempts"]] == [1, 2, 3]
    assert candidate["fix_attempts"][1]["plan"] == "same edits with a different plan"
    # The duplicate was rejected before writing files or calling Docker.
    assert sandbox.calls == ["python", "python", "python", "python"]
    assert [call["title"] for call in model.calls] == [
        "ReviewResult",
        "ProofProposal",
        "FixProposal",
        "FixProposal",
        "FixProposal",
    ]
    assert "identical to an earlier fix attempt" in str(model.calls[4]["prompt"])
    events = [
        json.loads(line)
        for line in (state / "runs" / "duplicate-fix" / "events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert any(
        event.get("type") == "fix_attempt"
        and (event.get("data") or {}).get("status") == "duplicate_edits"
        and (event.get("data") or {}).get("reason") == "duplicate_proposal"
        for event in events
    )
    assert result["original_unchanged"] is True


def test_engine_exhausted_fix_is_proven_unfixed_with_branch(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[
            _fix_payload([_edit(new="        return value + 10")]),
            _fix_payload([_edit(new="        return value + 20")]),
        ],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(1, _proof_failure(message="assert 12 == 4")),
            _sandbox_result(1, _proof_failure(message="assert 22 == 4")),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state,
        model=model,
        sandbox=sandbox,
        proof_attempts=2,
        fix_attempts=2,
    )
    result = engine.run(project, run_id="unfixed")
    run_dir = state / "runs" / "unfixed"
    repo = run_dir / "repo"
    candidate = result["candidates"][0]
    branch = "autodebug/unfixed/bug-01-double-off-by-one"
    assert result["status"] == "completed"
    assert result["stop_reason"] == "all_candidates_processed"
    assert result["summary"] == {
        "fixed": 0,
        "proven_unfixed": 1,
        "guess": 0,
        "not_checked": 0,
        "proven": 1,
        "candidates": 1,
    }
    assert candidate["status"] == "proven_unfixed"
    assert candidate["reason"] == "fix_attempts_exhausted"
    assert candidate["proof_commit"] is not None
    assert candidate["fix_commit"] is None
    assert candidate["branch"] == branch
    assert [item["reason"] for item in candidate["fix_attempts"]] == [
        "proof_still_failing",
        "proof_still_failing",
    ]
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == result["baseline_commit"]
    branch_check = gitops.git(
        repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"
    )
    assert branch_check.returncode == 0
    assert gitops.git(repo, "show", f"{branch}:{PROOF_PATH}").stdout == PROOF_TEST
    assert not (repo / PROOF_PATH).exists()
    assert (repo / "pkg" / "calc.py").read_text(encoding="utf-8") == CALC_SOURCE
    assert result["original_unchanged"] is True
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "was proven by" in report
    assert "no attempted fix passed verification" in report
    assert "then passed after the fix" not in report
    assert "fix_attempts_exhausted" in report
    assert "Proof test currently fails" in report


def test_engine_max_bugs_stops_and_records_ignored_candidate(tmp_path):
    project = _make_project(
        tmp_path,
        extra={
            "pkg/more.py": (
                '"""More helpers."""\n\n\n'
                "def triple(value: int) -> int:\n"
                "    return value * 3\n"
            )
        },
    )
    model = ScriptedModel(
        reviews=[
            _review_payload(
                _bug(),
                _bug(
                    file="pkg/more.py",
                    line=5,
                    title="Triple is wrong",
                    description="Triple returns the wrong result.",
                    confidence="medium",
                ),
            )
        ],
        proofs=[_proof_payload()],
        fixes=[_fix_payload()],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(0, "3 passed in 0.02s"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox, max_bugs=1)
    result = engine.run(project, run_id="limit")
    assert result["status"] == "completed"
    assert result["stop_reason"] == "max_bugs_reached"
    assert len(result["candidates"]) == 1
    assert result["review_candidates_found"] == 2
    assert result["candidates"][0]["status"] == "fixed"
    assert result["candidates"][0]["title"] == "Double off by one"
    ignored = result["ignored_candidates"]
    assert any(
        item["file"] == "pkg/more.py"
        and item["reason"] == "max_bugs limit reached"
        for item in ignored
    )
    assert result["summary"]["fixed"] == 1
    assert [call["title"] for call in model.calls] == [
        "ReviewResult",
        "ProofProposal",
        "FixProposal",
    ]
    assert result["original_unchanged"] is True


def test_engine_token_budget_during_proof_marks_not_checked(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        usages=[(10, 10), (50, 50)],
    )
    sandbox = ScriptedSandbox([_baseline()])
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state, model=model, sandbox=sandbox, max_tokens=100
    )
    result = engine.run(project, run_id="budget-proof")
    run_dir = state / "runs" / "budget-proof"
    repo = run_dir / "repo"
    candidate = result["candidates"][0]
    branch = "autodebug/budget-proof/bug-01-double-off-by-one"
    assert result["status"] == "completed"
    assert result["stop_reason"] == "max_tokens"
    assert result["tokens"]["total_tokens"] == 120
    assert result["summary"]["not_checked"] == 1
    assert result["summary"]["proven"] == 0
    assert candidate["status"] == "not_checked"
    assert candidate["reason"] == "run stopped during proof: max_tokens"
    assert candidate["branch"] is None
    assert candidate["deleted_branch"] == branch
    assert candidate["proof_attempts"][-1]["status"] == "budget_stopped"
    assert candidate["proof_attempts"][-1]["reason"] == "max_tokens"
    assert [call["title"] for call in model.calls] == [
        "ReviewResult",
        "ProofProposal",
    ]
    assert sandbox.calls == ["python"]
    assert gitops.current_branch(repo) == "main"
    branch_check = gitops.git(
        repo,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/heads/{branch}",
        check=False,
    )
    assert branch_check.returncode != 0
    assert not (repo / PROOF_PATH).exists()
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "Stopped at the configured max_tokens limit" in report
    assert "Candidate bug 01" in report
    assert "not checked" in report
    assert result["original_unchanged"] is True


def test_engine_token_budget_during_fix_keeps_proven_unfixed(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[_fix_payload()],
        usages=[(10, 10), (20, 20), (30, 30)],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state, model=model, sandbox=sandbox, max_tokens=100
    )
    result = engine.run(project, run_id="budget-fix")
    run_dir = state / "runs" / "budget-fix"
    repo = run_dir / "repo"
    candidate = result["candidates"][0]
    branch = "autodebug/budget-fix/bug-01-double-off-by-one"
    assert result["status"] == "completed"
    assert result["stop_reason"] == "max_tokens"
    assert result["tokens"]["total_tokens"] == 120
    assert result["summary"] == {
        "fixed": 0,
        "proven_unfixed": 1,
        "guess": 0,
        "not_checked": 0,
        "proven": 1,
        "candidates": 1,
    }
    assert candidate["status"] == "proven_unfixed"
    assert candidate["reason"] == "run stopped during fix: max_tokens"
    assert candidate["proof_commit"] is not None
    assert candidate["fix_commit"] is None
    assert candidate["branch"] == branch
    assert candidate["fix_attempts"][-1]["status"] == "budget_stopped"
    assert [call["title"] for call in model.calls] == [
        "ReviewResult",
        "ProofProposal",
        "FixProposal",
    ]
    assert sandbox.calls == ["python", "python"]
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == result["baseline_commit"]
    branch_check = gitops.git(
        repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"
    )
    assert branch_check.returncode == 0
    assert gitops.git(repo, "show", f"{branch}:{PROOF_PATH}").stdout == PROOF_TEST
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "Stopped at the configured max_tokens limit" in report
    assert "was proven by" in report
    assert "run stopped during fix: max_tokens" in report


def test_engine_sandbox_unavailable_marks_couldnt_check(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel()
    sandbox = ScriptedSandbox(
        [SandboxUnavailable("Docker daemon is unavailable. Check Docker.")]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox)
    result = engine.run(project, run_id="no-docker")
    run_dir = state / "runs" / "no-docker"
    assert result["status"] == "couldnt_check"
    assert result["stop_reason"] == "sandbox_unavailable"
    assert result["baseline"]["ran"] is False
    assert result["baseline"]["reason"] == "sandbox_unavailable"
    assert "Docker daemon is unavailable" in result["baseline"]["error"]
    assert model.calls == []
    assert result["model_calls"] == 0
    assert result["summary"]["candidates"] == 0
    assert result["original_unchanged"] is True
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "## What it couldn't check" in report
    assert "Baseline tests were not run" in report
    assert "Docker daemon is unavailable" in report
    assert "No candidate bugs were selected." in report


def test_engine_unsupported_source_and_no_language_mark_couldnt_check(tmp_path):
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state, model=ScriptedModel(), sandbox=ScriptedSandbox([])
    )
    invalid = engine.run("https://example.com/owner/repo", run_id="bad-url")
    bad_run_dir = state / "runs" / "bad-url"
    assert invalid["status"] == "couldnt_check"
    assert invalid["stop_reason"] == "run_error"
    assert invalid["baseline"]["ran"] is False
    events = [
        json.loads(line)
        for line in (bad_run_dir / "events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert any(
        event["type"] == "run_error"
        and "Only a local repository folder" in event["data"]["error"]
        for event in events
    )
    report = (bad_run_dir / "report.md").read_text(encoding="utf-8")
    assert "Run verification could not complete" in report
    assert "stop reason: run_error" in report

    empty_project = tmp_path / "empty-project"
    empty_project.mkdir()
    (empty_project / "README.md").write_text("no code yet\n", encoding="utf-8")
    second = AutoDebugEngine(
        tmp_path / "state2", model=ScriptedModel(), sandbox=ScriptedSandbox([])
    )
    no_language = second.run(empty_project, run_id="no-language")
    assert no_language["status"] == "couldnt_check"
    assert no_language["stop_reason"] == "run_error"
    assert "Could not auto-detect" in (
        tmp_path / "state2" / "runs" / "no-language" / "events.jsonl"
    ).read_text(encoding="utf-8")


def test_engine_rejects_invalid_and_duplicate_run_ids(tmp_path):
    state = tmp_path / "state"
    project = _make_project(tmp_path)
    engine = AutoDebugEngine(
        state,
        model=ScriptedModel(),
        sandbox=ScriptedSandbox([_baseline()]),
    )
    with pytest.raises(ValueError, match="run_id must match"):
        engine.run(project, run_id="../bad")
    assert not state.exists()
    first = engine.run(project, run_id="dup")
    assert first["status"] == "completed"
    assert (state / "runs" / "dup").is_dir()
    with pytest.raises(ValueError, match="Run already exists"):
        engine.run(project, run_id="dup")


def test_engine_model_error_retry_is_recorded(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[ModelError("temporary model failure"), _review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[_fix_payload()],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(0, "3 passed in 0.02s"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox)
    result = engine.run(project, run_id="retry")
    run_dir = state / "runs" / "retry"
    candidate = result["candidates"][0]
    assert result["status"] == "completed"
    assert candidate["status"] == "fixed"
    assert result["model_calls"] == 4
    assert result["tokens"]["total_tokens"] == 45
    calls = [
        json.loads(line)
        for line in (run_dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [call["phase"] for call in calls] == [
        "review",
        "review",
        "proof",
        "fix",
    ]
    assert calls[0]["error"] == "temporary model failure"
    assert calls[0]["prompt_tokens"] == 0
    assert calls[1]["error"] is None
    review_meta = result["review"]["units"][0]
    assert review_meta["attempts"] == 2
    assert review_meta["status"] == "reviewed"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "- **Model calls:** 4" in report
    assert result["original_unchanged"] is True


# ---------------------------------------------------------------------------
# Scorer script
# ---------------------------------------------------------------------------


def test_score_autodebug_script_matches_truth_and_counts_false_alarms(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    run = {
        "run_id": "score-test",
        "status": "completed",
        "stop_reason": "all_candidates_processed",
        "model": "scripted",
        "adapter": {"name": "python"},
        "elapsed_seconds": 1.5,
        "tokens": {
            "prompt_tokens": 6,
            "completion_tokens": 4,
            "total_tokens": 10,
        },
        "model_calls": 2,
        "original_unchanged": True,
        "candidates": [
            {
                "index": 1,
                "title": "Discount bug",
                "file": "inventory/pricing.py",
                "line": 19,
                "status": "fixed",
                "reason": None,
            },
            {
                "index": 2,
                "title": "Guess that is wrong",
                "file": "inventory/other.py",
                "line": 1,
                "status": "guess",
                "reason": "proof_attempts_exhausted",
            },
            {
                "index": 3,
                "title": "Cart bug",
                "file": "inventory/cart.py",
                "line": 17,
                "status": "proven_unfixed",
                "reason": "fix_attempts_exhausted",
            },
            {
                "index": 4,
                "title": "Guess that matches truth",
                "file": "inventory/stock.py",
                "line": 14,
                "status": "guess",
                "reason": "proof_attempts_exhausted",
            },
            {
                "index": 5,
                "title": "Proven non-planted issue",
                "file": "inventory/unknown.py",
                "line": 1,
                "status": "proven_unfixed",
                "reason": "fix_attempts_exhausted",
            },
        ],
        "ignored_candidates": [
            {
                "file": "inventory/catalog.py",
                "line": 1,
                "title": "Ignored",
                "reason": "max_bugs limit reached",
            }
        ],
    }
    (run_dir / "run.json").write_text(json.dumps(run), encoding="utf-8")
    script = REPO_ROOT / "scripts" / "score_autodebug_run.py"
    ground = GROUND_TRUTH / "python_inventory.json"
    json_result = subprocess.run(
        [
            sys.executable,
            str(script),
            str(run_dir),
            "--ground-truth",
            str(ground),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    score = json.loads(json_result.stdout)
    assert score["found_count"] == 2
    assert score["fixed_count"] == 1
    assert score["proven_unfixed_count"] == 1
    assert score["found_ids"] == ["cart-quantity", "pricing-discount"]
    assert score["fixed_ids"] == ["pricing-discount"]
    assert score["guess_count"] == 2
    assert score["guesses_matching_ground_truth"] == ["stock-restock"]
    assert len(score["guess_false_alarms"]) == 1
    assert len(score["proven_false_alarms"]) == 1
    assert len(score["missed_ground_truth"]) == 3
    text_result = subprocess.run(
        [
            sys.executable,
            str(script),
            str(run_dir),
            "--fixture",
            "python_inventory",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Planted bugs found (proven): 2/5" in text_result.stdout
    assert "Guesses (unproven, not fixed): 2 (matching truth 1, false alarms 1)" in text_result.stdout
    assert "Proven false alarms: 1" in text_result.stdout


# ---------------------------------------------------------------------------
# Real Docker scripted smokes on the Python and TypeScript fixtures
# ---------------------------------------------------------------------------


REAL_DOCKER_CASES = [
    pytest.param(
        "python_inventory",
        {
            "file": "inventory/pricing.py",
            "line": 17,
            "title": "Discount divides by 10",
            "description": (
                "apply_discount multiplies by (100 - percent) / 10 instead of / 100."
            ),
            "confidence": "high",
        },
        (
            "from inventory.pricing import apply_discount\n"
            "\n"
            "\n"
            "def test_discount_uses_percentage():\n"
            "    assert apply_discount(100.0, 10) == 90.0\n"
        ),
        "    return round(price * (100 - percent) / 10, 2)",
        "    return round(price * (100 - percent) / 100, 2)",
        "tests/test_autodebug_1_discount-divides-by-10.py",
        "python",
        id="python",
    ),
    pytest.param(
        "typescript_shop",
        {
            "file": "src/pricing.ts",
            "line": 21,
            "title": "Discount divides by 10",
            "description": (
                "applyDiscount divides by 10 instead of 100 for the percentage."
            ),
            "confidence": "high",
        },
        (
            'import test from "node:test";\n'
            'import assert from "node:assert/strict";\n'
            "\n"
            'import { applyDiscount } from "../src/pricing";\n'
            "\n"
            'test("discount uses a percentage", () => {\n'
            "  assert.equal(applyDiscount(100, 10), 90);\n"
            "});\n"
        ),
        "  return round2((price * (100 - percent)) / 10);",
        "  return round2((price * (100 - percent)) / 100);",
        "tests/autodebug_1_discount-divides-by-10.test.ts",
        "typescript",
        id="typescript",
    ),
]


@pytest.mark.parametrize(
    "fixture_name, bug, proof_content, edit_old, edit_new, expected_proof_path, "
    "adapter_name",
    REAL_DOCKER_CASES,
)
def test_engine_real_docker_scripted_fix(
    tmp_path,
    fixture_name,
    bug,
    proof_content,
    edit_old,
    edit_new,
    expected_proof_path,
    adapter_name,
):
    if not _local_image_available(APEX_IMAGE):
        pytest.skip(f"Local Docker image {APEX_IMAGE} is unavailable")
    fixture = FIXTURES / fixture_name
    files_before = _list_files(fixture)
    model = ScriptedModel(
        reviews=[_review_payload(bug)],
        proofs=[{"plan": "Add a regression test", "test_content": proof_content}],
        fixes=[
            {
                "plan": "Use the correct percentage divisor",
                "edits": [
                    {
                        "path": bug["file"],
                        "action": "replace",
                        "old": edit_old,
                        "new": edit_new,
                    }
                ],
            }
        ],
    )
    state = tmp_path / "state"
    sandbox = AutoDebugSandbox(APEX_IMAGE, timeout=90)
    engine = AutoDebugEngine(
        state,
        model=sandbox_engine_model(model),
        model_name="scripted",
        sandbox=sandbox,
        model_timeout=120,
        test_timeout=90,
        max_seconds=300,
    )
    result = engine.run(fixture, run_id=f"live-{fixture_name}")
    run_dir = state / "runs" / f"live-{fixture_name}"
    repo = run_dir / "repo"
    assert result["status"] == "completed"
    assert result["adapter"]["name"] == adapter_name
    assert result["original_unchanged"] is True
    assert result["inventory"]["coverage_verified"] is True
    assert result["review"]["reviewed_count"] == result["review"]["unit_count"]
    assert result["review"]["unit_count"] >= 3
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate["status"] == "fixed", candidate
    assert candidate["reason"] is None
    assert candidate["proof_test_path"] == expected_proof_path
    assert candidate["proof_commit"] is not None
    assert candidate["fix_commit"] is not None
    assert candidate["proof_attempts"][-1]["status"] == "valid"
    assert candidate["proof_attempts"][-1]["reason"] == "failed_as_expected"
    assert candidate["fix_attempts"][-1]["status"] == "passed"
    assert result["summary"]["fixed"] == 1
    assert _list_files(fixture) == files_before
    assert not (fixture / "build").exists()
    repo_source = (repo / bug["file"]).read_text(encoding="utf-8")
    assert edit_new.strip() in repo_source
    assert edit_old not in repo_source
    assert (repo / expected_proof_path).is_file()
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == candidate["fix_commit"]
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "## What got fixed" in report
    assert expected_proof_path in report
    assert "Verification after fix: full test suite passed" in report


def sandbox_engine_model(model: ScriptedModel) -> ScriptedModel:
    return model
