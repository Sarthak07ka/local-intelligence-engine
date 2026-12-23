"""Local Ollama client wrapper for Auto Debug structured model calls."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..model import ModelError, OllamaModel

DEFAULT_MODEL = "qwen3:8b"
DEFAULT_NUM_CTX = 20480
DEFAULT_MODEL_TIMEOUT = 300.0


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "raw": self.raw,
        }


@dataclass(frozen=True)
class ModelResponse:
    text: str
    usage: Usage
    elapsed_seconds: float


class ModelClient(Protocol):
    model_name: str

    def generate(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        seed: int = 0,
        max_tokens: int = 2048,
    ) -> ModelResponse:
        ...


class OllamaAutoDebugModel:
    model_name = ""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        *,
        num_ctx: int = DEFAULT_NUM_CTX,
        timeout: float = DEFAULT_MODEL_TIMEOUT,
        base_url: str | None = None,
    ) -> None:
        self.model_name = model_name
        self.num_ctx = int(num_ctx)
        if self.num_ctx < 1024 or self.num_ctx > 131072:
            raise ValueError("num_ctx must be between 1024 and 131072")
        if base_url:
            self.client = OllamaModel(model_name, base_url=base_url, timeout=timeout)
        else:
            self.client = OllamaModel(model_name, timeout=timeout)

    def generate(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        seed: int = 0,
        max_tokens: int = 2048,
    ) -> ModelResponse:
        started = time.monotonic()
        options = {
            "num_ctx": self.num_ctx,
            "num_predict": int(max_tokens),
            "temperature": 0.1,
            "top_p": 0.9,
            "seed": int(seed),
        }
        body = self.client.generate_structured(
            prompt, schema, options=options, think=False
        )
        elapsed = time.monotonic() - started
        try:
            envelope = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ModelError("Ollama returned a non-JSON response body") from error
        if not isinstance(envelope, dict):
            raise ModelError("Ollama returned a non-object response body")
        if "error" in envelope:
            raise ModelError(f"Ollama reported an error: {str(envelope['error'])[:300]}")
        if envelope.get("done") is not True:
            raise ModelError("Ollama response was incomplete (done is not true)")
        generated = envelope.get("response")
        if not isinstance(generated, str) or not generated.strip():
            raise ModelError("Ollama response did not contain generated text")
        prompt_tokens = envelope.get("prompt_eval_count")
        completion_tokens = envelope.get("eval_count")
        usage = Usage(
            prompt_tokens=int(prompt_tokens) if isinstance(prompt_tokens, int) else 0,
            completion_tokens=int(completion_tokens)
            if isinstance(completion_tokens, int)
            else 0,
            raw={
                key: envelope[key]
                for key in (
                    "prompt_eval_count",
                    "eval_count",
                    "total_duration",
                    "load_duration",
                    "prompt_eval_duration",
                    "eval_duration",
                )
                if key in envelope
            },
        )
        return ModelResponse(generated, usage, elapsed)
