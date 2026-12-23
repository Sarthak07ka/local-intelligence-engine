"""Verified patch display and approval export."""

import hashlib
from pathlib import Path

from .runtime import run_lock
from .store import Journal


def verified_patch(history: list[dict]) -> tuple[str, str]:
    for event in reversed(history):
        if event["state"] == "awaiting_approval":
            patch = event["data"]["patch"]
            digest = hashlib.sha256(patch.encode()).hexdigest()
            if digest != event["data"]["digest"]:
                raise ValueError("Verified diff integrity check failed")
            return patch, digest
    raise ValueError("No verified diff")


def approve(state: Path, journal: Journal, run_id: str) -> Path:
    root = state / run_id
    with run_lock(root):
        history = journal.history(run_id)
        if not history or history[-1]["state"] != "awaiting_approval":
            raise ValueError("Run is not awaiting approval")
        patch, digest = verified_patch(history)
        path = root / "repair.diff"
        try:
            with path.open("xb") as stream:
                stream.write(patch.encode())
        except FileExistsError:
            if (
                path.is_symlink()
                or not path.is_file()
                or path.read_bytes() != patch.encode()
            ):
                raise ValueError(
                    "Existing export differs from the verified diff"
                ) from None
        journal.advance(
            run_id, "complete", action="approved_patch_export", digest=digest
        )
        return path
