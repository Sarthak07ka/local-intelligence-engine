import os
import shutil
from pathlib import Path

import pytest

from lie.debugger import diagnose
from lie.model import FixtureModel
from lie.runtime import Runtime
from lie.sandbox import DockerSandbox
from lie.sandbox import TestResult as SandboxResult
from lie.store import Journal
from lie.workspace import apply_proposal, read_source

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "calculator"
FAIL = "test_addition (suite.Tests.test_addition) ... FAIL\ntest_other (suite.Tests.test_other) ... ok\nFAIL: test_addition\nAssertionError\nRan 2 tests in 0.001s\n"
PASS = "test_addition (suite.Tests.test_addition) ... ok\ntest_other (suite.Tests.test_other) ... ok\nRan 2 tests in 0.001s\nOK\n"


class RecordedRunner:
    def __init__(self, success=True):
        self.calls = []
        self.success = success

    def test(self, workspace):
        source = (workspace / "calculator.py").read_text()
        self.calls.append(source)
        if self.success and "return a + b" in source:
            return SandboxResult(0, PASS)
        return SandboxResult(1, FAIL)


def test_mock_repair(tmp_path):
    runner = RecordedRunner()
    runtime = Runtime(tmp_path, FixtureModel(), runner)
    run, passed = runtime.run(FIXTURE, "Repair addition")
    assert passed
    history = runtime.journal.history(run)
    assert history[-1]["state"] == "awaiting_approval"
    assert history[-1]["data"]["tests"] == 2
    assert history[2]["data"]["category"] == "test"
    assert "return a - b" in (FIXTURE / "calculator.py").read_text()
    assert "+    return a + b" in history[-1]["data"]["patch"]
    runtime.journal.advance(run, "complete")
    with pytest.raises(ValueError, match="Invalid transition"):
        runtime.journal.advance(run, "complete")


def test_repeated_patch_stops(tmp_path):
    runner = RecordedRunner(success=False)
    runtime = Runtime(tmp_path, FixtureModel(), runner)
    run, passed = runtime.run(FIXTURE, "Repair addition")
    assert not passed
    assert len(runner.calls) == 2
    assert "Repeated patch" in runtime.journal.history(run)[-1]["data"]["error"]


@pytest.mark.parametrize(
    "path", ["../../calculator.py", "/calculator.py", "test_calculator.py"]
)
def test_unapproved_edit(path):
    files = read_source(FIXTURE)
    with pytest.raises(ValueError, match="unauthorized"):
        apply_proposal(files, {path: "modified"})


def test_snapshot_ignores_symlinks_hidden_sources_and_secret_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("external content")
    (repo / "link.py").symlink_to(outside)
    (repo / "linked_dir").symlink_to(tmp_path, target_is_directory=True)
    for name in ("secret.py", ".hidden.py", ".env", "main.py"):
        (repo / name).write_text(name)
    assert read_source(repo) == {"main.py": "main.py"}


def test_failure_fingerprint_ignores_duration():
    assert (
        diagnose(FAIL).fingerprint
        == diagnose(FAIL.replace("0.001", "1.123")).fingerprint
    )


def test_journal_reopens(tmp_path):
    path = tmp_path / "events.sqlite"
    Journal(path).advance("run", "received")
    assert Journal(path).history("run")[0]["state"] == "received"


def test_real_docker_repair(tmp_path):
    if not shutil.which("docker") and not os.getenv("LIE_REQUIRE_DOCKER"):
        pytest.skip("Docker CLI unavailable")
    runtime = Runtime(tmp_path, FixtureModel(), DockerSandbox())
    run, passed = runtime.run(FIXTURE, "Repair addition")
    history = runtime.journal.history(run)
    assert passed, history
    assert "FAILED (failures=2)" in history[2]["data"]["output"]
    assert history[-1]["data"]["tests"] == 2
    assert "OK" in history[-1]["data"]["output"]
    assert "return a - b" in (FIXTURE / "calculator.py").read_text()
