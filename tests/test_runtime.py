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


def test_resume_after_interrupted_candidate(tmp_path):
    class InterruptedRunner(RecordedRunner):
        def test(self, workspace):
            if workspace.name.startswith("attempt-"):
                raise KeyboardInterrupt
            return super().test(workspace)

    runtime = Runtime(tmp_path, FixtureModel(), InterruptedRunner())
    with pytest.raises(KeyboardInterrupt):
        runtime.run(FIXTURE, "Repair addition", attempts=1)
    run_id = next(path.name for path in tmp_path.iterdir() if path.is_dir())
    assert runtime.journal.history(run_id)[-1]["state"] == "verifying"
    recovered = Runtime(tmp_path, FixtureModel(), RecordedRunner())
    assert recovered.resume(run_id) == (run_id, True)
    assert "recovering" in {
        event["state"] for event in recovered.journal.history(run_id)
    }


def test_cancel_after_interrupted_baseline(tmp_path):
    class InterruptedRunner:
        def test(self, workspace):
            raise KeyboardInterrupt

    runtime = Runtime(tmp_path, FixtureModel(), InterruptedRunner())
    with pytest.raises(KeyboardInterrupt):
        runtime.run(FIXTURE, "Repair addition")
    run_id = next(path.name for path in tmp_path.iterdir() if path.is_dir())
    runtime.cancel(run_id)
    assert runtime.journal.history(run_id)[-1]["state"] == "cancelled"
    with pytest.raises(ValueError, match="not resumable"):
        runtime.resume(run_id)


def test_state_inside_source_rejected_before_writes(tmp_path):
    state = tmp_path / "state"
    runtime = Runtime(state, FixtureModel(), RecordedRunner())
    with pytest.raises(ValueError, match="outside"):
        runtime.run(tmp_path, "Repair addition")
    assert not state.exists()


def test_skipped_original_failure_is_not_verified(tmp_path):
    class SkipRunner(RecordedRunner):
        def test(self, workspace):
            result = super().test(workspace)
            if result.returncode == 0:
                return SandboxResult(
                    0,
                    result.output.replace(
                        "test_addition (suite.Tests.test_addition) ... ok",
                        "test_addition (suite.Tests.test_addition) ... skipped 'skip'",
                    ),
                )
            return result

    runtime = Runtime(tmp_path, FixtureModel(), SkipRunner())
    run, passed = runtime.run(FIXTURE, "Repair addition", attempts=1)
    assert not passed
    assert runtime.journal.history(run)[-2]["state"] == "tested"


def test_real_docker_recovery(tmp_path):
    if not shutil.which("docker") and not os.getenv("LIE_REQUIRE_DOCKER"):
        pytest.skip("Docker CLI unavailable")

    class InterruptedDocker(DockerSandbox):
        def test(self, workspace):
            if workspace.name.startswith("attempt-"):
                raise KeyboardInterrupt
            return super().test(workspace)

    with pytest.raises(KeyboardInterrupt):
        Runtime(tmp_path, FixtureModel(), InterruptedDocker()).run(
            FIXTURE, "Repair addition", attempts=1
        )
    run_id = next(path.name for path in tmp_path.iterdir() if path.is_dir())
    runtime = Runtime(tmp_path, FixtureModel(), DockerSandbox())
    assert runtime.resume(run_id) == (run_id, True)
    assert runtime.journal.history(run_id)[-1]["data"]["tests"] == 2


