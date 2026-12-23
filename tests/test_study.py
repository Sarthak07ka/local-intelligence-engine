import json
from pathlib import Path

import pytest

from lie.model import ModelError
from lie.study import (
    Edit,
    Study,
    _draft,
    _map_repository,
    run_study,
    study_repository,
)
from lie.study_cache import StudyCache, make_cache_key

GOAL = "Explain what this app does, find bugs, and add Google Sign-In."


def envelope(payload):
    return json.dumps(
        {
            "response": json.dumps(payload),
            "prompt_eval_count": 10,
            "eval_count": 5,
        }
    )


class ScriptedStudyModel:
    model = "qwen3:8b"

    def __init__(
        self,
        *,
        selection=None,
        analysis=None,
        malformed_selection=False,
        malformed_summary_modules=(),
    ):
        self.selection = selection
        self.analysis = analysis
        self.malformed_selection = malformed_selection
        self.malformed_summary_modules = set(malformed_summary_modules)
        self.calls = []

    def generate_structured(self, prompt, schema, **options):
        properties = schema.get("properties", {})
        payload_text = prompt.rsplit("\n", 1)[1]
        if "summary" in properties:
            profile = json.loads(payload_text)
            module = profile["module"]
            self.calls.append(
                {
                    "kind": "summary",
                    "module": module,
                    "prompt": prompt,
                    "options": options,
                }
            )
            if module in self.malformed_summary_modules:
                return envelope({"summary": "", "key_files": []})
            paths = [item["path"] for item in profile["files"]]
            return envelope(
                {
                    "summary": (
                        f"Module {module} groups {len(paths)} files, including "
                        + ", ".join(paths[:3])
                        + "."
                    ),
                    # Invented paths must be filtered out by the study pipeline.
                    "key_files": paths[:2] + ["invented/nope.py"],
                }
            )
        if "files" in properties:
            payload = json.loads(payload_text)
            self.calls.append(
                {
                    "kind": "selection",
                    "prompt": prompt,
                    "options": options,
                    "payload": payload,
                }
            )
            if self.malformed_selection:
                return json.dumps({"response": "not json"})
            picks = self.selection
            if picks is None:
                picks = [
                    {
                        "path": item["path"],
                        "reason": "Selected from the module summary for this goal.",
                    }
                    for item in payload["candidates"][:2]
                ]
            return envelope({"files": picks})
        payload = json.loads(payload_text)
        self.calls.append(
            {
                "kind": "analysis",
                "prompt": prompt,
                "options": options,
                "payload": payload,
            }
        )
        if self.analysis is not None:
            return envelope(self.analysis)
        return envelope(
            {
                "purpose": "A small storefront demo.",
                "approach": "Correct subtraction in backend/api.py and add sign-in.",
                "findings": [],
                "verification": ["Run the backend tests."],
                "changes": [],
            }
        )


def make_repo(root: Path) -> Path:
    (root / "backend").mkdir(parents=True)
    (root / "frontend").mkdir()
    (root / ".git").mkdir()
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "README.md").write_text(
        "# Shop Demo\n\nSmall storefront that lists items.\n"
    )
    (root / "backend" / "api.py").write_text(
        '"""HTTP API for the storefront."""\n\n'
        "from .config import ALLOWED_ORIGINS\n\n\n"
        "def create_app():\n"
        '    return {"origins": ALLOWED_ORIGINS, "routes": ["/items"]}\n\n\n'
        "def add(a, b):\n"
        "    return a - b\n"
    )
    (root / "backend" / "config.py").write_text(
        'ALLOWED_ORIGINS = ["http://localhost:5173"]\nSECRET_KEY = "demo"\n'
    )
    (root / "backend" / "store.py").write_text(
        "def save(item):\n    return {'saved': item}\n"
    )
    (root / "frontend" / "app.tsx").write_text(
        "export function App() {\n  return <main>Shop Demo</main>;\n}\n"
    )
    (root / "frontend" / "client.ts").write_text(
        "export async function loadItems() {\n"
        "  const response = await fetch('/api/items');\n"
        "  return response.json();\n"
        "}\n"
    )
    (root / "frontend" / "state.ts").write_text(
        "export const initialState = {items: [] as string[]};\n"
    )
    (root / ".env").write_text("PRIVATE_CANARY=should-not-leak\n")
    (root / "credentials.json").write_text('{"token": "CANARY_SECRET"}\n')
    (root / ".git" / "config").write_text("CANARY_GIT\n")
    (root / "node_modules" / "pkg" / "index.js").write_text("CANARY_NODE_MODULE\n")
    outside = root.parent / "outside-secret.py"
    outside.write_text("CANARY_OUTSIDE = True\n")
    (root / "link.py").symlink_to(outside)
    return root


