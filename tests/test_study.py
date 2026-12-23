import json

import pytest

from lie.study import run_study, study_repository


class StudyModel:
    def generate_structured(self, prompt, schema, **options):
        assert "app.py" in prompt
        assert "PRIVATE_CANARY" not in prompt
        assert options["options"]["num_predict"] == 1800
        return json.dumps(
            {
                "response": json.dumps(
                    {
                        "purpose": "Calculator",
                        "approach": "Add both operands.",
                        "findings": [
                            {
                                "path": "app.py",
                                "observation": "Subtracts",
                                "action": "Add",
                            },
                            {
                                "path": "invented.py",
                                "observation": "Unsupported",
                                "action": "Ignore",
                            },
                        ],
                        "verification": ["Run the calculator tests."],
                        "changes": [
                            {
                                "path": "app.py",
                                "before": "return a - b",
                                "after": "return a + b",
                            },
                        ],
                    }
                ),
            }
        )


def test_study_scans_sources_and_returns_only_grounded_findings_and_draft(tmp_path):
    target = tmp_path / "app.py"
    target.write_text("def add(a, b):\n    return a - b\n")
    (tmp_path / "README.md").write_text("# Calculator")
    (tmp_path / ".env").write_text("PRIVATE_CANARY")
    result = run_study(tmp_path, ".", "Fix addition", StudyModel())
    assert [item["path"] for item in result["findings"]] == ["app.py"]
    assert "+    return a + b" in result["patch"]
    assert result["omitted_edits"] == 0
    assert "return a - b" in target.read_text()


@pytest.mark.parametrize("repository", ["../", "https://example.org/owner/repo"])
def test_study_rejects_unauthorized_locations(tmp_path, repository):
    with pytest.raises(ValueError), study_repository(tmp_path, repository):
        raise AssertionError("Unauthorized location")


def test_draft_rejects_documentation_only_and_partial_changes():
    from lie.study import Edit, Study, _draft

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