def test_real_docker_permissions(tmp_path, monkeypatch):
    if not shutil.which("docker") and not os.getenv("LIE_REQUIRE_DOCKER"):
        pytest.skip("Docker CLI unavailable")
    from lie.workspace import write_snapshot

    marker = tmp_path / "host-canary"
    marker.write_text("private")
    monkeypatch.setenv("LIE_TEST_SECRET", "canary-private-value")
    config = tmp_path / "docker-client-config"
    config.mkdir()
    (config / "config.json").write_text(
        '{"proxies":{"default":{"httpProxy":"http://canary.invalid:3128"}}}'
    )
    monkeypatch.setenv("DOCKER_CONFIG", str(config))
    test = """
import os
from pathlib import Path
import socket
import unittest

class Boundaries(unittest.TestCase):
    def test_permissions(self):
        self.assertNotEqual(os.geteuid(), 0)
        self.assertNotIn("LIE_TEST_SECRET", os.environ)
        self.assertNotIn("HTTP_PROXY", os.environ)
        self.assertNotIn("http_proxy", os.environ)
        self.assertFalse(Path("/var/run/docker.sock").exists())
        self.assertFalse(Path(HOST_MARKER).exists())
        self.assertEqual(socket.if_nameindex(), [(1, "lo")])
        with self.assertRaises(OSError):
            Path("/workspace/change.txt").write_text("blocked")
        with self.assertRaises(OSError):
            Path("/change.txt").write_text("blocked")
        Path("/tmp/allowed.txt").write_text("allowed")
"""
    work = tmp_path / "snapshot"
    write_snapshot(
        work, {"test_boundaries.py": test.replace("HOST_MARKER", repr(str(marker)))}
    )
    result = DockerSandbox().test(work)
    assert result.returncode == 0, result.output
    assert "Ran 1 test" in result.output


def test_pause_at_safe_boundary_and_resume(tmp_path):
    class PausingRunner(RecordedRunner):
        def test(self, workspace):
            result = super().test(workspace)
            runtime.pause(workspace.parent.name)
            return result

    runtime = Runtime(tmp_path, FixtureModel(), PausingRunner())
    run_id, passed = runtime.run(FIXTURE, "Repair addition")
    assert not passed
    assert runtime.journal.history(run_id)[-1]["state"] == "paused"
    assert Runtime(tmp_path, FixtureModel(), RecordedRunner()).resume(run_id) == (
        run_id,
        True,
    )


def test_rejected_model_path_has_bounded_retry(tmp_path):
    from lie.model import Proposal

    class IncorrectThenRepair:
        def propose(self, goal, files, failure):
            if "Previous proposal rejected" not in failure:
                return Proposal(
                    plan="Repair",
                    hypothesis="Wrong path",
                    edits={"/calculator.py": "return 0"},
                )
            return FixtureModel().propose(goal, files, failure)

    runtime = Runtime(tmp_path, IncorrectThenRepair(), RecordedRunner())
    run_id, passed = runtime.run(FIXTURE, "Repair addition", attempts=2)
    assert passed
    assert "proposal_rejected" in [
        event["state"] for event in runtime.journal.history(run_id)
    ]


def test_real_docker_recovers_after_process_is_killed(tmp_path):
    import json
    import subprocess
    import sys
    import time

    if not shutil.which("docker") and not os.getenv("LIE_REQUIRE_DOCKER"):
        pytest.skip("Docker CLI unavailable")

    repository = tmp_path / "repository"
    shutil.copytree(FIXTURE, repository)
    tests = repository / "test_calculator.py"
    tests.write_text(
        tests.read_text()
        .replace("import unittest", "import time\nimport unittest")
        .replace(
            "    def test_addition(self):",
            "    def test_addition(self):\n        time.sleep(2)",
        )
    )
    state = tmp_path / "state"
    executable = [sys.executable, "-m", "lie", "--state", str(state)]
    with subprocess.Popen(
        executable + ["debug", str(repository), "Repair addition", "--fixture-model"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as worker:
        try:
            deadline = time.monotonic() + 12
            run_id = None
            while time.monotonic() < deadline and worker.poll() is None:
                path = state / "runs.sqlite"
                if path.is_file():
                    rows = Journal(path).recent_runs()
                    if rows and rows[0]["state"] == "baselining":
                        run_id = rows[0]["id"]
                        break
                time.sleep(0.03)
            assert run_id is not None
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=3)
    assert Journal(state / "runs.sqlite").history(run_id)[-1]["state"] == "baselining"

    result = subprocess.run(
        executable + ["resume", run_id, "--fixture-model"],
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    observed, _ = json.JSONDecoder().raw_decode(result.stdout)
    assert observed["run_id"] == run_id
    assert observed["result"]["state"] == "awaiting_approval"
    assert "return a - b" in (repository / "calculator.py").read_text()