def test_study_maps_modules_reads_full_files_and_reports_skips(tmp_path):
    repo = make_repo(tmp_path / "repo")
    analysis = {
        "purpose": "A storefront API and React client.",
        "approach": "Fix add() in backend/api.py and add Google Sign-In.",
        "findings": [
            {
                "path": "backend/api.py",
                "observation": "add() subtracts its operands.",
                "action": "Return the sum instead.",
            },
            {
                "path": "invented/path.py",
                "observation": "Unsupported.",
                "action": "Ignore.",
            },
        ],
        "verification": ["Run backend tests for add()."],
        "changes": [
            {
                "path": "backend/api.py",
                "before": "return a - b",
                "after": "return a + b",
            }
        ],
    }
    model = ScriptedStudyModel(
        selection=[
            {
                "path": "backend/api.py",
                "reason": "Contains the add() behavior named in the findings.",
            },
            {
                "path": "frontend/client.ts",
                "reason": "Shows how the frontend calls the API.",
            },
        ],
        analysis=analysis,
    )
    events = []
    result = run_study(repo, ".", GOAL, model, progress=events.append)

    # Module summaries are generated once per module and validated.
    summary_calls = [call for call in model.calls if call["kind"] == "summary"]
    assert [call["module"] for call in summary_calls] == [".", "backend", "frontend"]
    assert all(
        call["options"]["options"]["num_ctx"] == 8192
        and call["options"]["options"]["num_predict"] == 320
        for call in summary_calls
    )
    assert [item["id"] for item in result["modules"]] == [".", "backend", "frontend"]
    assert result["module_count"] == 3
    modules = {item["id"]: item for item in result["modules"]}
    assert modules["."]["key_files"] == ["README.md"]
    assert modules["backend"]["key_files"] == [
        "backend/api.py",
        "backend/config.py",
    ]
    assert all(item["cached"] is False for item in result["modules"])
    assert result["cached_modules"] == 0
    assert result["cache_misses"] == 3
    for item in result["modules"]:
        assert item["file_count"] == len(item["files"])
        assert set(item["key_files"]) <= set(item["files"])
        assert item["summary"].startswith(f"Module {item['id']} groups")

    # The selection call sees every module summary plus a bounded shortlist.
    selection = next(call for call in model.calls if call["kind"] == "selection")
    assert selection["options"]["options"]["num_ctx"] == 12288
    assert len(selection["payload"]["candidates"]) <= 44
    assert [item["id"] for item in selection["payload"]["modules"]] == [
        ".",
        "backend",
        "frontend",
    ]
    candidate_paths = {
        item["path"] for item in selection["payload"]["candidates"]
    }
    assert "backend/api.py" in candidate_paths
    assert "frontend/client.ts" in candidate_paths

    # The two chosen files come first, then ranking fills the minimum set.
    read_paths = [item["path"] for item in result["read_files"]]
    assert read_paths[:2] == ["backend/api.py", "frontend/client.ts"]
    assert result["read_files"][0]["reason"] == (
        "Contains the add() behavior named in the findings."
    )
    assert len(read_paths) == 4
    assert len(set(read_paths)) == 4
    assert all(
        "Added from module-summary ranking" in item["reason"]
        for item in result["read_files"][2:]
    )
    assert result["files_read"] == 4
    assert result["files_studied"] == 4
    assert result["selection_method"] == "local_model"
    for item in result["read_files"]:
        assert item["path"] in repo_map_paths(repo)
        assert item["module"] in modules
        assert item["bytes"] == (repo / item["path"]).stat().st_size
        assert item["lines"] >= 1

    # The final analysis receives complete file contents and reports static scope.
    analysis_call = next(call for call in model.calls if call["kind"] == "analysis")
    assert analysis_call["options"]["options"]["num_ctx"] == 12288
    assert analysis_call["options"]["options"]["num_predict"] == 1800
    payload = analysis_call["payload"]
    assert payload["goal"] == GOAL
    assert payload["scope"] == "Static study only. Tests were not run."
    assert [item["path"] for item in payload["files"]] == read_paths
    for item in payload["files"]:
        assert item["text"] == (repo / item["path"]).read_text()
    total_characters = sum(len(item["text"]) for item in payload["files"])
    assert total_characters <= 26_000

    # Repo map and skipped report are explicit and honest.
    assert result["files_mapped"] == 7
    assert result["files_discovered"] == 7
    assert result["files_seen"] == 10
    assert result["files_map_skipped"] == 3
    assert result["files_skipped"] == len(result["skipped_files"]) == 6
    skipped = {item["path"]: item["reason"] for item in result["skipped_files"]}
    assert skipped[".env"] == "hidden or environment file"
    assert skipped["credentials.json"] == "sensitive filename excluded"
    assert skipped["link.py"] == "symbolic link or non-regular path excluded"
    for path in repo_map_paths(repo):
        if path not in read_paths:
            assert skipped[path] == (
                "Not selected: lower summary-based relevance to this goal"
            )
        else:
            assert path not in skipped
    assert result["excluded_directories"] == [
        {"path": ".git", "reason": "hidden directory"},
        {"path": "node_modules", "reason": "excluded directory (node_modules)"},
    ]

    # Findings and drafts stay grounded in the fully read files.
    assert [item["path"] for item in result["findings"]] == ["backend/api.py"]
    assert result["findings"][0]["start"] == 1
    assert "+    return a + b" in result["patch"]
    assert "-    return a - b" in result["patch"]
    assert result["omitted_edits"] == 0
    assert result["model_calls"] == 5
    assert result["input_tokens"] == 50
    assert result["output_tokens"] == 25
    assert result["elapsed_seconds"] >= 0

    # No secret or excluded content reaches any model call.
    assert all("CANARY" not in call["prompt"] for call in model.calls)
    assert all("outside-secret" not in call["prompt"] for call in model.calls)

    stage_order = [event["stage"] for event in events]
    assert stage_order[0] == "mapping"
    assert "summarizing" in stage_order
    assert "selecting" in stage_order
    assert "reading" in stage_order
    assert "analyzing" in stage_order
    assert stage_order[-1] == "complete"
    summary_events = [
        event
        for event in events
        if event["stage"] == "summarizing" and "done" in event
    ]
    assert [event["done"] for event in summary_events] == [0, 1, 2, 3]
    assert all(event["total"] == 3 for event in summary_events)
    assert summary_events[0]["cached"] == 0
    assert [event["module_cached"] for event in summary_events[1:]] == [
        False,
        False,
        False,
    ]


