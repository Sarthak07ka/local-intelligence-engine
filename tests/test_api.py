import json
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from lie.api import create_app
from lie.model import ModelError
from lie.sandbox import TestResult as SandboxResult

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "calculator"
HEADERS = {"x-lie-client": "workspace"}


def make_study_workspace(root: Path) -> Path:
    (root / "app").mkdir(parents=True)
    (root / "web").mkdir()
    (root / "README.md").write_text("# Notes\n\nSmall note-taking app.\n")
    (root / "app" / "main.py").write_text(
        '"""API entry point."""\n\n'
        "from .config import ALLOWED_ORIGINS\n\n\n"
        "def create_app():\n"
        '    return {"origins": ALLOWED_ORIGINS, "routes": ["/notes"]}\n'
    )
    (root / "app" / "config.py").write_text(
        'ALLOWED_ORIGINS = ["http://localhost:5173"]\n'
    )
    (root / "app" / "store.py").write_text(
        "def list_notes():\n    return []\n"
    )
    (root / "web" / "client.ts").write_text(
        "export async function loadNotes() {\n"
        "  return (await fetch('/api/notes')).json();\n"
        "}\n"
    )
    (root / "web" / "app.tsx").write_text(
        "export function App() {\n  return <main>Notes</main>;\n}\n"
    )
    (root / "web" / "state.ts").write_text(
        "export const state = {notes: [] as string[]};\n"
    )
    (root / ".env").write_text("PRIVATE_CANARY=hidden\n")
    return root


def study_envelope(payload: dict) -> str:
    return json.dumps(
        {
            "response": json.dumps(payload),
            "prompt_eval_count": 4,
            "eval_count": 2,
        }
    )


class StudyApiModel:
    model = "qwen3:8b"

    def __init__(self, *, delay: float = 0.0, started=None, release=None):
        self.delay = delay
        self.started = started
        self.release = release
        self.prompts = []

    def generate_structured(self, prompt, schema, **options):
        self.prompts.append(prompt)
        assert "PRIVATE_CANARY" not in prompt
        properties = schema.get("properties", {})
        payload_text = prompt.rsplit("\n", 1)[1]
        if "summary" in properties:
            if self.started is not None:
                self.started.set()
            if self.release is not None:
                assert self.release.wait(5)
            if self.delay:
                time.sleep(self.delay)
            profile = json.loads(payload_text)
            paths = [item["path"] for item in profile["files"]]
            return study_envelope(
                {
                    "summary": f"Module {profile['module']} covers {', '.join(paths[:3])}.",
                    "key_files": paths[:2],
                }
            )
        if "files" in properties:
            payload = json.loads(payload_text)
            picks = [
                {
                    "path": item["path"],
                    "reason": "Listed in the module summaries for this goal.",
                }
                for item in payload["candidates"][:2]
            ]
            return study_envelope({"files": picks})
        payload = json.loads(payload_text)
        first = payload["files"][0]["path"]
        return study_envelope(
            {
                "purpose": "A small notes app.",
                "approach": f"Extend {first} with the requested behavior.",
                "findings": [
                    {
                        "path": first,
                        "observation": "The current files show no matching feature.",
                        "action": "Add it in the named entry point.",
                    }
                ],
                "verification": ["Run the notes tests."],
                "changes": [],
            }
        )


class FailingStudyModel:
    model = "qwen3:8b"

    def generate_structured(self, prompt, schema, **options):
        raise ModelError("local model failed with bearer supersecret-token")


def wait_for_study_job(client: TestClient, job_id: str) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/study/jobs/{job_id}")
        assert response.status_code == 200
        job = response.json()
        if job["state"] != "running":
            return job
        time.sleep(0.01)
    raise AssertionError("Study job did not finish in time")


class RecordedRunner:
    def test(self, workspace):
        source = (workspace / "calculator.py").read_text()
        passed = "return a + b" in source
        result = "ok" if passed else "FAIL"
        return SandboxResult(
            0 if passed else 1,
            f"test_addition (test_calculator.CalculatorTests.test_addition) ... {result}\n"
            "Ran 1 test in 0.001s\n",
        )


def test_workspace_api_replays_and_approves_verified_fixture(tmp_path):
    with TestClient(create_app(FIXTURE, tmp_path, sandbox=RecordedRunner())) as client:
        started = client.post(
            "/api/v1/runs",
            json={"goal": "Repair addition", "fixture": True},
            headers=HEADERS,
        )
        assert started.status_code == 202
        run = "/api/v1/runs/" + started.json()["id"]
        stream = client.get(run + "/events")
        assert stream.status_code == 200
        assert "awaiting_approval" in stream.text
        assert "+    return a + b" in client.get(run + "/diff").json()["patch"]
        approved = client.post(run + "/approve", headers=HEADERS)
        assert approved.status_code == 200
        assert Path(approved.json()["artifact"]).is_file()
        assert client.get(run).json()["events"][-1]["state"] == "complete"


def test_workspace_rejects_cross_origin_style_writes_and_outside_paths(tmp_path):
    with TestClient(create_app(FIXTURE, tmp_path)) as client:
        payload = {"goal": "Repair addition", "fixture": True, "repository": ".."}
        assert client.post("/api/v1/runs", json=payload).status_code == 403
        assert (
            client.post("/api/v1/runs", json=payload, headers=HEADERS).status_code
            == 400
        )
        assert (
            client.get("/api/v1/config", headers={"host": "example.net"}).status_code
            == 400
        )
        hits = client.get("/api/v1/search", params={"query": "add"}).json()
        assert any(hit["symbol"] == "add" for hit in hits)


