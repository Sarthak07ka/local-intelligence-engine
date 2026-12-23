import json

import pytest

from lie.model import ModelError
from lie.reviewer import OllamaReviewer
from lie.store import Journal


def test_structured_review_recorded_with_patch_identity(tmp_path, monkeypatch):
    reviewer = OllamaReviewer("independent-local")

    def response(prompt, schema):
        assert "untrusted" in prompt
        assert "verdict" in schema["properties"]
        return json.dumps(
            {
                "done": True,
                "response": json.dumps(
                    {
                        "verdict": "accept",
                        "summary": "The arithmetic agrees with the tests",
                        "findings": [],
                    }
                ),
            }
        ).encode()

    monkeypatch.setattr(reviewer.model, "generate_structured", response)
    review = reviewer.review(
        "Repair addition", "-return a - b\n+return a + b", "2 tests passed"
    )
    journal = Journal(tmp_path / "run.sqlite")
    journal.advance("run", "received")
    journal.record_review(
        "run", "independent-local", "patch-digest", review.model_dump()
    )
    assert (
        Journal(tmp_path / "run.sqlite").reviews("run")[0]["result"]["verdict"]
        == "accept"
    )
    assert journal.history("run")[-1]["state"] == "received"


def test_invalid_reviewer_response_does_not_approve(monkeypatch):
    reviewer = OllamaReviewer("independent-local")
    monkeypatch.setattr(
        reviewer.model,
        "generate_structured",
        lambda *args: b'{"done":true,"response":"approved"}',
    )
    with pytest.raises(ModelError, match="valid structured review"):
        reviewer.review("Repair addition", "diff", "evidence")
