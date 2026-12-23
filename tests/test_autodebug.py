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
    slugify,
    snapshot_protected_tests,
    validate_fix_outcome,
    validate_proof_outcome,
)
from lie.autodebug.model import ModelResponse, Usage
from lie.autodebug.models import FixProposal
from lie.autodebug.project_config import (
    PROJECT_CONFIG_SCHEMA_VERSION,
    ProjectConfigError,
    apply_project_config,
    load_project_config_file,
    validate_project_config,
    write_project_config,
)
from lie.autodebug.sandbox import (
    AutoDebugSandbox,
    SandboxError,
    SandboxResult,
    SandboxUnavailable,
)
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
        baselines: list[object] | None = None,
        usages: list[tuple[int, int]] | None = None,
    ) -> None:
        self.queues = {
            "ReviewResult": deque(reviews or []),
            "ProofProposal": deque(proofs or []),
            "FixProposal": deque(fixes or []),
            "BaselineTestsProposal": deque(baselines or []),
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


class TamperingSandbox(ScriptedSandbox):
    """Scripted sandbox that modifies an existing protected test mid-run."""

    def __init__(self, results: list[object], *, mutate_on: int) -> None:
        super().__init__(results)
        self.mutate_on = mutate_on
        self.runs = 0

    def run_tests(self, workspace: Path, adapter, root: Path | None = None):
        result = super().run_tests(workspace, adapter, root=root)
        self.runs += 1
        if self.runs == self.mutate_on:
            (workspace / "tests" / "test_calc.py").write_text(
                "def test_tampered():\n    assert False\n", encoding="utf-8"
            )
        return result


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


BASELINE_TEST_CONTENT = (
    "from pkg.calc import double\n"
    "\n"
    "\n"
    "def test_baseline_double_zero():\n"
    "    assert double(0) == 0\n"
    "\n"
    "\n"
    "def test_baseline_double_negative():\n"
    "    assert double(-2) == -4\n"
)


def _baseline_tests_payload(
    files: list[dict[str, object]] | None = None,
    plan: str = "Add passing baseline tests for existing behavior",
) -> dict[str, object]:
    return {
        "plan": plan,
        "files": list(
            files
            or [
                {
                    "path": "tests/test_baseline_calc.py",
                    "content": BASELINE_TEST_CONTENT,
                }
            ]
        ),
    }


def _make_no_test_project(tmp_path: Path) -> Path:
    project = tmp_path / "project_no_tests"
    (project / "pkg").mkdir(parents=True)
    (project / "pkg" / "__init__.py").write_text(
        '"""Fixture package."""\n', encoding="utf-8"
    )
    (project / "pkg" / "calc.py").write_text(CALC_SOURCE, encoding="utf-8")
    return project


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
        "build": [],
        "tests": ["python -m pytest -q -rA"],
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
        "build": [],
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
        "build": ["mvn -q -DskipTests test-compile"],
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
        "build": ["go build ./..."],
        "tests": ["go test -v ./..."],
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
        "build": ["cargo build --offline"],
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
        "build": ["cmake -S . -B build", "cmake --build build"],
        "tests": ["ctest --test-dir build --output-on-failure"],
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
    generic = adapter_by_name("generic")
    assert generic is not None
    assert generic.name == "generic"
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
    assert adapter.build_commands(root) == spec["build"]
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


def test_project_config_validation_loader_and_writer(tmp_path, monkeypatch):
    raw = {
        "schema_version": 1,
        "language": "python",
        "adapter": "python",
        "framework": "pytest-custom",
        "build_system": "custom-build",
        "image": "python:3.12-slim",
        "install_commands": ["python -m pip install -r requirements.txt"],
        "build_commands": ["python -m compileall pkg"],
        "test_commands": ["python -m pytest -q"],
        "environment": {"PYTHONPATH": ".:src", "CUSTOM_FLAG": "1"},
        "source_suffixes": [".PY", ".foo", ".py"],
    }
    normalized = validate_project_config(raw)
    assert normalized["schema_version"] == PROJECT_CONFIG_SCHEMA_VERSION
    assert normalized["language"] == "python"
    assert normalized["framework"] == "pytest-custom"
    assert normalized["build_system"] == "custom-build"
    assert normalized["image"] == "python:3.12-slim"
    assert normalized["install_commands"] == raw["install_commands"]
    assert normalized["build_commands"] == raw["build_commands"]
    assert normalized["test_commands"] == raw["test_commands"]
    assert normalized["environment"] == raw["environment"]
    assert normalized["source_suffixes"] == [".py", ".foo"]

    override_path = tmp_path / "override.json"
    override_path.write_text(json.dumps(raw), encoding="utf-8")
    loaded = load_project_config_file(override_path)
    assert loaded == normalized

    output = tmp_path / "project-config.json"
    write_project_config(output, normalized)
    assert (output.stat().st_mode & 0o777) == 0o600
    assert json.loads(output.read_text(encoding="utf-8")) == normalized
    assert not list(tmp_path.glob(".project-config.json.*"))

    invalid_cases = [
        ({"unknown_key": True}, "unknown project config key"),
        ({"schema_version": 2}, "unsupported project config schema_version"),
        ({"schema_version": True}, "schema_version must be the integer 1"),
        ({"schema_version": "1"}, "schema_version must be the integer 1"),
        ({"image": "-bad"}, "image must be a normal Docker image reference"),
        ({"image": "bad..image"}, "image must be a normal Docker image reference"),
        ({"image": "bad\nimage"}, "image must be a normal Docker image reference"),
        ({"install_commands": "echo hi"}, "must be a list"),
        ({"test_commands": [""]}, "must not be empty"),
        ({"test_commands": ["echo\nevil"]}, "single line"),
        ({"environment": {"1BAD": "x"}}, "invalid environment variable name"),
        ({"environment": {"GOOD": "line\nbreak"}}, "single line"),
        ({"environment": {"GOOD": 5}}, "must be a string"),
        ({"source_suffixes": []}, "non-empty list"),
        ({"source_suffixes": ["py"]}, "single leading-dot suffix"),
        ({"source_suffixes": [".py", ".py\n"]}, "single leading-dot suffix"),
        ({"language": ""}, "must not be empty"),
    ]
    for bad, message in invalid_cases:
        with pytest.raises(ProjectConfigError, match=message):
            validate_project_config(bad)
    with pytest.raises(ProjectConfigError, match="JSON object"):
        validate_project_config([])

    with pytest.raises(ProjectConfigError, match="not found"):
        load_project_config_file(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="not valid JSON"):
        load_project_config_file(broken)
    oversized = tmp_path / "oversized.json"
    oversized.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(
        "lie.autodebug.project_config.MAX_CONFIG_FILE_BYTES", 10
    )
    with pytest.raises(ProjectConfigError, match="exceeds"):
        load_project_config_file(oversized)


def test_apply_project_config_wraps_commands_environment_and_suffixes(tmp_path):
    root = _make_project(tmp_path)
    inner = adapter_by_name("python")
    assert inner is not None
    overrides = validate_project_config(
        {
            "language": "custom-python",
            "framework": "custom-framework",
            "build_system": "CustomBuild",
            "image": "custom/image:1",
            "install_commands": ["custom-install"],
            "build_commands": ["custom-build"],
            "test_commands": ["custom-test"],
            "environment": {"CUSTOM_ENV": "value"},
            "source_suffixes": [".foo"],
        }
    )
    adapter, config = apply_project_config(inner, root, overrides)
    assert adapter is not inner
    assert adapter.name == "python"
    assert adapter.display_name == "Python"
    assert adapter.language == "custom-python"
    assert adapter.framework == "custom-framework"
    assert adapter.build_system(root) == "CustomBuild"
    assert adapter.default_image == "custom/image:1"
    assert adapter.install_commands(root) == ["custom-install"]
    assert adapter.build_commands(root) == ["custom-build"]
    assert adapter.test_commands(root) == ["custom-test"]
    assert adapter.environment(root)["CUSTOM_ENV"] == "value"
    assert adapter.environment(root)["PYTHONPATH"] == "."
    assert adapter.is_source_path("src/new.foo")
    assert not adapter.is_source_path("pkg/calc.py")
    assert config == {
        "schema_version": PROJECT_CONFIG_SCHEMA_VERSION,
        "language": "custom-python",
        "adapter": "python",
        "framework": "custom-framework",
        "build_system": "CustomBuild",
        "image": "custom/image:1",
        "install_commands": ["custom-install"],
        "build_commands": ["custom-build"],
        "test_commands": ["custom-test"],
        "environment": {
            "PYTHONPATH": ".",
            "PYTHONDONTWRITEBYTECODE": "1",
            "CUSTOM_ENV": "value",
        },
        "source_suffixes": [".foo"],
    }
    assert validate_project_config(config) == config

    adapter2, config2 = apply_project_config(
        inner, root, overrides, image_override="override/image:2"
    )
    assert adapter2.default_image == "override/image:2"
    assert config2["image"] == "override/image:2"
    assert validate_project_config(config2) == config2

    plain_adapter, plain_config = apply_project_config(inner, root)
    assert plain_adapter is inner
    assert plain_config["test_commands"] == ["python -m pytest -q -rA"]
    assert plain_config["image"] == inner.default_image


def test_engine_project_config_override_generates_valid_config(tmp_path):
    project = _make_project(tmp_path)
    model = ScriptedModel()
    sandbox = ScriptedSandbox([_baseline()])
    config = {
        "language": "python",
        "framework": "custom framework",
        "build_system": "custom build",
        "image": "custom-image:1",
        "install_commands": ["custom-install"],
        "build_commands": ["custom-build"],
        "test_commands": ["custom-test"],
        "environment": {"CUSTOM_FLAG": "on"},
    }
    engine = AutoDebugEngine(
        tmp_path / "state",
        model=model,
        sandbox=sandbox,
        project_config=config,
        allow_install=True,
    )
    result = engine.run(project, run_id="config-run")
    run_dir = tmp_path / "state" / "runs" / "config-run"
    generated_path = run_dir / "project-config.json"
    generated = json.loads(generated_path.read_text(encoding="utf-8"))
    assert (generated_path.stat().st_mode & 0o777) == 0o600
    assert result["status"] == "completed"
    assert result["project_config_file"] == str(generated_path)
    assert result["project_config"] == generated
    assert validate_project_config(generated) == generated
    assert generated["language"] == "python"
    assert generated["framework"] == "custom framework"
    assert generated["build_system"] == "custom build"
    assert generated["install_commands"] == ["custom-install"]
    assert generated["build_commands"] == ["custom-build"]
    assert generated["test_commands"] == ["custom-test"]
    assert generated["environment"]["CUSTOM_FLAG"] == "on"
    # Injected sandboxes record their actual local image in the generated config.
    assert generated["image"] == "fake-image"
    assert result["image"] == "fake-image"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "## Project configuration" in report
    assert "Generated config:" in report
    assert "`custom-test`" in report
    assert "CUSTOM_FLAG" in report
    assert "- **Build system:** custom build" in report

    with pytest.raises(ProjectConfigError, match="unknown project config key"):
        AutoDebugEngine(
            tmp_path / "state-invalid",
            model=ScriptedModel(),
            sandbox=ScriptedSandbox([]),
            project_config={"bad_key": 1},
        )
    bad_engine = AutoDebugEngine(
        tmp_path / "state-adapter",
        model=ScriptedModel(),
        sandbox=ScriptedSandbox([]),
        project_config={"adapter": "ruby"},
    )
    bad = bad_engine.run(project, run_id="bad-adapter")
    assert bad["status"] == "couldnt_check"
    assert bad["stop_reason"] == "run_error"
    events = (
        tmp_path
        / "state-adapter"
        / "runs"
        / "bad-adapter"
        / "events.jsonl"
    ).read_text(encoding="utf-8")
    assert "Unsupported adapter" in events


def test_generic_adapter_detection_commands_paths_and_errors(tmp_path):
    adapter = adapter_by_name("generic")
    assert adapter is not None

    make = tmp_path / "make"
    make.mkdir()
    _write_files(
        make,
        {
            "Makefile": "build:\n\ttrue\ntest:\n\ttrue\n",
            "src/tool.zig": "pub fn main() void {}\n",
        },
    )
    assert adapter.detect(make) > 0
    assert adapter.build_system(make) == "Make"
    assert adapter.install_commands(make) == []
    assert adapter.build_commands(make) == ["make build"]
    assert adapter.test_commands(make) == ["make test"]
    assert adapter.check_available(make) is None
    assert adapter.is_source_path("src/tool.zig")
    assert adapter.is_test_path("tests/tool_test.zig")
    assert adapter.proof_test_path(make, 1, "fix-tool") == "tests/autodebug_1_fix_tool_test.zig"
    assert "make test" in adapter.proof_test_hint(make, "tests/autodebug_1_fix_tool_test.zig")

    cmake = tmp_path / "cmake"
    cmake.mkdir()
    _write_files(
        cmake,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.16)\nproject(x)\n",
            "src/main.c": "int main(void) { return 0; }\n",
        },
    )
    generic_cmake = adapter_by_name("generic")
    assert generic_cmake is not None
    assert generic_cmake.detect(cmake) > 0
    assert generic_cmake.build_system(cmake) == "CMake"
    assert generic_cmake.build_commands(cmake) == [
        "cmake -S . -B build",
        "cmake --build build",
    ]
    assert generic_cmake.test_commands(cmake) == [
        "ctest --test-dir build --output-on-failure"
    ]

    script = tmp_path / "script"
    script.mkdir()
    _write_files(
        script,
        {
            "scripts/build.sh": "#!/bin/sh\ntrue\n",
            "scripts/test.sh": "#!/bin/sh\necho '1 passed'\n",
            "src/main.sh": "echo hi\n",
        },
    )
    generic_script = adapter_by_name("generic")
    assert generic_script is not None
    assert generic_script.detect(script) > 0
    assert generic_script.build_system(script) == "script"
    assert generic_script.build_commands(script) == ["sh scripts/build.sh"]
    assert generic_script.test_commands(script) == ["sh scripts/test.sh"]

    build_only = tmp_path / "build-only"
    build_only.mkdir()
    _write_files(build_only, {"Makefile": "build:\n\ttrue\n", "lib.rb": "def x; 1; end\n"})
    generic_build = adapter_by_name("generic")
    assert generic_build is not None
    assert generic_build.detect(build_only) > 0
    assert generic_build.build_system(build_only) == "Make"
    assert generic_build.build_commands(build_only) == ["make build"]
    assert generic_build.test_commands(build_only) == []
    assert "no test command" in (generic_build.check_available(build_only) or "")

    empty = tmp_path / "empty-generic"
    empty.mkdir()
    (empty / "README.md").write_text("docs only\n", encoding="utf-8")
    generic_empty = adapter_by_name("generic")
    assert generic_empty is not None
    assert generic_empty.detect(empty) == 0
    assert "no recognized build system" in (generic_empty.check_available(empty) or "")

    failed = adapter.read_errors(
        "TAP version 13\nnot ok 1 - subtract\n  AssertionError: expected 1\n",
        1,
    )
    assert failed.failed_tests == ("subtract",)
    assert failed.passed_count == 0
    assert failed.failed_count == 1
    assert failed.assertion_failure is True
    assert failed.assertion_failed_tests == ("subtract",)
    passed = adapter.read_errors("ok 1 - add\n1..1\n", 0)
    assert passed.failed_tests == ()
    assert passed.passed_tests == ("add",)
    assert passed.passed_count == 1
    assert passed.failed_count == 0


