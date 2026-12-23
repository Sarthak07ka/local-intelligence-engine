from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from lie.api import create_app
from lie.sandbox import TestResult as SandboxResult

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "calculator"
HEADERS = {"x-lie-client": "workspace"}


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
