"""Opt-in structured proposals from hosted repair models."""

import json
import math
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .model import ModelError, Proposal, _build_prompt, _read_bounded, _RejectRedirects

API_ROOTS = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com/v1",
}
CONFIG_LIMIT = 16 * 1024


class RemoteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal[
        "openai", "openrouter", "nvidia", "gemini", "anthropic", "compatible"
    ]
    model: str = Field(min_length=1, max_length=150)
    token_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=80)
    base_url: str | None = Field(default=None, max_length=1024)
    allow_source_upload: Literal[True]
    allow_paid: bool = False
    budget_microusd: int = Field(default=0, ge=0, le=100_000_000)
    input_microusd_per_million: int = Field(ge=0, le=10_000_000_000)
    output_microusd_per_million: int = Field(ge=0, le=10_000_000_000)
    context_limit: int = Field(default=32000, ge=512, le=2_000_000)
    output_limit: int = Field(default=4096, ge=128, le=32768)
    structured_json: bool = True

    @classmethod
    def load(cls, path: Path):
        with path.open("rb") as stream:
            payload = stream.read(CONFIG_LIMIT + 1)
        if len(payload) > CONFIG_LIMIT:
            raise ValueError("Hosted provider config exceeds 16 KiB")
        return cls.model_validate_json(payload)


class RemoteModel:
    def __init__(self, config: RemoteConfig):
        self.config = config
        base = (
            config.base_url
            if config.provider == "compatible"
            else API_ROOTS[config.provider]
        )
        if not base or (config.base_url and config.provider != "compatible"):
            raise ValueError(
                "Only custom compatible providers accept a custom API root"
            )
        target = urlsplit(base)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.password is not None
            or target.query
            or target.fragment
            or any(char.isspace() or char == "\\" for char in base)
        ):
            raise ValueError("Hosted provider roots must use HTTPS without credentials")
        if (
            config.input_microusd_per_million or config.output_microusd_per_million
        ) and (not config.allow_paid or not config.budget_microusd):
            raise ValueError(
                "Non-zero configured pricing requires paid authorization and a budget"
            )
        self.root = base.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _RejectRedirects(),
        )
        self.reserved_microusd = 0
        self.last_attempts: list[dict] = []

    def build_request(self, prompt: str, token: str) -> urllib.request.Request:
        config = self.config
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        payload = {
            "model": config.model,
            "messages": [{"role": "user", "content": prompt}],
        }
        if config.provider == "anthropic":
            path = "/messages"
            headers.update({"x-api-key": token, "anthropic-version": "2023-06-01"})
            payload.update(
                {
                    "max_tokens": config.output_limit,
                    "tools": [
                        {
                            "name": "propose_repair",
                            "description": "Return a structured source repair proposal",
                            "input_schema": Proposal.model_json_schema(),
                        }
                    ],
                    "tool_choice": {"type": "tool", "name": "propose_repair"},
                }
            )
        else:
            path = "/chat/completions"
            headers["Authorization"] = "Bearer " + token
            payload[
                "max_completion_tokens" if config.provider == "openai" else "max_tokens"
            ] = config.output_limit
            payload["stream"] = False
            if config.structured_json:
                payload["response_format"] = {"type": "json_object"}
        return urllib.request.Request(
            self.root + path,
            data=json.dumps(payload).encode(),
            headers=headers,
            method="POST",
        )

    def _complete(self, request: urllib.request.Request) -> dict:
        try:
            with self.opener.open(request, timeout=45) as response:
                result = json.loads(_read_bounded(response))
        except urllib.error.HTTPError as error:
            error.close()
            raise ModelError(f"Hosted provider returned HTTP {error.code}") from None
        except (OSError, UnicodeError, ValueError):
            raise ModelError("Hosted provider did not return valid JSON") from None
        if not isinstance(result, dict):
            raise ModelError("Hosted provider returned an invalid response")
        return result

    def propose(self, goal: str, files: dict[str, str], failure: str) -> Proposal:
        self.last_attempts = []
        prompt = _build_prompt(goal, files, failure)
        config = self.config
        conservative_input = len(prompt.encode()) + 1024
        if conservative_input + config.output_limit > config.context_limit:
            raise ModelError(
                "Conservative request size exceeds the configured context limit"
            )
        reservation = math.ceil(
            (
                conservative_input * config.input_microusd_per_million
                + config.output_limit * config.output_microusd_per_million
            )
            / 1_000_000
        )
        if self.reserved_microusd + reservation > config.budget_microusd:
            raise ModelError("Request would exceed the configured estimated budget")
        token = os.environ.get(config.token_env)
        if not token or any(char in token for char in "\r\n"):
            raise ModelError("Hosted provider credential is unavailable")
        self.reserved_microusd += reservation
        observation = {
            "provider": config.provider,
            "model": config.model,
            "reserved_microusd": reservation,
            "result": "provider_error",
        }
        self.last_attempts.append(observation)
        result = self._complete(self.build_request(prompt, token))
        usage = result.get("usage", {})
        if isinstance(usage, dict):
            for field in (
                "prompt_tokens",
                "completion_tokens",
                "input_tokens",
                "output_tokens",
            ):
                tokens = usage.get(field)
                if type(tokens) is int and tokens >= 0:
                    observation[field] = tokens
        try:
            if config.provider == "anthropic":
                payload = next(
                    part["input"]
                    for part in result["content"]
                    if part.get("type") == "tool_use"
                    and part.get("name") == "propose_repair"
                )
                proposal = Proposal.model_validate(payload)
            else:
                proposal = Proposal.model_validate_json(
                    result["choices"][0]["message"]["content"]
                )
        except (
            AttributeError,
            IndexError,
            KeyError,
            StopIteration,
            TypeError,
            ValidationError,
        ):
            raise ModelError(
                "Hosted provider did not return a valid proposal"
            ) from None
        observation["result"] = "proposal"
        return proposal
