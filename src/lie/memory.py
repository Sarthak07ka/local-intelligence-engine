"""Standalone local SQLite store for explicit, user-curated memory notes.

Every record is bound to an explicit ``project`` identifier, a validated
``scope``, explicit ``provenance``, and UTC timestamps with optional expiry.
The store performs no automatic collection and makes no external calls.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Literal

__all__ = [
    "SCOPES",
    "MemoryStore",
    "Note",
    "Scope",
]

Scope = Literal["project", "preference", "session", "research"]
SCOPES: Final[frozenset[str]] = frozenset(
    {"project", "preference", "session", "research"}
)

_UTC_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
_UNSET: Final = object()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_utc(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    return _normalize_utc(value, "timestamp").strftime(_UTC_FORMAT)


def _parse_utc(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Stored timestamp is not timezone-aware: {raw!r}")
    return parsed.astimezone(timezone.utc)


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value or value != value.strip():
        raise ValueError(f"{field_name} must be non-empty without surrounding whitespace")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"{field_name} must not contain control characters")
    return value


def _validate_scope(scope: str) -> Scope:
    if not isinstance(scope, str) or scope not in SCOPES:
        allowed = ", ".join(sorted(SCOPES))
        raise ValueError(f"scope must be one of: {allowed}")
    return scope  # type: ignore[return-value]


def _validate_content(content: str) -> str:
    if not isinstance(content, str):
        raise TypeError("content must be a string")
    if not content.strip():
        raise ValueError("content must be non-empty")
    return content


def _validate_provenance(provenance: str) -> str:
    if not isinstance(provenance, str):
        raise TypeError("provenance must be a string")
    if not provenance.strip():
        raise ValueError("provenance must be non-empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in provenance):
        raise ValueError("provenance must not contain control characters")
    return provenance


def _row_to_note(row: tuple[Any, ...]) -> Note:
    note_id, project, scope, content, provenance, created_at, updated_at, expires_at = row
    return Note(
        id=note_id,
        project=project,
        scope=scope,
        content=content,
        provenance=provenance,
        created_at=_parse_utc(created_at),
        updated_at=_parse_utc(updated_at),
        expires_at=_parse_utc(expires_at) if expires_at is not None else None,
    )


@dataclass(frozen=True)
class Note:
    """An immutable, project-scoped user-curated memory record."""

    id: str
    project: str
    scope: Scope
    content: str
    provenance: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None

    def to_dict(self) -> dict[str, str | None]:
        """Serialize this note into a JSON-ready mapping with UTC timestamps."""
        return {
            "id": self.id,
            "project": self.project,
            "scope": self.scope,
            "content": self.content,
            "provenance": self.provenance,
            "created_at": _format_utc(self.created_at),
            "updated_at": _format_utc(self.updated_at),
            "expires_at": _format_utc(self.expires_at) if self.expires_at is not None else None,
        }


class MemoryStore:
    """Local SQLite store for explicit, project-isolated user-curated notes."""

    def __init__(
        self,
        path: Path | str,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if isinstance(path, str):
            if not path.strip() or path == ":memory:":
                raise ValueError("path must be a filesystem path")
            resolved = Path(path)
        elif isinstance(path, Path):
            if str(path) == ":memory:":
                raise ValueError("path must be a filesystem path")
            resolved = path
        else:
            raise TypeError("path must be a Path or str")

        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")

        self.path = resolved
        self._clock: Callable[[], datetime] = clock if clock is not None else _utc_now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    scope TEXT NOT NULL CHECK (
                        scope IN ('project', 'preference', 'session', 'research')
                    ),
                    content TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT
                )
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_notes_project_scope_created
                    ON notes (project, scope, created_at, id)
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None)
        try:
            yield db
        finally:
            db.close()

    def _now(self) -> datetime:
        return _normalize_utc(self._clock(), "clock()")

    def create(
        self,
        project: str,
        scope: Scope,
        content: str,
        provenance: str,
        *,
        expires_at: datetime | None = None,
    ) -> Note:
        """Persist a new user-curated note inside ``project``."""
        project = _validate_identifier(project, "project")
        scope = _validate_scope(scope)
        content = _validate_content(content)
        provenance = _validate_provenance(provenance)
        now = self._now()

        normalized_expiry: datetime | None = None
        if expires_at is not None:
            normalized_expiry = _normalize_utc(expires_at, "expires_at")
            if normalized_expiry <= now:
                raise ValueError("expires_at must be in the future")

        note = Note(
            id=str(uuid.uuid4()),
            project=project,
            scope=scope,
            content=content,
            provenance=provenance,
            created_at=now,
            updated_at=now,
            expires_at=normalized_expiry,
        )
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """
                    INSERT INTO notes (
                        id, project, scope, content, provenance,
                        created_at, updated_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        note.id,
                        note.project,
                        note.scope,
                        note.content,
                        note.provenance,
                        _format_utc(note.created_at),
                        _format_utc(note.updated_at),
                        _format_utc(note.expires_at) if note.expires_at is not None else None,
                    ),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return note

    def get(
        self,
        project: str,
        note_id: str,
        *,
        include_expired: bool = False,
    ) -> Note | None:
        """Return a single note from ``project``, or ``None`` if absent or expired."""
        project = _validate_identifier(project, "project")
        note_id = _validate_identifier(note_id, "note_id")
        now_text = _format_utc(self._now())

        if include_expired:
            query = (
                "SELECT id, project, scope, content, provenance, "
                "created_at, updated_at, expires_at "
                "FROM notes WHERE id = ? AND project = ?"
            )
            params: tuple[Any, ...] = (note_id, project)
        else:
            query = (
                "SELECT id, project, scope, content, provenance, "
                "created_at, updated_at, expires_at "
                "FROM notes WHERE id = ? AND project = ? "
                "AND (expires_at IS NULL OR expires_at > ?)"
            )
            params = (note_id, project, now_text)

        with self._connect() as db:
            row = db.execute(query, params).fetchone()
        return _row_to_note(row) if row is not None else None

    def list(
        self,
        project: str,
        *,
        scope: Scope | None = None,
        include_expired: bool = False,
    ) -> list[Note]:
        """List notes belonging strictly to ``project`` in creation order."""
        project = _validate_identifier(project, "project")
        conditions = ["project = ?"]
        params: list[Any] = [project]

        if scope is not None:
            conditions.append("scope = ?")
            params.append(_validate_scope(scope))
        if not include_expired:
            conditions.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(_format_utc(self._now()))

        where_clause = " AND ".join(conditions)
        query = (
            "SELECT id, project, scope, content, provenance, "
            "created_at, updated_at, expires_at "
            f"FROM notes WHERE {where_clause} ORDER BY created_at ASC, id ASC"
        )
        with self._connect() as db:
            rows = db.execute(query, tuple(params)).fetchall()
        return [_row_to_note(row) for row in rows]

    def update(
        self,
        project: str,
        note_id: str,
        *,
        scope: Scope | object = _UNSET,
        content: str | object = _UNSET,
        provenance: str | object = _UNSET,
        expires_at: datetime | None | object = _UNSET,
    ) -> Note:
        """Update selected fields of an active note in ``project``."""
        project = _validate_identifier(project, "project")
        note_id = _validate_identifier(note_id, "note_id")

        if (
            scope is _UNSET
            and content is _UNSET
            and provenance is _UNSET
            and expires_at is _UNSET
        ):
            raise ValueError("At least one field must be provided to update")

        now = self._now()
        now_text = _format_utc(now)

        validated_scope: Scope | object = (
            _UNSET if scope is _UNSET else _validate_scope(scope)  # type: ignore[arg-type]
        )
        validated_content: str | object = (
            _UNSET if content is _UNSET else _validate_content(content)  # type: ignore[arg-type]
        )
        validated_provenance: str | object = (
            _UNSET
            if provenance is _UNSET
            else _validate_provenance(provenance)  # type: ignore[arg-type]
        )
        validated_expiry: datetime | None | object = _UNSET
        if expires_at is not _UNSET:
            if expires_at is None:
                validated_expiry = None
            else:
                normalized = _normalize_utc(expires_at, "expires_at")  # type: ignore[arg-type]
                if normalized <= now:
                    raise ValueError("expires_at must be in the future")
                validated_expiry = normalized

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    """
                    SELECT id, project, scope, content, provenance,
                           created_at, updated_at, expires_at
                    FROM notes
                    WHERE id = ? AND project = ?
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (note_id, project, now_text),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Active note {note_id!r} not found in project {project!r}")

                current = _row_to_note(row)
                new_scope = current.scope if validated_scope is _UNSET else validated_scope
                new_content = (
                    current.content if validated_content is _UNSET else validated_content
                )
                new_provenance = (
                    current.provenance
                    if validated_provenance is _UNSET
                    else validated_provenance
                )
                new_expiry = (
                    current.expires_at
                    if validated_expiry is _UNSET
                    else validated_expiry
                )

                updated = Note(
                    id=current.id,
                    project=current.project,
                    scope=new_scope,  # type: ignore[arg-type]
                    content=new_content,  # type: ignore[arg-type]
                    provenance=new_provenance,  # type: ignore[arg-type]
                    created_at=current.created_at,
                    updated_at=now,
                    expires_at=new_expiry,  # type: ignore[arg-type]
                )
                db.execute(
                    """
                    UPDATE notes
                    SET scope = ?, content = ?, provenance = ?, updated_at = ?, expires_at = ?
                    WHERE id = ? AND project = ?
                    """,
                    (
                        updated.scope,
                        updated.content,
                        updated.provenance,
                        now_text,
                        _format_utc(updated.expires_at)
                        if updated.expires_at is not None
                        else None,
                        note_id,
                        project,
                    ),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return updated

    def delete(self, project: str, note_id: str) -> bool:
        """Delete a note belonging strictly to ``project`` (including if expired)."""
        project = _validate_identifier(project, "project")
        note_id = _validate_identifier(note_id, "note_id")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cursor = db.execute(
                    "DELETE FROM notes WHERE id = ? AND project = ?",
                    (note_id, project),
                )
                deleted = cursor.rowcount > 0
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return deleted

    def export(
        self,
        project: str,
        *,
        scope: Scope | None = None,
        include_expired: bool = False,
    ) -> dict[str, Any]:
        """Export notes for ``project`` as a JSON-serializable dictionary."""
        project = _validate_identifier(project, "project")
        now = self._now()
        notes = self.list(project, scope=scope, include_expired=include_expired)
        return {
            "project": project,
            "exported_at": _format_utc(now),
            "notes": [note.to_dict() for note in notes],
        }
