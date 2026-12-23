"""Pydantic response contracts for Auto Debug model calls."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ModelOutputError(ValueError):
    """Raised when a model response cannot be parsed into the expected schema."""


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1, max_length=500)
    action: str = Field(min_length=1, max_length=32)
    old: str = Field(default="", max_length=200_000)
    new: str = Field(max_length=200_000)


class ReviewBug(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    file: str = Field(min_length=1, max_length=500)
    line: int = Field(ge=1, le=10_000_000)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4_000)
    confidence: Literal["high", "medium", "low"] = "medium"


class ReviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bugs: list[ReviewBug] = Field(max_length=8)


class ProofProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plan: str = Field(min_length=1, max_length=4_000)
    test_content: str = Field(min_length=1, max_length=100_000)


class FixProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plan: str = Field(min_length=1, max_length=4_000)
    edits: list[Edit] = Field(min_length=1, max_length=12)


class BaselineTestFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=1, max_length=100_000)


class BaselineTestsProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plan: str = Field(min_length=1, max_length=4_000)
    files: list[BaselineTestFile] = Field(min_length=1, max_length=12)


def _validation_summary(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in item.get('loc', ()) or ('<root>',))}: {item.get('msg')}"
        for item in error.errors(include_url=False)[:5]
    )


def parse_model_output(schema: type[BaseModel], text: str) -> BaseModel:
    """Validate one JSON object (or a single fenced JSON block) strictly."""
    if not isinstance(text, str) or not text.strip():
        raise ModelOutputError("Model response contained no JSON text")
    candidate = text.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if (
            len(lines) >= 2
            and lines[0].startswith("```")
            and lines[-1].strip() == "```"
        ):
            candidate = "\n".join(lines[1:-1]).strip()
    try:
        return schema.model_validate_json(candidate)
    except ValidationError as error:
        raise ModelOutputError(_validation_summary(error)) from error
