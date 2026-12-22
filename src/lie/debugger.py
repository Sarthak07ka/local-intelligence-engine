"""Classify reproducible Python diagnostics and detect repeated repairs."""

import hashlib
import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Diagnosis:
    category: str
    locations: tuple[str, ...]
    fingerprint: str


def diagnose(output: str) -> Diagnosis:
    patterns = {
        "syntax": r"SyntaxError|IndentationError",
        "dependency": r"ModuleNotFoundError|ImportError",
        "type": r"TypeError",
        "test": r"AssertionError|^FAIL:",
        "resource": r"MemoryError|ResourceWarning",
        "runtime": r"^ERROR:|Traceback",
    }
    category = next(
        (
            name
            for name, pattern in patterns.items()
            if re.search(pattern, output, re.M)
        ),
        "unknown",
    )
    locations = tuple(
        dict.fromkeys(
            f"{path}:{line}"
            for path, line in re.findall(
                r'File "/workspace/([^"\n]+)", line (\d+)', output
            )
        )
    )
    normalized = re.sub(r"Ran \d+ tests? in [\d.]+s", "test run", output)
    fingerprint = hashlib.sha256(normalized.encode()).hexdigest()
    return Diagnosis(category, locations, fingerprint)


def patch_identity(edits: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(edits, sort_keys=True).encode()).hexdigest()


def test_count(output: str) -> int:
    matches = re.findall(r"^Ran (\d+) tests? in [\d.]+s$", output, re.M)
    return int(matches[-1]) if matches else 0


def test_outcomes(output: str) -> dict[str, str]:
    return dict(
        re.findall(
            r"^([^\n]+? \([^\n]+\)) \.\.\. (ok|FAIL|ERROR|skipped[^\n]*|expected failure|unexpected success)$",
            output,
            re.MULTILINE,
        )
    )