def test_engine_explicit_generic_adapter_discovers_custom_source_suffix(tmp_path):
    project = tmp_path / "custom-generic"
    project.mkdir()
    _write_files(
        project,
        {
            "main.foo": "value = 1\n",
            "Makefile": "test:\n\ttrue\n",
        },
    )
    model = ScriptedModel(
        baselines=[
            _baseline_tests_payload(
                [
                    {
                        "path": "tests/baseline_test.foo",
                        "content": "value = 1\n",
                    }
                ]
            )
        ]
    )
    sandbox = ScriptedSandbox(
        [
            _baseline("1 passed in 0.01s"),
            _baseline("1 passed in 0.01s"),
        ]
    )
    config = validate_project_config(
        {"adapter": "generic", "test_commands": ["make test"]}
    )
    engine = AutoDebugEngine(
        tmp_path / "state",
        model=model,
        sandbox=sandbox,
        project_config=config,
    )
    result = engine.run(project, run_id="generic-custom")
    assert result["adapter"]["name"] == "generic"
    assert result["status"] == "completed"
    assert result["baseline"]["ran"] is True
    assert result["baseline_tests"]["status"] == "created"
    assert result["baseline_tests"]["files"] == ["tests/baseline_test.foo"]
    assert ".foo" in result["project_config"]["source_suffixes"]
    assert ".foo" in result["adapter"]["source_suffixes"]
    assert sandbox.calls == ["generic", "generic"]
    assert result["review"]["unit_count"] >= 1
    assert [call["title"] for call in model.calls] == [
        "BaselineTestsProposal",
        "ReviewResult",
    ]
    assert result["original_unchanged"] is True


