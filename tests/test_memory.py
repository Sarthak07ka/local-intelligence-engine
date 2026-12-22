from __future__ import annotations

import json
import sqlite3
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lie.memory import SCOPES, MemoryStore, Note


class _ManualClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


def _make_store(tmp_path: Path) -> tuple[MemoryStore, _ManualClock]:
    clock = _ManualClock(datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc))
    store = MemoryStore(tmp_path / "memory" / "notes.sqlite", clock=clock)
    return store, clock


def test_note_is_frozen_and_persists_across_reopen(tmp_path: Path) -> None:
    store, clock = _make_store(tmp_path)
    note = store.create(
        "alpha",
        "project",
        "Keep tests isolated from fixtures.",
        "user:cli",
    )
    assert isinstance(note, Note)
    assert note.created_at == clock.now
    assert note.updated_at == clock.now
    assert note.expires_at is None
    with pytest.raises(FrozenInstanceError):
        note.content = "mutated"  # type: ignore[misc]

    reopened = MemoryStore(store.path, clock=clock)
    loaded = reopened.get("alpha", note.id)
    assert loaded == note


def test_all_supported_scopes_and_filtering(tmp_path: Path) -> None:
    store, _ = _make_store(tmp_path)
    assert SCOPES == {"project", "preference", "session", "research"}

    created = {
        scope: store.create("alpha", scope, f"note for {scope}", f"user:{scope}")  # type: ignore[arg-type]
        for scope in sorted(SCOPES)
    }
    listed = store.list("alpha")
    assert {n.id for n in listed} == {n.id for n in created.values()}

    for scope, expected in created.items():
        scoped = store.list("alpha", scope=scope)  # type: ignore[arg-type]
        assert scoped == [expected]


def test_strict_project_isolation_across_all_operations(tmp_path: Path) -> None:
    store, clock = _make_store(tmp_path)
    alpha_note = store.create("alpha", "preference", "Prefer concise diffs.", "user:a")
    beta_note = store.create("beta", "preference", "Prefer verbose logs.", "user:b")

    assert store.get("alpha", beta_note.id) is None
    assert store.get("beta", alpha_note.id) is None
    assert store.get("alpha", beta_note.id, include_expired=True) is None

    assert store.list("alpha") == [alpha_note]
    assert store.list("beta") == [beta_note]
    assert store.list("gamma") == []

    with pytest.raises(KeyError):
        store.update("alpha", beta_note.id, content="hijack")
    assert store.get("beta", beta_note.id) == beta_note

    assert store.delete("alpha", beta_note.id) is False
    assert store.get("beta", beta_note.id) == beta_note

    exported = store.export("alpha")
    assert exported["project"] == "alpha"
    assert exported["exported_at"] == "2026-12-22T12:00:00.000000Z"
    assert [item["id"] for item in exported["notes"]] == [alpha_note.id]
    assert json.loads(json.dumps(exported)) == exported

    clock.advance(timedelta(minutes=1))
    assert store.delete("beta", beta_note.id) is True
    assert store.get("beta", beta_note.id) is None
    assert store.get("alpha", alpha_note.id) == alpha_note


def test_utc_expiry_boundaries_and_offset_normalization(tmp_path: Path) -> None:
    store, clock = _make_store(tmp_path)
    ist = timezone(timedelta(hours=5, minutes=30))
    # Equivalent to 2026-12-22T12:05:00Z
    expires_ist = datetime(2026, 12, 22, 17, 35, 0, tzinfo=ist)
    note = store.create(
        "alpha",
        "session",
        "Temporary hypothesis.",
        "user:session",
        expires_at=expires_ist,
    )
    assert note.expires_at == datetime(2026, 12, 22, 12, 5, 0, tzinfo=timezone.utc)
    assert note.expires_at.tzinfo == timezone.utc

    # Just before expiry: still visible.
    clock.advance(timedelta(minutes=4, seconds=59))
    assert store.get("alpha", note.id) == note
    assert store.list("alpha") == [note]

    # Exactly at expiry: expired by default, visible only with include_expired.
    clock.advance(timedelta(seconds=1))
    assert store.get("alpha", note.id) is None
    assert store.get("alpha", note.id, include_expired=True) == note
    assert store.list("alpha") == []
    assert store.list("alpha", include_expired=True) == [note]
    assert store.export("alpha")["notes"] == []
    assert [n["id"] for n in store.export("alpha", include_expired=True)["notes"]] == [
        note.id
    ]

    with pytest.raises(KeyError):
        store.update("alpha", note.id, content="revive?")

    # Expired notes can still be explicitly purged within their own project.
    assert store.delete("alpha", note.id) is True
    assert store.get("alpha", note.id, include_expired=True) is None