def repo_map_paths(repo: Path):
    return set(_map_repository(repo).files)


def test_study_cache_reuses_summaries_and_invalidates_only_changed_module(tmp_path):
    repo = make_repo(tmp_path / "repo")
    cache = StudyCache(tmp_path / "state" / "study_cache.sqlite")

    first_model = ScriptedStudyModel()
    first = run_study(repo, ".", GOAL, first_model, cache)
    assert first["cached_modules"] == 0
    assert first["model_calls"] == 5
    assert all(item["cached"] is False for item in first["modules"])
    assert [call["module"] for call in first_model.calls if call["kind"] == "summary"] == [
        ".",
        "backend",
        "frontend",
    ]

    second_model = ScriptedStudyModel()
    second = run_study(repo, ".", GOAL, second_model, cache)
    assert second["cached_modules"] == 3
    assert second["cache_misses"] == 0
    assert second["model_calls"] == 2
    assert second["input_tokens"] == 20
    assert all(item["cached"] is True for item in second["modules"])
    assert [
        (item["id"], item["summary"], item["key_files"]) for item in second["modules"]
    ] == [
        (item["id"], item["summary"], item["key_files"]) for item in first["modules"]
    ]
    assert all(call["kind"] != "summary" for call in second_model.calls)
    selection = next(
        call for call in second_model.calls if call["kind"] == "selection"
    )
    assert [
        (item["id"], item["summary"]) for item in selection["payload"]["modules"]
    ] == [(item["id"], item["summary"]) for item in first["modules"]]

    # Changing one module invalidates only that module's cached summary.
    (repo / "backend" / "store.py").write_text(
        "def save(item):\n    return {'stored': item, 'count': 1}\n"
    )
    third_model = ScriptedStudyModel()
    third = run_study(repo, ".", GOAL, third_model, cache)
    assert third["cached_modules"] == 2
    assert third["cache_misses"] == 1
    assert {item["id"]: item["cached"] for item in third["modules"]} == {
        ".": True,
        "backend": False,
        "frontend": True,
    }
    assert [
        call["module"] for call in third_model.calls if call["kind"] == "summary"
    ] == ["backend"]
    assert third["model_calls"] == 3