def test_engine_generic_project_untested_without_test_command_or_runner(tmp_path):
    no_tests = tmp_path / "no-tests-rb"
    no_tests.mkdir()
    (no_tests / "lib.rb").write_text("def answer; 42; end\n", encoding="utf-8")
    sandbox = ScriptedSandbox([])
    engine = AutoDebugEngine(
        tmp_path / "state-untested",
        model=ScriptedModel(),
        sandbox=sandbox,
    )
    result = engine.run(no_tests, run_id="untested-no-command")
    run_dir = tmp_path / "state-untested" / "runs" / "untested-no-command"
    assert result["adapter"]["name"] == "generic"
    assert result["status"] == "untested"
    assert result["untested"] is True
    assert result["stop_reason"] == "untested"
    assert "no test command" in result["untested_reason"]
    assert result["baseline"]["ran"] is False
    assert result["baseline"]["reason"] == "untested"
    assert sandbox.calls == []
    assert result["original_unchanged"] is True
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "- **Untested:** yes" in report
    assert "Run marked untested" in report
    assert "Baseline not run: project marked untested." in report

    make_project = tmp_path / "make-untested"
    make_project.mkdir()
    _write_files(
        make_project,
        {
            "lib.rb": "def answer; 42; end\n",
            "test/run.rb": "puts 'ok'\n",
            "Makefile": "test:\n\truby test/run.rb\n",
        },
    )
    sandbox2 = ScriptedSandbox([_sandbox_result(127, "make: not found\n")])
    engine2 = AutoDebugEngine(
        tmp_path / "state-runner",
        model=ScriptedModel(),
        sandbox=sandbox2,
    )
    second = engine2.run(make_project, run_id="untested-runner")
    second_dir = tmp_path / "state-runner" / "runs" / "untested-runner"
    assert second["adapter"]["name"] == "generic"
    assert second["adapter"]["build_system"] == "Make"
    assert second["status"] == "untested"
    assert second["untested"] is True
    assert second["stop_reason"] == "untested"
    assert second["baseline"]["ran"] is True
    assert second["baseline"]["reason"] == "untested"
    assert sandbox2.calls == ["generic"]
    assert "could not run" in second["untested_reason"]
    assert "make: not found" in second["untested_reason"]
    assert second["original_unchanged"] is True
    report2 = (second_dir / "report.md").read_text(encoding="utf-8")
    assert "- **Untested:** yes" in report2
    assert "Run marked untested" in report2
    assert "make: not found" in report2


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
        0,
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


def test_snapshot_tree_digest_hashes_symlink_directories_without_following(tmp_path):
    root = tmp_path / "root"
    first = tmp_path / "first"
    second = tmp_path / "second"
    root.mkdir()
    first.mkdir()
    second.mkdir()
    (first / "value.txt").write_text("same\n", encoding="utf-8")
    (second / "value.txt").write_text("same\n", encoding="utf-8")
    (root / "file.txt").write_text("root\n", encoding="utf-8")
    os.symlink(first, root / "linkdir")
    initial = snapshot_tree_digest(root)
    assert snapshot_tree_digest(root) == initial

    # The digest records the link target itself and never follows directory
    # symlinks, so changing the target's contents does not change it.
    (first / "value.txt").write_text("changed\n", encoding="utf-8")
    assert snapshot_tree_digest(root) == initial

    (root / "linkdir").unlink()
    os.symlink(second, root / "linkdir")
    assert snapshot_tree_digest(root) != initial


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