def test_editing_fields_clearing_expiry_and_preserving_provenance_audit(
    tmp_path: Path,
) -> None:
    store, clock = _make_store(tmp_path)
    initial_expiry = clock.now + timedelta(hours=1)
    note = store.create(
        "alpha",
        "research",
        "Initial finding.",
        "docs/research/a.md",
        expires_at=initial_expiry,
    )

    clock.advance(timedelta(minutes=10))
    edited = store.update(
        "alpha",
        note.id,
        content="Refined finding.",
        provenance="docs/research/b.md",
    )
    assert edited.id == note.id
    assert edited.project == "alpha"
    assert edited.scope == "research"
    assert edited.content == "Refined finding."
    assert edited.provenance == "docs/research/b.md"
    assert edited.created_at == note.created_at
    assert edited.updated_at == clock.now
    assert edited.expires_at == initial_expiry

    clock.advance(timedelta(minutes=10))
    cleared = store.update(
        "alpha",
        note.id,
        scope="project",
        expires_at=None,
    )
    assert cleared.scope == "project"
    assert cleared.content == "Refined finding."
    assert cleared.provenance == "docs/research/b.md"
    assert cleared.created_at == note.created_at
    assert cleared.updated_at == clock.now
    assert cleared.expires_at is None

    # After the original expiry time passes, the note remains active.
    clock.advance(timedelta(hours=2))
    assert store.get("alpha", note.id) == cleared

    # Setting a new future expiry works; setting a past expiry fails atomically.
    future_expiry = clock.now + timedelta(minutes=30)
    with pytest.raises(ValueError, match="future"):
        store.update("alpha", note.id, content="should not stick", expires_at=clock.now)
    assert store.get("alpha", note.id) == cleared

    rescheduled = store.update("alpha", note.id, expires_at=future_expiry)
    assert rescheduled.expires_at == future_expiry


def test_validation_and_sql_injection_safety(tmp_path: Path) -> None:
    store, clock = _make_store(tmp_path)

    with pytest.raises(ValueError, match="filesystem path"):
        MemoryStore(":memory:")

    with pytest.raises(ValueError, match="scope"):
        store.create("alpha", "global", "bad scope", "user")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="timezone-aware"):
        store.create(
            "alpha",
            "project",
            "naive time",
            "user",
            expires_at=datetime(2027, 1, 1, 0, 0, 0),
        )

    with pytest.raises(ValueError, match="future"):
        store.create("alpha", "project", "past time", "user", expires_at=clock.now)

    with pytest.raises(ValueError, match="project"):
        store.create(" alpha ", "project", "padded project", "user")

    with pytest.raises(ValueError, match="provenance"):
        store.create("alpha", "project", "no provenance", "   ")

    with pytest.raises(ValueError, match="content"):
        store.create("alpha", "project", "  \n\t ", "user")

    note = store.create("alpha", "project", "Safe note", "user")
    with pytest.raises(ValueError, match="At least one field"):
        store.update("alpha", note.id)

    hostile_project = "alpha' OR '1'='1"
    hostile_content = "'); DROP TABLE notes; --"
    hostile_note = store.create(hostile_project, "project", hostile_content, "user:test")
    assert store.list(hostile_project) == [hostile_note]
    assert store.list("alpha") == [note]

    # Confirm SQLite table schema enforces valid scopes even for direct inserts.
    with sqlite3.connect(store.path) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """
                INSERT INTO notes (
                    id, project, scope, content, provenance,
                    created_at, updated_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "bad-id",
                    "alpha",
                    "invalid",
                    "x",
                    "user",
                    "2026-12-22T12:00:00.000000Z",
                    "2026-12-22T12:00:00.000000Z",
                    None,
                ),
            )