def test_workspace_memory_and_research_reads(tmp_path):
    with TestClient(create_app(FIXTURE, tmp_path)) as client:
        path = "/api/v1/memory/calculator"
        payload = {
            "scope": "project",
            "content": "Check negative input",
            "provenance": "fixture",
        }
        added = client.post(path, json=payload, headers=HEADERS)
        assert added.status_code == 201
        assert client.get(path).json()[0]["content"] == payload["content"]
        assert client.get("/api/v1/memory/other").json() == []
        assert (
            client.delete(path + "/" + added.json()["id"], headers=HEADERS).status_code
            == 200
        )
        assert client.get("/api/v1/research/calculator").json() == []


def test_study_api_runs_full_pipeline_and_reuses_persistent_cache(tmp_path):
    workspace = make_study_workspace(tmp_path / "workspace")
    state = tmp_path / "state"
    payload = {
        "repository": ".",
        "goal": "Explain the notes app and add Google Sign-In.",
    }
    with TestClient(
        create_app(workspace, state, study_model_factory=StudyApiModel)
    ) as client:
        assert client.post("/api/v1/study", json=payload).status_code == 403
        bad = client.post(
            "/api/v1/study",
            json={"repository": "../", "goal": payload["goal"]},
            headers=HEADERS,
        )
        assert bad.status_code == 400
        response = client.post("/api/v1/study", json=payload, headers=HEADERS)
        assert response.status_code == 200
        first = response.json()
        assert first["module_count"] == 3
        assert first["cached_modules"] == 0
        assert first["cache_misses"] == 3
        assert all(item["cached"] is False for item in first["modules"])
        assert first["files_read"] == 4
        assert first["files_skipped"] == len(first["skipped_files"])
        assert first["read_files"][0]["reason"] == (
            "Listed in the module summaries for this goal."
        )
        assert {
            item["path"] for item in first["read_files"][:2]
        } <= {item["path"] for item in first["read_files"]}
        assert ".env" in {item["path"] for item in first["skipped_files"]}
        assert first["selection_method"] == "local_model"
        assert first["model_calls"] == 5
    assert (state / "study_cache.sqlite").is_file()

    # A fresh app process against the same state reuses the cached summaries.
    with TestClient(
        create_app(workspace, state, study_model_factory=StudyApiModel)
    ) as client:
        second = client.post("/api/v1/study", json=payload, headers=HEADERS).json()
        assert second["cached_modules"] == 3
        assert second["cache_misses"] == 0
        assert all(item["cached"] is True for item in second["modules"])
        assert second["model_calls"] == 2
        assert [item["summary"] for item in second["modules"]] == [
            item["summary"] for item in first["modules"]
        ]


def test_study_job_runs_in_background_and_exposes_progress(tmp_path):
    workspace = make_study_workspace(tmp_path / "workspace")
    state = tmp_path / "state"
    app = create_app(
        workspace,
        state,
        study_model_factory=lambda: StudyApiModel(delay=0.01),
    )
    with TestClient(app) as client:
        payload = {"repository": ".", "goal": "Explain the notes app."}
        assert (
            client.post("/api/v1/study/jobs", json=payload).status_code == 403
        )
        started = client.post(
            "/api/v1/study/jobs", json=payload, headers=HEADERS
        )
        assert started.status_code == 202
        body = started.json()
        assert body["state"] == "running"
        assert len(body["id"]) == 32
        job = wait_for_study_job(client, body["id"])
        assert job["state"] == "complete"
        assert job["error"] is None
        assert job["progress"]["stage"] == "complete"
        assert job["result"]["files_read"] == 4
        assert job["result"]["files_skipped"] == len(
            job["result"]["skipped_files"]
        )
        assert "scope" not in job
        # Completed jobs stay readable and unknown ids are rejected.
        assert client.get(f"/api/v1/study/jobs/{body['id']}").json() == job
        assert client.get("/api/v1/study/jobs/not-a-job").status_code == 404
        assert client.get("/api/v1/study/jobs/" + "0" * 32).status_code == 404


def test_study_job_rejects_overlap_and_reports_redacted_failures(tmp_path):
    workspace = make_study_workspace(tmp_path / "workspace")
    started = threading.Event()
    release = threading.Event()
    app = create_app(
        workspace,
        tmp_path / "state",
        study_model_factory=lambda: StudyApiModel(
            started=started, release=release
        ),
    )
    payload = {"repository": ".", "goal": "Explain the notes app."}
    with TestClient(app) as client:
        job_id = client.post(
            "/api/v1/study/jobs", json=payload, headers=HEADERS
        ).json()["id"]
        assert started.wait(5)
        assert (
            client.post("/api/v1/study/jobs", json=payload, headers=HEADERS).status_code
            == 409
        )
        assert (
            client.post("/api/v1/study", json=payload, headers=HEADERS).status_code
            == 409
        )
        release.set()
        assert wait_for_study_job(client, job_id)["state"] == "complete"

    failing = create_app(
        workspace,
        tmp_path / "other-state",
        study_model_factory=FailingStudyModel,
    )
    with TestClient(failing) as client:
        sync = client.post("/api/v1/study", json=payload, headers=HEADERS)
        assert sync.status_code == 502
        assert "supersecret-token" not in sync.text
        assert "[redacted]" in sync.json()["detail"]
        job_id = client.post(
            "/api/v1/study/jobs", json=payload, headers=HEADERS
        ).json()["id"]
        job = wait_for_study_job(client, job_id)
        assert job["state"] == "failed"
        assert job["result"] is None
        assert job["progress"]["stage"] == "failed"
        assert "supersecret-token" not in job["error"]
        assert "[redacted]" in job["error"]