def test_edit_validation_goal_mode_create_rules_and_blocked_paths(tmp_path):
    engine, _project, _run = _prepared_engine(tmp_path)
    assert engine._repo is not None
    engine.goal = "Add pkg/triple.py exposing triple(value)"
    proposal = FixProposal.model_validate(
        {
            "plan": "Create the new helper module",
            "edits": [
                {
                    "path": "pkg/triple.py",
                    "action": "create",
                    "old": "",
                    "new": "def triple(value: int) -> int:\n    return value * 3\n",
                }
            ],
        }
    )
    changed, summaries = engine._validate_and_build_edits(
        engine._repo, proposal, PROOF_PATH
    )
    assert list(changed) == ["pkg/triple.py"]
    assert changed["pkg/triple.py"] == proposal.edits[0].new
    assert summaries == [
        {
            "path": "pkg/triple.py",
            "action": "create",
            "old_chars": 0,
            "new_chars": len(proposal.edits[0].new),
        }
    ]
    assert not (engine._repo / "pkg/triple.py").exists()

    cases = [
        (
            {
                "path": "pkg/triple.py",
                "action": "create",
                "old": "old",
                "new": "new\n",
            },
            "create edits must have empty old text",
        ),
        (
            {
                "path": "pkg/triple.py",
                "action": "create",
                "old": "",
                "new": "   \n",
            },
            "new text must not be empty",
        ),
        (
            {
                "path": "config/new.py",
                "action": "create",
                "old": "",
                "new": "x = 1\n",
            },
            "not a creatable source file",
        ),
        (
            {
                "path": ".hidden/new.py",
                "action": "create",
                "old": "",
                "new": "x = 1\n",
            },
            "not a creatable source file",
        ),
        (
            {
                "path": "tests/test_new.py",
                "action": "create",
                "old": "",
                "new": "def test_x():\n    assert True\n",
            },
            "not a creatable source file",
        ),
        (
            {
                "path": "pkg/calc.py",
                "action": "create",
                "old": "",
                "new": "x = 1\n",
            },
            "not a creatable source file",
        ),
        (
            {
                "path": "pyproject.toml",
                "action": "create",
                "old": "",
                "new": "x = 1\n",
            },
            "not a creatable source file",
        ),
    ]
    for edit, message in cases:
        bad = FixProposal.model_validate({"plan": "Try blocked create", "edits": [edit]})
        with pytest.raises(EditValidationError, match=message):
            engine._validate_and_build_edits(engine._repo, bad, PROOF_PATH)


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
                assertion_failed_tests=(proof_id,),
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
                assertion_failed_tests=(proof_id,),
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
        assertion_failed_tests=(proof_id,),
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
                passed_tests=(proof_id,),
                passed_count=2,
                assertion_failure=True,
            ),
            baseline_fail,
            False,
            "FAILED tests/test_old.py::test_old - AssertionError\n1 failed, 2 passed in 0.01s\n",
            True,
            "passed",
        ),
        (
            "preexisting failure with explicit passing proof line",
            _sandbox_result(
                1,
                f"PASSED {proof_id}\n"
                "FAILED tests/test_old.py::test_old - AssertionError\n"
                "1 failed, 2 passed in 0.01s\n",
            ),
            RunAnalysis(
                returncode=1,
                failed_tests=("tests/test_old.py::test_old",),
                passed_tests=(proof_id,),
                passed_count=2,
                failed_count=1,
                assertion_failure=True,
            ),
            baseline_fail,
            False,
            f"PASSED {proof_id}\n"
            "FAILED tests/test_old.py::test_old - AssertionError\n"
            "1 failed, 2 passed in 0.01s\n",
            True,
            "passed",
        ),
        (
            "proof failure mentioned on failure line with other failed ids",
            _sandbox_result(1, _proof_failure()),
            RunAnalysis(
                returncode=1,
                failed_tests=("tests/test_old.py::test_old",),
                passed_count=1,
                assertion_failure=True,
            ),
            baseline_fail,
            False,
            _proof_failure(),
            False,
            "proof_still_failing",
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
    assert "No attempted fix passed verification" in report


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
    assert len(result["candidates"]) == 2
    assert result["review_candidates_found"] == 2
    assert result["candidates"][0]["status"] == "fixed"
    assert result["candidates"][0]["title"] == "Double off by one"
    assert result["candidates"][1]["status"] == "not_checked"
    assert result["candidates"][1]["reason"] == "run stopped: max_bugs_reached"
    assert result["ignored_candidates"] == []
    assert result["summary"] == {
        "fixed": 1,
        "proven_unfixed": 0,
        "guess": 0,
        "not_checked": 1,
        "proven": 1,
        "candidates": 2,
    }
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


def test_engine_bootstraps_baseline_tests_then_protects_and_commits_them(tmp_path):
    project = _make_no_test_project(tmp_path)
    invalid_files = _baseline_tests_payload(
        [
            {
                "path": "tests/../test_baseline_calc.py",
                "content": BASELINE_TEST_CONTENT,
            }
        ],
        plan="unsafe path",
    )
    model = ScriptedModel(
        baselines=[invalid_files, _baseline_tests_payload()],
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[_fix_payload()],
    )
    sandbox = ScriptedSandbox(
        [
            _sandbox_result(0, "2 passed in 0.01s"),
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(0, "3 passed in 0.02s"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox)
    result = engine.run(project, run_id="bootstrap-ok")
    run_dir = state / "runs" / "bootstrap-ok"
    repo = run_dir / "repo"
    baseline_tests = result["baseline_tests"]
    assert baseline_tests["status"] == "created"
    assert baseline_tests["files"] == ["tests/test_baseline_calc.py"]
    assert baseline_tests["commit"]
    assert baseline_tests["reason"] is None
    assert [item["status"] for item in baseline_tests["attempts"]] == [
        "invalid_files",
        "passed",
    ]
    assert "unsafe test path" in baseline_tests["attempts"][0]["error"]
    assert baseline_tests["attempts"][1]["files"] == ["tests/test_baseline_calc.py"]

    assert result["status"] == "completed"
    assert result["stop_reason"] == "all_candidates_processed"
    candidate = result["candidates"][0]
    assert candidate["status"] == "fixed"
    assert candidate["proof_test_path"] == PROOF_PATH
    assert result["original_unchanged"] is True
    assert [call["title"] for call in model.calls] == [
        "BaselineTestsProposal",
        "BaselineTestsProposal",
        "ReviewResult",
        "ProofProposal",
        "FixProposal",
    ]
    calls = [
        json.loads(line)
        for line in (run_dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [call["phase"] for call in calls] == [
        "baseline_tests",
        "baseline_tests",
        "review",
        "proof",
        "fix",
    ]
    assert sandbox.calls == ["python", "python", "python", "python"]
    assert (
        (repo / "tests" / "test_baseline_calc.py").read_text(encoding="utf-8")
        == BASELINE_TEST_CONTENT
    )
    assert (repo / "tests" / "test_calc.py").exists() is False
    assert (repo / PROOF_PATH).read_text(encoding="utf-8") == PROOF_TEST
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == candidate["fix_commit"]
    assert gitops.git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "4"
    subjects = gitops.git(
        repo, "log", "--reverse", "--format=%s", "main"
    ).stdout.splitlines()
    assert subjects == [
        "chore(auto-debug): baseline snapshot",
        "test(auto-debug): add baseline tests",
        f"test(auto-debug): add failing proof for bug 01 {candidate['slug']}",
        f"fix(auto-debug): resolve bug 01 {candidate['slug']}",
    ]
    # Bootstrapped tests were registered as protected originals.
    assert "tests/test_baseline_calc.py" in engine._original_test_hashes
    assert "tests/test_baseline_calc.py" in engine._baseline_tests_paths
    assert engine._original_test_hashes["tests/test_baseline_calc.py"]

    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        event["type"] == "baseline_tests_added"
        and event["data"]["files"] == ["tests/test_baseline_calc.py"]
        for event in events
    )
    assert any(
        event["type"] == "baseline_tests_attempt"
        and event["data"]["status"] == "invalid_files"
        for event in events
    )
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "Baseline tests were created before review: tests/test_baseline_calc.py" in report
    assert "Baseline test creation attempts:" not in report


def test_engine_baseline_test_bootstrap_failure_is_recorded_not_created(tmp_path):
    project = _make_no_test_project(tmp_path)
    invalid_files = _baseline_tests_payload(
        [
            {
                "path": "/tmp/escape.py",
                "content": BASELINE_TEST_CONTENT,
            }
        ],
        plan="absolute path",
    )
    model = ScriptedModel(baselines=[invalid_files, _baseline_tests_payload()])
    sandbox = ScriptedSandbox(
        [
            _sandbox_result(
                1,
                "FAILED tests/test_baseline_calc.py::test_fails_on_current_code - AssertionError\n"
                "1 failed, 1 passed in 0.01s\n",
            ),
            _baseline(),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox)
    result = engine.run(project, run_id="bootstrap-failed")
    run_dir = state / "runs" / "bootstrap-failed"
    repo = run_dir / "repo"
    baseline_tests = result["baseline_tests"]
    assert baseline_tests["status"] == "not_created"
    assert baseline_tests["reason"] == "baseline_tests_not_created"
    assert baseline_tests["files"] == []
    assert baseline_tests["commit"] is None
    assert [item["status"] for item in baseline_tests["attempts"]] == [
        "invalid_files",
        "failed",
    ]
    assert baseline_tests["attempts"][0].get("reason") is None
    assert "unsafe test path" in baseline_tests["attempts"][0]["error"]
    assert baseline_tests["attempts"][1]["reason"] == "tests_failed"
    assert "test_fails_on_current_code" in (
        baseline_tests["attempts"][1]["result"]["analysis"]["failed_tests"][0]
    )
    assert result["status"] == "completed"
    assert result["stop_reason"] == "no_bugs_found"
    assert result["baseline"]["ran"] is True
    assert result["review"]["reviewed_count"] == 1
    assert result["candidates"] == []
    assert sandbox.calls == ["python", "python"]
    assert [call["title"] for call in model.calls] == [
        "BaselineTestsProposal",
        "BaselineTestsProposal",
        "ReviewResult",
    ]
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == result["baseline_commit"]
    assert gitops.git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"
    assert not (repo / "tests" / "test_baseline_calc.py").exists()
    assert not (repo / "tests").exists()
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        event["type"] == "baseline_tests_not_added"
        and event["data"]["reason"] == "baseline_tests_not_created"
        and event["data"]["attempts"] == 2
        for event in events
    )
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "Baseline tests were not created: baseline_tests_not_created" in report
    assert "Baseline test creation attempts:" in report
    assert "#1 invalid_files" in report
    assert "#2 tests_failed" in report
    assert "Baseline tests were created" not in report


def test_engine_goal_mode_replaces_source_without_review(tmp_path):
    project = _make_project(tmp_path)
    goal = "Fix double so positive values return twice the value without the extra one."
    model = ScriptedModel(proofs=[_proof_payload()], fixes=[_fix_payload()])
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(0, "3 passed in 0.02s"),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox, goal=goal)
    result = engine.run(project, run_id="goal-replace")
    run_dir = state / "runs" / "goal-replace"
    repo = run_dir / "repo"
    assert result["mode"] == "goal"
    assert result["goal"] == goal
    assert result["status"] == "completed"
    assert result["stop_reason"] == "all_candidates_processed"
    assert result["original_unchanged"] is True
    assert result["review"] == {
        "unit_count": 0,
        "reviewed_count": 0,
        "failed_count": 0,
        "units": [],
        "modules": ["pkg"],
    }
    assert result["review_candidates_found"] == 1
    candidate = result["candidates"][0]
    assert candidate["mode"] == "goal"
    assert candidate["file"] == "pkg/calc.py"
    assert candidate["line"] == 1
    assert candidate["title"] == goal
    assert candidate["description"] == goal
    assert candidate["confidence"] == "high"
    assert candidate["status"] == "fixed"
    assert candidate["proof_attempts"][0]["status"] == "valid"
    assert candidate["proof_attempts"][0]["reason"] == "failed_as_expected"
    assert candidate["fix_attempts"][0]["status"] == "passed"
    assert candidate["fix_attempts"][0]["reason"] == "passed"
    assert [call["title"] for call in model.calls] == [
        "ProofProposal",
        "FixProposal",
    ]
    assert all(call["title"] != "ReviewResult" for call in model.calls)
    proof_prompt = str(model.calls[0]["prompt"])
    fix_prompt = str(model.calls[1]["prompt"])
    assert "goal mode" in proof_prompt
    assert "missing-feature error" in proof_prompt
    assert goal in proof_prompt
    assert "GOAL-MODE feature request" in fix_prompt
    assert goal in fix_prompt
    assert "Create new source files" in fix_prompt
    calls = [
        json.loads(line)
        for line in (run_dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [call["phase"] for call in calls] == ["proof", "fix"]
    assert sandbox.calls == ["python", "python", "python"]
    assert "        return value + value\n" in (
        repo / "pkg" / "calc.py"
    ).read_text(encoding="utf-8")
    assert gitops.head(repo) == candidate["fix_commit"]
    stored = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert stored["mode"] == "goal"
    assert stored["goal"] == goal
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert f"- **Goal mode:** {goal}" in report
    assert "GOAL-MODE" not in report


def test_engine_goal_mode_missing_feature_import_proof_and_source_create(tmp_path):
    project = _make_project(tmp_path)
    goal = "Add a new module pkg/triple.py exposing triple(value) that returns three times value."
    title = " ".join(goal.split())[:120]
    slug = slugify(title)
    proof_path = f"tests/test_autodebug_1_{slug}.py"
    triple_content = "def triple(value: int) -> int:\n    return value * 3\n"
    proof_content = (
        "from pkg.triple import triple\n"
        "\n"
        "\n"
        "def test_triple_positive():\n"
        "    assert triple(3) == 9\n"
    )
    import_error_output = (
        f"ERROR collecting {proof_path}\n"
        f"ImportError while importing test module '{proof_path}'.\n"
        "ModuleNotFoundError: No module named 'pkg.triple'\n"
    )
    fixed_output = (
        f"PASSED {proof_path}::test_triple_positive\n"
        "PASSED tests/test_calc.py::test_double_zero\n"
        "PASSED tests/test_calc.py::test_double_negative\n"
        "3 passed in 0.01s\n"
    )
    model = ScriptedModel(
        proofs=[
            {"plan": "Test the requested triple helper", "test_content": proof_content}
        ],
        fixes=[
            {
                "plan": "Create the requested triple helper module",
                "edits": [
                    {
                        "path": "pkg/triple.py",
                        "action": "create",
                        "old": "",
                        "new": triple_content,
                    }
                ],
            }
        ],
    )
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, import_error_output),
            _sandbox_result(0, fixed_output),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox, goal=goal)
    result = engine.run(project, run_id="goal-create")
    run_dir = state / "runs" / "goal-create"
    repo = run_dir / "repo"
    candidate = result["candidates"][0]
    assert result["mode"] == "goal"
    assert result["status"] == "completed"
    assert candidate["proof_test_path"] == proof_path
    assert candidate["status"] == "fixed"
    proof_attempt = candidate["proof_attempts"][0]
    assert proof_attempt["status"] == "valid"
    assert proof_attempt["reason"] == "failed_as_expected"
    analysis = proof_attempt["result"]["analysis"]
    assert analysis["syntax_or_import_error"] is True
    assert analysis["failed_tests"] == []
    assert analysis["error_tests"] == [proof_path]
    assert analysis["failed_count"] is None
    fix_attempt = candidate["fix_attempts"][0]
    assert fix_attempt["status"] == "passed"
    assert fix_attempt["reason"] == "passed"
    assert fix_attempt["edits"] == [
        {
            "path": "pkg/triple.py",
            "action": "create",
            "old_chars": 0,
            "new_chars": len(triple_content),
        }
    ]
    assert [call["title"] for call in model.calls] == [
        "ProofProposal",
        "FixProposal",
    ]
    assert "pkg/triple.py" in str(model.calls[0]["prompt"])
    assert goal in str(model.calls[1]["prompt"])
    assert (repo / "pkg" / "triple.py").read_text(encoding="utf-8") == triple_content
    assert (repo / proof_path).read_text(encoding="utf-8") == proof_content
    assert (repo / "pkg" / "calc.py").read_text(encoding="utf-8") == CALC_SOURCE
    assert gitops.head(repo) == candidate["fix_commit"]
    assert (
        gitops.git(repo, "show", f"{candidate['fix_commit']}:pkg/triple.py").stdout
        == triple_content
    )
    assert gitops.git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "3"
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert f"- **Goal mode:** {goal}" in report
    assert "failed on the original code (assertion failure)" not in report
    assert "failed on the original code because the requested functionality" in report
    assert "then passed after the fix" in report
    assert "pkg/triple.py" in report


def test_engine_current_baseline_updates_after_fix_and_rejects_later_regression(tmp_path):
    project = _make_project(
        tmp_path,
        extra={
            "pkg/extra.py": (
                '"""Extra helpers."""\n'
                "\n"
                "\n"
                "def increment(value: int) -> int:\n"
                '    """Return value plus one."""\n'
                "    return value + 2\n"
            ),
            "tests/test_legacy.py": (
                "def test_legacy_broken():\n"
                "    assert False\n"
            ),
        },
    )
    proof2_content = (
        "from pkg.extra import increment\n"
        "\n"
        "\n"
        "def test_increment_positive():\n"
        "    assert increment(2) == 3\n"
    )
    proof2_path = "tests/test_autodebug_2_increment-off-by-one.py"
    baseline_output = (
        "FAILED tests/test_legacy.py::test_legacy_broken - AssertionError\n"
        "1 failed, 2 passed in 0.01s\n"
    )
    fix1_output = (
        f"PASSED {PROOF_PATH}::test_double_positive\n"
        "3 passed in 0.01s\n"
    )
    fix2_regression_output = (
        f"PASSED {proof2_path}::test_increment_positive\n"
        "PASSED tests/test_calc.py::test_double_zero\n"
        "FAILED tests/test_legacy.py::test_legacy_broken - AssertionError\n"
        "1 failed, 2 passed in 0.01s\n"
    )
    model = ScriptedModel(
        reviews=[
            _review_payload(
                _bug(confidence="high"),
                _bug(
                    file="pkg/extra.py",
                    line=6,
                    title="Increment off by one",
                    description="increment adds two instead of one.",
                    confidence="high",
                ),
            )
        ],
        proofs=[
            _proof_payload(),
            {"plan": "Test increment", "test_content": proof2_content},
        ],
        fixes=[
            _fix_payload(),
            _fix_payload(
                [
                    _edit(
                        old="    return value + 2\n",
                        new="    return value + 1\n",
                        path="pkg/extra.py",
                    )
                ]
            ),
        ],
    )
    sandbox = ScriptedSandbox(
        [
            _sandbox_result(1, baseline_output),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(0, fix1_output),
            _sandbox_result(
                1,
                _proof_failure(
                    proof_path=proof2_path,
                    test_name="test_increment_positive",
                ),
            ),
            _sandbox_result(1, fix2_regression_output),
        ]
    )
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state,
        model=model,
        sandbox=sandbox,
        proof_attempts=1,
        fix_attempts=1,
    )
    result = engine.run(project, run_id="baseline-update")
    run_dir = state / "runs" / "baseline-update"
    first, second = result["candidates"]
    assert first["file"] == "pkg/calc.py"
    assert first["status"] == "fixed"
    assert second["file"] == "pkg/extra.py"
    assert second["status"] == "proven_unfixed"
    assert second["reason"] == "fix_attempts_exhausted"
    assert second["proof_test_path"] == proof2_path
    assert second["proof_attempts"][0]["status"] == "valid"
    assert second["fix_attempts"][0]["status"] == "failed"
    assert second["fix_attempts"][0]["reason"] == "new_failures"
    assert second["fix_attempts"][0]["result"]["analysis"]["failed_tests"] == [
        "tests/test_legacy.py::test_legacy_broken"
    ]
    assert result["baseline"]["analysis"]["failed_tests"] == [
        "tests/test_legacy.py::test_legacy_broken"
    ]
    current = result["current_baseline"]
    assert current["ran"] is True
    assert current["candidate_index"] == 1
    assert current["fix_commit"] == first["fix_commit"]
    assert current["analysis"]["failed_tests"] == []
    assert current["analysis"]["passed_count"] == 3
    assert sandbox.calls == ["python"] * 5
    assert gitops.head(run_dir / "repo") == first["fix_commit"]
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert (
        f"Current baseline after verified fix commit `{first['fix_commit']}`"
        in report
    )
    assert "Existing failing tests: tests/test_legacy.py::test_legacy_broken" in report
    assert "was proven by" in report
    assert "fix_attempts_exhausted" in report


@pytest.mark.parametrize("phase", ["proof", "fix"])
def test_engine_sandbox_unavailable_during_candidate_marks_couldnt_check(
    tmp_path, phase
):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[_fix_payload()],
    )
    if phase == "proof":
        results: list[object] = [
            _baseline(),
            SandboxUnavailable("Docker lost during proof"),
        ]
    else:
        results = [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            SandboxUnavailable("Docker lost during fix"),
        ]
    sandbox = ScriptedSandbox(results)
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state,
        model=model,
        sandbox=sandbox,
        proof_attempts=1,
        fix_attempts=1,
    )
    result = engine.run(project, run_id=f"unavailable-{phase}")
    run_dir = state / "runs" / f"unavailable-{phase}"
    repo = run_dir / "repo"
    candidate = result["candidates"][0]
    expected_branch = (
        f"autodebug/unavailable-{phase}/bug-01-double-off-by-one"
    )
    assert result["status"] == "couldnt_check"
    assert result["stop_reason"] == "sandbox_unavailable"
    assert result["original_unchanged"] is True
    assert sandbox.calls == ["python"] * (2 if phase == "proof" else 3)
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == result["baseline_commit"]
    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == EXISTING_TEST
    if phase == "proof":
        assert candidate["status"] == "not_checked"
        assert candidate["reason"] == (
            "Docker unavailable during proof: Docker lost during proof"
        )
        assert candidate["proof_attempts"][-1]["status"] == "sandbox_unavailable"
        assert candidate["proof_commit"] is None
        assert candidate["fix_attempts"] == []
        assert candidate["branch"] is None
        assert candidate["deleted_branch"] == expected_branch
        assert gitops.git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"
        branch_check = gitops.git(
            repo,
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/heads/{expected_branch}",
            check=False,
        )
        assert branch_check.returncode != 0
        assert not (repo / PROOF_PATH).exists()
    else:
        assert candidate["status"] == "proven_unfixed"
        assert candidate["reason"] == (
            "Docker unavailable during fix: Docker lost during fix"
        )
        assert candidate["proof_commit"] is not None
        assert candidate["fix_commit"] is None
        assert candidate["fix_attempts"][-1]["status"] == "sandbox_unavailable"
        assert candidate["branch"] == expected_branch
        assert gitops.git(
            repo, "show", f"{expected_branch}:{PROOF_PATH}"
        ).stdout == PROOF_TEST
        assert not (repo / PROOF_PATH).exists()
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        event["type"] == "sandbox_unavailable"
        and event["data"].get("phase") == phase
        and "Docker lost" in event["data"].get("error", "")
        for event in events
    )
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert (
        "Run verification could not complete (stop reason: sandbox_unavailable)."
        in report
    )
    assert f"Docker unavailable during {phase}" in report
    assert "Docker lost during" in report
    assert "- **Status:** couldnt_check" in report