def test_study_cache_ignores_unvalidated_or_foreign_entries(tmp_path):
    cache = StudyCache(tmp_path / "cache.sqlite")
    module_key = make_cache_key("qwen3:8b", "backend", "digest")
    assert module_key != make_cache_key("other-model", "backend", "digest")
    assert module_key != make_cache_key("qwen3:8b", "frontend", "digest")
    assert module_key != make_cache_key("qwen3:8b", "backend", "other-digest")
    cache.put(
        module_key,
        model="qwen3:8b",
        module="backend",
        digest="digest",
        summary={"summary": "Old key file.", "key_files": ["backend/missing.py"]},
    )
    repo = make_repo(tmp_path / "repo")
    model = ScriptedStudyModel()
    result = run_study(repo, ".", GOAL, model, cache)
    backend = next(item for item in result["modules"] if item["id"] == "backend")
    assert backend["cached"] is False
    assert backend["key_files"] == ["backend/api.py", "backend/config.py"]
    assert result["cached_modules"] == 0


def test_study_falls_back_to_ranking_when_selection_is_unusable(tmp_path):
    repo = make_repo(tmp_path / "repo")
    model = ScriptedStudyModel(malformed_selection=True)
    result = run_study(repo, ".", GOAL, model)
    assert result["selection_method"] == "ranking_fallback"
    assert len(result["read_files"]) == 6
    assert all(
        "Top summary-based ranking" in item["reason"]
        for item in result["read_files"]
    )
    assert [call["kind"] for call in model.calls].count("selection") == 2
    assert result["model_calls"] == 6


def test_study_filters_invented_selection_paths_and_fills_from_ranking(tmp_path):
    repo = make_repo(tmp_path / "repo")
    model = ScriptedStudyModel(
        selection=[
            {"path": "../outside-secret.py", "reason": "Injected."},
            {"path": "invented.py", "reason": "Injected."},
            {"path": ".env", "reason": "Injected."},
            {"path": "backend/api.py", "reason": "Real candidate."},
        ]
    )
    result = run_study(repo, ".", GOAL, model)
    assert result["selection_method"] == "local_model"
    assert [item["path"] for item in result["read_files"]] == [
        "backend/api.py",
        *[
            item["path"]
            for item in result["read_files"]
            if item["path"] != "backend/api.py"
        ],
    ]
    assert len(result["read_files"]) == 4
    assert result["read_files"][0]["reason"] == "Real candidate."
    assert all(
        "Added from module-summary ranking" in item["reason"]
        for item in result["read_files"][1:]
    )
    assert "outside-secret.py" not in result["patch"]
    assert all("outside-secret" not in call["prompt"] for call in model.calls)


def test_study_retries_malformed_module_summary_then_fails(tmp_path):
    repo = make_repo(tmp_path / "repo")
    model = ScriptedStudyModel(malformed_summary_modules={"backend"})
    with pytest.raises(ModelError, match="usable summary for module backend"):
        run_study(repo, ".", GOAL, model)
    summary_calls = [call for call in model.calls if call["kind"] == "summary"]
    assert [call["module"] for call in summary_calls] == [
        ".",
        "backend",
        "backend",
    ]


def test_study_rejects_repository_with_no_supported_files(tmp_path):
    (tmp_path / ".env").write_text("PRIVATE_CANARY")
    model = ScriptedStudyModel()
    with pytest.raises(ValueError, match="No supported"):
        run_study(tmp_path, ".", GOAL, model)
    assert model.calls == []


@pytest.mark.parametrize("repository", ["../", "https://example.org/owner/repo"])
def test_study_rejects_unauthorized_locations(tmp_path, repository):
    with pytest.raises(ValueError), study_repository(tmp_path, repository):
        raise AssertionError("Unauthorized location")


def test_draft_rejects_documentation_only_and_partial_changes():
    original = '"""Calculator."""\n\ndef add(a, b):\n    return a - b\n'
    selected = {"app.py": (1, original, original)}
    report = Study(
        purpose="Calculator",
        approach="Addition",
        findings=[],
        verification=[],
        changes=[
            Edit(path="app.py", before="Calculator.", after="Calculator with login.")
        ],
    )
    assert _draft(report, selected) == ("", 1)
    report.changes = [
        Edit(path="app.py", before="return a - b", after="return a + b"),
        Edit(path="../outside.py", before="existing", after="replacement"),
    ]
    assert _draft(report, selected) == ("", 2)
