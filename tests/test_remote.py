import json

import pytest

from lie.model import ModelError
from lie.remote import RemoteConfig, RemoteModel

PROPOSAL = {
    "plan": "Repair addition",
    "hypothesis": "Subtraction is incorrect",
    "edits": {"calculator.py": "return a + b"},
}


def config(provider="openai", **overrides):
    return RemoteConfig.model_validate(
        {
            "provider": provider,
            "model": "example-model",
            "token_env": "LIE_HOSTED_TEST_TOKEN",
            "allow_source_upload": True,
            "input_microusd_per_million": 0,
            "output_microusd_per_million": 0,
            **overrides,
        }
    )


@pytest.mark.parametrize(
    "provider", ["openai", "openrouter", "nvidia", "gemini", "anthropic", "compatible"]
)
def test_hosted_providers_construct_structured_requests_without_network(
    provider, monkeypatch
):
    monkeypatch.setenv("LIE_HOSTED_TEST_TOKEN", "placeholder")
    custom = {"base_url": "https://example.org/v1"} if provider == "compatible" else {}
    remote = RemoteModel(config(provider, **custom))

    def fake_response(request):
        sent = json.loads(request.data)
        assert sent["model"] == "example-model"
        if provider == "anthropic":
            assert request.full_url.endswith("/messages")
            assert sent["tool_choice"]["name"] == "propose_repair"
            return {
                "content": [
                    {"type": "tool_use", "name": "propose_repair", "input": PROPOSAL}
                ]
            }
        assert request.full_url.endswith("/chat/completions")
        assert sent["response_format"] == {"type": "json_object"}
        return {
            "choices": [{"message": {"content": json.dumps(PROPOSAL)}}],
            "usage": {"prompt_tokens": 42},
        }

    monkeypatch.setattr(remote, "_complete", fake_response)
    assert (
        remote.propose("Repair", {"calculator.py": "broken"}, "FAIL").model_dump()
        == PROPOSAL
    )
    assert remote.last_attempts[0]["result"] == "proposal"


def test_budget_and_upload_require_authorization(monkeypatch):
    with pytest.raises(ValueError):
        config(allow_source_upload=False)
    with pytest.raises(ValueError, match="authorization"):
        RemoteModel(config(output_microusd_per_million=5_000_000))
    remote = RemoteModel(
        config(
            output_microusd_per_million=5_000_000, allow_paid=True, budget_microusd=1
        )
    )
    monkeypatch.setattr(
        remote, "_complete", lambda request: pytest.fail("Must reject before network")
    )
    with pytest.raises(ModelError, match="budget"):
        remote.propose("Repair", {}, "FAIL")