@pytest.mark.parametrize("phase", ["proof", "fix"])
def test_engine_protected_test_tampering_during_candidate_marks_couldnt_check(
    tmp_path, phase
):
    project = _make_project(tmp_path)
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
        fixes=[_fix_payload()],
    )
    if phase == "proof":
        results: list[object] = [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
        ]
        sandbox = TamperingSandbox(results, mutate_on=2)
    else:
        results = [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
            _sandbox_result(0, "3 passed in 0.01s"),
        ]
        sandbox = TamperingSandbox(results, mutate_on=3)
    state = tmp_path / "state"
    engine = AutoDebugEngine(
        state,
        model=model,
        sandbox=sandbox,
        proof_attempts=1,
        fix_attempts=1,
    )
    result = engine.run(project, run_id=f"tamper-{phase}")
    run_dir = state / "runs" / f"tamper-{phase}"
    repo = run_dir / "repo"
    candidate = result["candidates"][0]
    expected_branch = f"autodebug/tamper-{phase}/bug-01-double-off-by-one"
    assert result["status"] == "couldnt_check"
    assert result["stop_reason"] == "protected_test_violation"
    assert result["original_unchanged"] is True
    assert sandbox.calls == ["python"] * (2 if phase == "proof" else 3)
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == result["baseline_commit"]
    assert (repo / "tests" / "test_calc.py").read_text(encoding="utf-8") == EXISTING_TEST
    assert not (repo / PROOF_PATH).exists()
    if phase == "proof":
        assert candidate["status"] == "not_checked"
        assert candidate["reason"].startswith("protected test violation:")
        assert "Existing test file changed" in candidate["reason"]
        assert candidate["proof_commit"] is None
        assert candidate["fix_attempts"] == []
        assert candidate["branch"] is None
        assert candidate["deleted_branch"] == expected_branch
        branch_check = gitops.git(
            repo,
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/heads/{expected_branch}",
            check=False,
        )
        assert branch_check.returncode != 0
    else:
        assert candidate["status"] == "proven_unfixed"
        assert candidate["reason"].startswith("fix could not be committed:")
        assert "Existing test file changed" in candidate["reason"]
        assert candidate["proof_commit"] is not None
        assert candidate["fix_commit"] is None
        assert candidate["fix_attempts"][-1]["status"] == "commit_error"
        assert candidate["fix_attempts"][-1]["error"]
        assert candidate["branch"] == expected_branch
        assert gitops.git(
            repo, "show", f"{expected_branch}:{PROOF_PATH}"
        ).stdout == PROOF_TEST
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    protected_events = [
        event for event in events if event["type"] == "protected_test_violation"
    ]
    assert protected_events
    assert any(
        event["data"].get("index") == 1
        and "Existing test file changed" in event["data"].get("error", "")
        for event in protected_events
    )
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert (
        "Run verification could not complete (stop reason: protected_test_violation)."
        in report
    )
    assert "protected_test_violation" in report
    assert "Existing test file changed" in report
    assert "- **Status:** couldnt_check" in report


