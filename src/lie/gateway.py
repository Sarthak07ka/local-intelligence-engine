"""Bounded routing across explicitly selected local Ollama models."""

from collections.abc import Callable, Sequence

from .model import Model, ModelError, OllamaModel, Proposal

MAX_CANDIDATES = 3


class LocalGateway:
    def __init__(
        self,
        models: Sequence[str],
        factory: Callable[[str], Model] = OllamaModel,
    ):
        if not 1 <= len(models) <= MAX_CANDIDATES or len(set(models)) != len(models):
            raise ValueError("Choose one to three distinct local models")
        for name in models:
            if name.lower().endswith((":cloud", "-cloud")) or "/" in name:
                raise ValueError(
                    "Choose a local model name without a namespace or cloud tag"
                )
        self.adapters = tuple((name, factory(name)) for name in models)
        self.last_attempts: list[dict] = []

    def propose(self, goal: str, files: dict[str, str], failure: str) -> Proposal:
        self.last_attempts = []
        for name, adapter in self.adapters:
            try:
                proposal = adapter.propose(goal, files, failure)
            except ModelError:
                self.last_attempts.append({"model": name, "result": "provider_error"})
                continue
            entry = {"model": name, "result": "proposal"}
            if isinstance(adapter, OllamaModel):
                entry["usage"] = adapter.last_usage
            self.last_attempts.append(entry)
            return proposal
        raise ModelError("Configured local models failed to return a proposal")