def test_engine_all_review_units_failed_marks_couldnt_check(tmp_path):
    project = _make_project(
        tmp_path,
        extra={
            "other/mod.py": (
                '"""Another module."""\n\n\n'
                "def answer() -> int:\n"
                "    return 42\n"
            )
        },
    )
    model = ScriptedModel(
        reviews=[
            ModelError("review unit unavailable"),
            "{not valid json",
            ModelError("second review unit down"),
            ModelError("second still down"),
        ]
    )
    sandbox = ScriptedSandbox([_baseline()])
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox)
    result = engine.run(project, run_id="all-review-failed")
    run_dir = state / "runs" / "all-review-failed"
    repo = run_dir / "repo"
    review = result["review"]
    assert result["status"] == "couldnt_check"
    assert result["stop_reason"] == "all_review_units_failed"
    assert result["original_unchanged"] is True
    assert review["unit_count"] == 2
    assert review["reviewed_count"] == 0
    assert review["failed_count"] == 2
    assert [unit["module"] for unit in review["units"]] == ["other", "pkg"]
    assert [unit["status"] for unit in review["units"]] == ["failed", "failed"]
    assert review["units"][0]["reason"]
    assert review["units"][0]["reason"] != "review unit unavailable"
    assert review["units"][1]["reason"] == "second still down"
    assert result["review_candidates_found"] == 0
    assert result["candidates"] == []
    assert result["summary"] == {
        "fixed": 0,
        "proven_unfixed": 0,
        "guess": 0,
        "not_checked": 0,
        "proven": 0,
        "candidates": 0,
    }
    assert sandbox.calls == ["python"]
    assert [call["title"] for call in model.calls] == ["ReviewResult"] * 4
    records = [
        json.loads(line)
        for line in (run_dir / "review.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [record["unit_index"] for record in records] == [1, 2]
    assert all(record["status"] == "failed" for record in records)
    events = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    failed_events = [event for event in events if event["type"] == "review_unit_failed"]
    assert [event["data"]["unit_index"] for event in failed_events] == [1, 2]
    assert any(
        event["type"] == "review_unit_model_error"
        and event["data"]["unit_index"] == 1
        and event["data"]["attempt"] == 1
        for event in events
    )
    assert any(
        event["type"] == "review_unit_invalid_output"
        and event["data"]["unit_index"] == 1
        and event["data"]["attempt"] == 2
        for event in events
    )
    assert gitops.current_branch(repo) == "main"
    assert gitops.head(repo) == result["baseline_commit"]
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "- **Status:** couldnt_check" in report
    assert "- **Stop reason:** all_review_units_failed" in report
    assert (
        "Run verification could not complete (stop reason: all_review_units_failed)."
        in report
    )
    assert "Review unit 1 (`other`) failed:" in report
    assert "Review unit 2 (`pkg`) failed:" in report
    assert "second still down" in report
    assert "No candidate bugs were selected." in report


def test_sandbox_image_validation_commands_order_and_environment(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    assert AutoDebugSandbox("python:3.12-slim").image == "python:3.12-slim"
    assert AutoDebugSandbox("registry.example.com:5000/ns/img:1").image == (
        "registry.example.com:5000/ns/img:1"
    )
    for bad_image in (
        "",
        "-bad",
        "bad..image",
        "bad//image",
        "bad image",
        "bad\nimage",
        None,
        5,
    ):
        with pytest.raises(ValueError, match="Unsupported Docker image name"):
            AutoDebugSandbox(bad_image)
    with pytest.raises(ValueError, match="Sandbox timeout must be positive"):
        AutoDebugSandbox("python:3.12-slim", timeout=0)

    base_adapter = adapter_by_name("python")
    assert base_adapter is not None
    adapter, _ = apply_project_config(
        base_adapter,
        project,
        {
            "install_commands": ["install-step"],
            "build_commands": ["build-step"],
            "test_commands": ["test-step"],
            "environment": {"CUSTOM_FLAG": "yes"},
        },
    )
    captured: list[dict[str, object]] = []

    def fake_run(self, workspace, commands, environment, *, install_ran):
        captured.append(
            {
                "workspace": workspace,
                "commands": list(commands),
                "environment": dict(environment),
                "install_ran": install_ran,
                "image": self.image,
                "allow_install": self.allow_install,
            }
        )
        return _sandbox_result(0, "ok")

    with monkeypatch.context() as patch:
        patch.setattr(AutoDebugSandbox, "_run", fake_run)
        no_install = AutoDebugSandbox("python:3.12-slim", allow_install=False)
        result = no_install.run_tests(project, adapter)
        assert result.returncode == 0
        assert captured[-1]["image"] == "python:3.12-slim"
        assert captured[-1]["workspace"] == project
        assert captured[-1]["commands"] == ["build-step", "test-step"]
        assert captured[-1]["install_ran"] is False
        env = captured[-1]["environment"]
        assert env["CUSTOM_FLAG"] == "yes"
        assert env["PYTHONPATH"] == "."
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"

        with_install = AutoDebugSandbox("python:3.12-slim", allow_install=True)
        with_install.run_tests(project, adapter)
        assert captured[-1]["commands"] == [
            "install-step",
            "build-step",
            "test-step",
        ]
        assert captured[-1]["install_ran"] is True
        assert captured[-1]["allow_install"] is True

        no_install_adapter, _ = apply_project_config(
            base_adapter,
            project,
            {
                "install_commands": [],
                "build_commands": ["build-step"],
                "test_commands": ["test-step"],
            },
        )
        with_install.run_tests(project, no_install_adapter)
        assert captured[-1]["commands"] == ["build-step", "test-step"]
        assert captured[-1]["install_ran"] is False

        empty_adapter, _ = apply_project_config(
            base_adapter, project, {"test_commands": []}
        )
        with pytest.raises(
            SandboxError, match="Python adapter produced no test command"
        ):
            no_install.run_tests(project, empty_adapter)

    # Container environment merging and validation, exercised without Docker.
    merged = AutoDebugSandbox._container_environment({"CUSTOM_FLAG": "yes"})
    assert merged["HOME"] == "/tmp"
    assert merged["CI"] == "1"
    assert merged["PYTHONUNBUFFERED"] == "1"
    assert merged["CUSTOM_FLAG"] == "yes"
    with pytest.raises(SandboxError, match="Protected environment variable override rejected"):
        AutoDebugSandbox._container_environment({"PATH": "/custom/bin"})
    for bad_key in ("1BAD", "BAD-KEY", "BAD KEY", 1):
        with pytest.raises(SandboxError, match="Unsupported environment variable name"):
            AutoDebugSandbox._container_environment({bad_key: "value"})
    for bad_value in (5, "line\nbreak", "carriage\rreturn", "nul\x00byte", "x" * 4001):
        with pytest.raises(SandboxError, match="Unsupported environment value"):
            AutoDebugSandbox._container_environment({"GOOD": bad_value})

    # _run validates environment before invoking preflight or Docker commands.
    monkeypatch.setattr("lie.autodebug.sandbox.docker_host", lambda: "fake-host")
    sandbox = AutoDebugSandbox("python:3.12-slim")
    with pytest.raises(SandboxError, match="Unsupported environment variable name"):
        sandbox._run(project, ["test-step"], {"1BAD": "x"}, install_ran=False)
    with pytest.raises(SandboxError, match="Unsupported environment value"):
        sandbox._run(project, ["test-step"], {"GOOD": "a\nb"}, install_ran=False)
    monkeypatch.undo()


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
    assert score["mode"] == "review"
    assert score["goal"] is None
    assert score["untested"] is False
    assert score["untested_reason"] is None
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
    assert "Untested: no" in text_result.stdout
    assert "Goal mode:" not in text_result.stdout


def test_score_autodebug_script_renders_untested_and_goal_mode(tmp_path):
    run_dir = tmp_path / "goal-run"
    run_dir.mkdir()
    run = {
        "run_id": "goal-untested",
        "status": "untested",
        "stop_reason": "untested",
        "model": "scripted",
        "adapter": {"name": "generic"},
        "mode": "goal",
        "goal": "Add a fizzbuzz module",
        "untested": True,
        "untested_reason": "make: not found in the local Docker image",
        "elapsed_seconds": 0.25,
        "tokens": {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 30,
        },
        "model_calls": 2,
        "original_unchanged": True,
        "candidates": [],
    }
    (run_dir / "run.json").write_text(json.dumps(run), encoding="utf-8")
    ground = tmp_path / "ground.json"
    ground.write_text(
        json.dumps({"fixture": "unseen_goal", "bugs": []}), encoding="utf-8"
    )
    script = REPO_ROOT / "scripts" / "score_autodebug_run.py"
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
    assert score["mode"] == "goal"
    assert score["goal"] == "Add a fizzbuzz module"
    assert score["untested"] is True
    assert score["untested_reason"] == "make: not found in the local Docker image"
    assert score["status"] == "untested"
    assert score["found_count"] == 0
    assert score["candidates"] == []
    text_result = subprocess.run(
        [
            sys.executable,
            str(script),
            str(run_dir),
            "--ground-truth",
            str(ground),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out = text_result.stdout
    assert "Run: status=untested stop=untested" in out
    assert "Untested: yes — make: not found in the local Docker image" in out
    assert "Goal mode: Add a fizzbuzz module" in out
    assert "Planted bugs found (proven): 0/0" in out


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
    project_config = None
    if adapter_name == "typescript":
        # This frozen local image carries tsc under /opt/apex; keep that
        # image-specific toolchain path in the test override, not engine code.
        project_config = {
            "environment": {
                "PATH": (
                    "/opt/apex/node_modules/.bin:/usr/local/sbin:/usr/local/bin:"
                    "/usr/sbin:/usr/bin:/sbin:/bin"
                ),
                "NODE_PATH": "/opt/apex/node_modules",
            }
        }
    engine = AutoDebugEngine(
        state,
        model=sandbox_engine_model(model),
        model_name="scripted",
        sandbox=sandbox,
        model_timeout=120,
        test_timeout=90,
        max_seconds=300,
        project_config=project_config,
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


def test_engine_rejects_state_inside_source_without_creating_run_dir(tmp_path):
    source = tmp_path / "repo"
    source.mkdir()
    (source / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    state = source / ".lie-state"
    engine = AutoDebugEngine(state, model=ScriptedModel(), sandbox=ScriptedSandbox([]))
    with pytest.raises(ValueError, match="outside the source repository"):
        engine.run(source, run_id="inside-state")
    assert not state.exists()


def test_engine_marks_unexpected_crash_and_interrupt_honestly(tmp_path, monkeypatch):
    source = tmp_path / "repo"
    source.mkdir()
    (source / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    state = tmp_path / "state"
    engine = AutoDebugEngine(state, model=ScriptedModel(), sandbox=ScriptedSandbox([]))

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(engine, "_prepare_source", boom)
    with pytest.raises(RuntimeError, match="boom"):
        engine.run(source, run_id="crash-run")
    run_json = json.loads((state / "runs" / "crash-run" / "run.json").read_text())
    assert run_json["status"] == "couldnt_check"
    assert run_json["stop_reason"] == "run_error"

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(engine, "_prepare_source", interrupt)
    with pytest.raises(KeyboardInterrupt):
        engine.run(source, run_id="interrupt-run")
    int_json = json.loads((state / "runs" / "interrupt-run" / "run.json").read_text())
    assert int_json["status"] == "interrupted"
    assert int_json["stop_reason"] == "interrupted"


def test_engine_handles_protected_test_error_during_fix_phase(tmp_path, monkeypatch):
    from lie.autodebug.engine import ProtectedTestError

    project = _make_project(tmp_path)
    state = tmp_path / "state"
    sandbox = ScriptedSandbox(
        [
            _baseline(),
            _sandbox_result(1, _proof_failure()),
        ]
    )
    model = ScriptedModel(
        reviews=[_review_payload(_bug())],
        proofs=[_proof_payload()],
    )
    engine = AutoDebugEngine(state, model=model, sandbox=sandbox)
    called = False

    def tampered(*args, **kwargs):
        nonlocal called
        called = True
        raise ProtectedTestError("tampered protected test")

    monkeypatch.setattr(engine, "_fix_candidate", tampered)
    result = engine.run(project, run_id="fix-protected")
    assert called, result["candidates"]
    assert result["status"] == "couldnt_check"
    assert result["stop_reason"] == "protected_test_violation"
    assert engine._current_proof_path is None
    assert engine._current_proof_hash is None


def test_autodebug_sandbox_negative_exit_and_oom_not_timeout(tmp_path, monkeypatch):
    from lie.autodebug import sandbox as ad_sandbox
    from lie.autodebug.adapters.python import PythonAdapter

    monkeypatch.setattr(ad_sandbox, "docker_host", lambda: "unix:///tmp/fake.sock")
    monkeypatch.setattr(ad_sandbox.AutoDebugSandbox, "_preflight_image", lambda *args: None)

    def make_fake_popen(exit_code):
        class FakeStdout:
            def fileno(self):
                return 1

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        class FakeProc:
            def __init__(self, *args, **kwargs):
                self.stdout = FakeStdout()
                self._done = False

            def poll(self):
                return exit_code if self._done else None

            def wait(self, timeout=None):
                self._done = True
                return exit_code

            def kill(self):
                self._done = True

        return FakeProc

    class FakeSel:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def register(self, *args):
            pass

        def select(self, timeout):
            return [object()]

    from types import SimpleNamespace

    reads = iter([b""])
    rm_calls: list[list[str]] = []
    monkeypatch.setattr(ad_sandbox.selectors, "DefaultSelector", FakeSel)
    monkeypatch.setattr(ad_sandbox.os, "read", lambda fd, n: next(reads, b""))
    monkeypatch.setattr(ad_sandbox.subprocess, "Popen", make_fake_popen(-9))
    monkeypatch.setattr(
        ad_sandbox.subprocess,
        "run",
        lambda cmd, **kwargs: rm_calls.append(list(cmd)) or SimpleNamespace(returncode=0),
    )
    with pytest.raises(ad_sandbox.SandboxError, match="exit -9"):
        ad_sandbox.AutoDebugSandbox("python:3.12-slim", timeout=30).run_tests(
            tmp_path, PythonAdapter()
        )
    assert len(rm_calls) == 1
    assert "rm" in rm_calls[0]

    reads = iter([b""])
    monkeypatch.setattr(ad_sandbox.subprocess, "Popen", make_fake_popen(137))
    oom = ad_sandbox.AutoDebugSandbox("python:3.12-slim", timeout=30).run_tests(
        tmp_path, PythonAdapter()
    )
    assert oom.returncode == 137
    assert oom.timed_out is False


def test_breaker2_regressions_parsers_config_and_validation(tmp_path):
    from lie.autodebug.adapters.cpp import CppAdapter
    from lie.autodebug.adapters.generic import GenericAdapter
    from lie.autodebug.adapters.java import JavaAdapter
    from lie.autodebug.adapters.rust import RustAdapter
    from lie.autodebug.engine import validate_fix_outcome, validate_proof_outcome
    from lie.autodebug.project_config import (
        ProjectConfigError,
        apply_project_config,
        load_project_config_file,
        validate_project_config,
    )
    from lie.autodebug.report import build_report

    # 1. GenericAdapter does not turn runtime errors into assertion failures
    generic = GenericAdapter()
    for text in (
        "FAILED test_boom - RuntimeError: connection refused\n1 failed\n",
        "--- FAIL: TestPanic (0.00s)\npanic: runtime error: invalid memory address\n",
        "not ok 1 - handles request\n  Error: ECONNREFUSED\n",
    ):
        a = generic.read_errors(text, 1)
        assert a.assertion_failure is False, text
        assert a.assertion_failed_tests == (), text

    # 2. GenericAdapter preserves assertion message containing "no such file or directory"
    a_ok = generic.read_errors(
        "FAILED test_missing_file - AssertionError: expected 'no such file or directory' got 'ok'\n1 failed\n",
        1,
    )
    assert a_ok.assertion_failure is True
    assert a_ok.syntax_or_import_error is False

    # 3. GenericAdapter TAP skip & no-hyphen + 2-token ERROR guard
    a_tap = generic.read_errors(
        "not ok 1 - skipped_test # SKIP not supported\nnot ok 2 missing_hyphen\nok 3 passed_no_hyphen\nERROR connecting\n",
        1,
    )
    assert a_tap.skipped_tests == ("skipped_test",)
    assert a_tap.failed_tests == ("missing_hyphen",)
    assert a_tap.passed_tests == ("passed_no_hyphen",)
    assert a_tap.error_tests == ()

    # 4. GenericAdapter phpunit OK cannot wipe later failures
    a_php = generic.read_errors("OK (3 tests, 3 assertions)\nFAILED test_later - boom\n1 failed\n2 errors\n", 1)
    assert a_php.failed_count == 1
    assert a_php.error_count == 2

    # 5. GenericAdapter is_test_path precision
    assert generic.is_test_path("test.rb") is True
    assert generic.is_test_path("spec_helper.rb") is True
    assert generic.is_test_path("foo.spec.d.ts") is True
    assert generic.is_test_path("foo.feature") is True
    assert generic.is_test_path("src/latest.rb") is False
    assert generic.is_test_path("src/apispec.rb") is False

    # 6. GenericAdapter detection: t/ without Perl files != Perl; namespaced Rakefile
    lua_repo = tmp_path / "lua"
    (lua_repo / "t").mkdir(parents=True)
    (lua_repo / "main.lua").write_text("print('hi')\n", encoding="utf-8")
    (lua_repo / "t" / "notes.txt").write_text("notes\n", encoding="utf-8")
    assert generic.build_system(lua_repo) != "Perl"
    rb_repo = tmp_path / "rb"
    rb_repo.mkdir()
    (rb_repo / "Rakefile").write_text("namespace :ci do\n  task :test do\n  end\nend\n", encoding="utf-8")
    assert generic.test_commands(rb_repo) == []

    # 7. Rust stdout block attribution
    rust_out = (
        "test alpha ... FAILED\n"
        "test beta ... FAILED\n\n"
        "---- alpha stdout ----\n"
        "thread 'alpha' panicked at src/lib.rs:3:5:\n"
        "assertion `left == right` failed\n\n"
        "---- beta stdout ----\n"
        "thread 'beta' panicked at src/lib.rs:9:5:\n"
        "boom\n\n"
        "test result: FAILED. 0 passed; 2 failed; 0 ignored;\n"
    )
    a_rust = RustAdapter().read_errors(rust_out, 101)
    assert a_rust.assertion_failed_tests == ("alpha",)

    # 8. C++ GTest footer does not produce phantom ID '1'
    cpp_out = (
        "[  FAILED  ] Suite.One (1 ms)\n"
        "[  FAILED  ] 1 test, listed below:\n"
        "[  FAILED  ] Suite.One\n"
    )
    a_cpp = CppAdapter().read_errors(cpp_out, 1)
    assert a_cpp.failed_tests == ("Suite.One",)

    # 9. Java Surefire deduplicates class summary and Errors section
    java_out = (
        "[ERROR] ExampleTest.testIt -- Time elapsed: 0.01 s <<< ERROR!\n"
        "java.lang.RuntimeException: boom\n"
        "[ERROR] <<< ERROR! -- in ExampleTest\n"
        "[ERROR] Errors:\n"
        "[ERROR]   ExampleTest.testIt:12 Runtime boom\n"
        "[INFO] Tests run: 1, Failures: 0, Errors: 1, Skipped: 0\n"
    )
    a_java = JavaAdapter().read_errors(java_out, 1)
    assert a_java.error_tests == ("ExampleTest.testIt",)
    assert a_java.failed_tests == ()

    # 10. project_config: protected env, compound suffix, symlink config, proof_test_hint
    for bad_env in ("PATH", "HOME", "LD_PRELOAD", "ENV", "BASH_ENV", "IFS"):
        with pytest.raises(ProjectConfigError, match="protected runtime variable"):
            validate_project_config({"environment": {bad_env: "bad"}})
    with pytest.raises(ProjectConfigError, match="single leading-dot suffix"):
        validate_project_config({"source_suffixes": [".foo.bar"]})
    real_cfg = tmp_path / "real.json"
    real_cfg.write_text('{"framework": "custom"}', encoding="utf-8")
    link_cfg = tmp_path / "link.json"
    link_cfg.symlink_to(real_cfg)
    with pytest.raises(ProjectConfigError, match="non-symlink"):
        load_project_config_file(link_cfg)
    eff, _ = apply_project_config(GenericAdapter(), lua_repo, {"test_commands": ["bundle exec rspec"]})
    assert "bundle exec rspec" in eff.proof_test_hint(lua_repo, "spec/a_spec.rb")

    # 11. engine validators: goal exit 0 rejected, dropped test rejected,
    #     summary-only unchanged total rejected, assertion->error rejected
    proof_path = "tests/autodebug_1_demo_test.py"
    proof_code = "def test_demo():\n    assert False\n"
    clean_base = RunAnalysis(0, (), (), 1, 0, 0, False, False, "1 passed", (), ("tests/test_old.py::test_old",), (), 0)
    goal_zero = SandboxResult(0, "FAILED tests/autodebug_1_demo_test.py::test_demo - TypeError: missing\n", 0.1, False, ("pytest",), "img")
    goal_analysis = RunAnalysis(0, (f"{proof_path}::test_demo",), (), 0, 1, 0, False, False, "fail", (), (), (), 0)
    assert validate_proof_outcome(goal_zero, goal_analysis, clean_base, proof_path, proof_code, goal_zero.output, goal_mode=True) == (False, "proof_passed")

    dropped_analysis = RunAnalysis(0, (), (), 1, 0, 0, False, False, "1 passed", (), (f"{proof_path}::test_demo",), (), 0)
    ok_res = SandboxResult(0, "1 passed\n", 0.1, False, ("pytest",), "img")
    assert validate_fix_outcome(ok_res, dropped_analysis, clean_base, True, proof_path, proof_code, "1 passed\n") == (False, "new_failures")

    sum_base = RunAnalysis(0, (), (), 5, 0, 0, False, False, "Tests run: 5", (), (), (), 0)
    sum_same = RunAnalysis(0, (), (), 5, 0, 0, False, False, "Tests run: 5", (), (), (), 0)
    assert validate_fix_outcome(ok_res, sum_same, sum_base, True, proof_path, proof_code, "Tests run: 5") == (False, "proof_not_passed")

    fail_base = RunAnalysis(1, ("tests/test_old.py::test_old",), (), 0, 1, 0, True, False, "1 failed", ("tests/test_old.py::test_old",), (), (), 0)
    err_after = RunAnalysis(1, (), ("tests/test_old.py::test_old",), 1, 0, 1, False, False, "1 error", (), (f"{proof_path}::test_demo",), (), 0)
    err_res = SandboxResult(1, "1 error\n", 0.1, False, ("pytest",), "img")
    assert validate_fix_outcome(err_res, err_after, fail_base, False, proof_path, proof_code, "1 error\n") == (False, "new_failures")

    # 12. report.py discloses preserved baseline failure exit code
    run_obj = {
        "run_id": "r", "status": "completed", "model": "m",
        "source": "/repo", "source_kind": "local", "original_unchanged": True,
        "summary": {"fixed": 1, "proven_unfixed": 0, "guesses": 0, "not_checked": 0},
        "candidates": [{
            "index": 1, "title": "bug", "status": "fixed",
            "proof_test_path": proof_path, "branch": "b", "proof_commit": "abc",
            "fix_attempts": [{"attempt": 1, "status": "passed", "result": {"returncode": 1}}],
        }],
    }
    report = build_report(run_obj)
    assert "preserved existing baseline failure(s); exit 1" in report
