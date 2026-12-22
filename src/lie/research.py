"""Local SQLite store for explicit research sources, citations, and claims.

Every record is bound to an explicit ``project`` identifier. Sources are
explicitly supplied UTF-8 text with title and provenance (plus optional
``http``/``https`` URL), deduplicated per project by SHA-256 content digest.
Sources, evidence spans, and claims are immutable once stored. The module
performs no network access or external calls and generates no synthetic
citations.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

__all__ = [
    "CLAIM_KINDS",
    "MAX_CLAIM_EVIDENCE",
    "MAX_EVIDENCE_SPAN_LINES",
    "MAX_EXCERPT_CHARS",
    "MAX_IDENTIFIER_CHARS",
    "MAX_NOTE_CHARS",
    "MAX_PROVENANCE_CHARS",
    "MAX_SOURCE_BYTES",
    "MAX_SOURCE_LINES",
    "MAX_STATEMENT_CHARS",
    "MAX_TITLE_CHARS",
    "MAX_URL_CHARS",
    "Claim",
    "ClaimKind",
    "Evidence",
    "ResearchStore",
    "Source",
]

ClaimKind = Literal["verified", "hypothesis", "inference"]
CLAIM_KINDS: Final[frozenset[str]] = frozenset({"verified", "hypothesis", "inference"})
_REPORT_KIND_ORDER: Final[tuple[ClaimKind, ...]] = (
    "verified",
    "inference",
    "hypothesis",
)

MAX_IDENTIFIER_CHARS: Final = 256
MAX_TITLE_CHARS: Final = 500
MAX_URL_CHARS: Final = 2048
MAX_PROVENANCE_CHARS: Final = 500
MAX_SOURCE_BYTES: Final = 1024 * 1024
MAX_SOURCE_LINES: Final = 50_000
MAX_STATEMENT_CHARS: Final = 4000
MAX_NOTE_CHARS: Final = 2000
MAX_EVIDENCE_SPAN_LINES: Final = 200
MAX_EXCERPT_CHARS: Final = 8000
MAX_CLAIM_EVIDENCE: Final = 64

_UTC_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
_BACKTICK_RUN_RE: Final = re.compile(r"`+")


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


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value or value != value.strip():
        raise ValueError(f"{field_name} must be non-empty without surrounding whitespace")
    if len(value) > MAX_IDENTIFIER_CHARS:
        raise ValueError(f"{field_name} exceeds maximum length of {MAX_IDENTIFIER_CHARS}")
    if _has_control_chars(value):
        raise ValueError(f"{field_name} must not contain control characters")
    return value


def _validate_single_line_text(
    value: str,
    field_name: str,
    *,
    max_chars: int,
) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value.strip():
        raise ValueError(f"{field_name} must be non-empty")
    if len(value) > max_chars:
        raise ValueError(f"{field_name} exceeds maximum length of {max_chars}")
    if _has_control_chars(value):
        raise ValueError(f"{field_name} must not contain control characters")
    return value


def _validate_url(url: str | None) -> str | None:
    if url is None:
        return None
    if not isinstance(url, str):
        raise TypeError("url must be a string or None")
    if not url or url != url.strip():
        raise ValueError("url must be non-empty without surrounding whitespace")
    if len(url) > MAX_URL_CHARS:
        raise ValueError(f"url exceeds maximum length of {MAX_URL_CHARS}")
    if _has_control_chars(url) or any(ch.isspace() for ch in url):
        raise ValueError("url must not contain whitespace or control characters")
    if "<" in url or ">" in url:
        raise ValueError("url must not contain angle brackets")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("url must be a valid http or https URL")
    return url


def _normalize_source_text(text: str) -> tuple[str, list[str], int, str]:
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if "\x00" in text:
        raise ValueError("text must not contain NUL bytes")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    try:
        encoded = normalized.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("text must be valid UTF-8") from error
    byte_count = len(encoded)
    if byte_count == 0 or not normalized.strip():
        raise ValueError("text must be non-empty")
    if byte_count > MAX_SOURCE_BYTES:
        raise ValueError(f"text exceeds maximum size of {MAX_SOURCE_BYTES} bytes")
    lines = _split_lines(normalized)
    if len(lines) > MAX_SOURCE_LINES:
        raise ValueError(f"text exceeds maximum line count of {MAX_SOURCE_LINES}")
    digest = hashlib.sha256(encoded).hexdigest()
    return normalized, lines, byte_count, digest


def _split_lines(text: str) -> list[str]:
    if not text:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _validate_line_number(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")
    if value < 1:
        raise ValueError(f"{field_name} must be >= 1")
    return value


def _validate_claim_kind(kind: str) -> ClaimKind:
    if not isinstance(kind, str) or kind not in CLAIM_KINDS:
        allowed = ", ".join(sorted(CLAIM_KINDS))
        raise ValueError(f"kind must be one of: {allowed}")
    return kind  # type: ignore[return-value]


def _validate_evidence_ids(evidence_ids: Sequence[str]) -> tuple[str, ...]:
    if isinstance(evidence_ids, (str, bytes, bytearray)) or not isinstance(
        evidence_ids, Sequence
    ):
        raise TypeError("evidence_ids must be a sequence of strings")
    if len(evidence_ids) > MAX_CLAIM_EVIDENCE:
        raise ValueError(
            f"evidence_ids exceeds maximum count of {MAX_CLAIM_EVIDENCE}"
        )
    unique: set[str] = set()
    for item in evidence_ids:
        unique.add(_validate_identifier(item, "evidence_id"))
    return tuple(sorted(unique))


def _format_span(start_line: int, end_line: int) -> str:
    if start_line == end_line:
        return f"L{start_line}"
    return f"L{start_line}-L{end_line}"


def _longest_backtick_run(text: str) -> int:
    return max((len(match.group(0)) for match in _BACKTICK_RUN_RE.finditer(text)), default=0)


def _code_span(value: str) -> str:
    fence = "`" * (_longest_backtick_run(value) + 1)
    if value.startswith("`") or value.endswith("`"):
        return f"{fence} {value} {fence}"
    return f"{fence}{value}{fence}"


def _code_fence(text: str) -> str:
    return "`" * max(3, _longest_backtick_run(text) + 1)


def _row_to_source(row: tuple[Any, ...]) -> Source:
    (
        source_id,
        project,
        title,
        url,
        provenance,
        digest,
        line_count,
        byte_count,
        created_at,
    ) = row
    return Source(
        id=source_id,
        project=project,
        title=title,
        url=url,
        provenance=provenance,
        digest=digest,
        line_count=line_count,
        byte_count=byte_count,
        created_at=_parse_utc(created_at),
    )


def _row_to_evidence(row: tuple[Any, ...]) -> Evidence:
    (
        evidence_id,
        project,
        source_id,
        start_line,
        end_line,
        excerpt,
        excerpt_digest,
        note,
        created_at,
    ) = row
    return Evidence(
        id=evidence_id,
        project=project,
        source_id=source_id,
        start_line=start_line,
        end_line=end_line,
        excerpt=excerpt,
        excerpt_digest=excerpt_digest,
        note=note,
        created_at=_parse_utc(created_at),
    )


@dataclass(frozen=True)
class Source:
    """Metadata for an immutable, project-scoped imported source document."""

    id: str
    project: str
    title: str
    url: str | None
    provenance: str
    digest: str
    line_count: int
    byte_count: int
    created_at: datetime

    def to_dict(self) -> dict[str, str | int | None]:
        """Serialize source metadata into a JSON-ready dictionary."""
        return {
            "id": self.id,
            "project": self.project,
            "title": self.title,
            "url": self.url,
            "provenance": self.provenance,
            "digest": self.digest,
            "line_count": self.line_count,
            "byte_count": self.byte_count,
            "created_at": _format_utc(self.created_at),
        }


@dataclass(frozen=True)
class Evidence:
    """An immutable citation referencing a valid line span in a source."""

    id: str
    project: str
    source_id: str
    start_line: int
    end_line: int
    excerpt: str
    excerpt_digest: str
    note: str | None
    created_at: datetime

    def to_dict(self) -> dict[str, str | int | None]:
        """Serialize this evidence reference into a JSON-ready dictionary."""
        return {
            "id": self.id,
            "project": self.project,
            "source_id": self.source_id,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "excerpt": self.excerpt,
            "excerpt_digest": self.excerpt_digest,
            "note": self.note,
            "created_at": _format_utc(self.created_at),
        }


@dataclass(frozen=True)
class Claim:
    """An immutable classified claim with its linked evidence identifiers."""

    id: str
    project: str
    kind: ClaimKind
    statement: str
    evidence_ids: tuple[str, ...]
    created_at: datetime

    def to_dict(self) -> dict[str, str | list[str]]:
        """Serialize this claim into a JSON-ready dictionary."""
        return {
            "id": self.id,
            "project": self.project,
            "kind": self.kind,
            "statement": self.statement,
            "evidence_ids": list(self.evidence_ids),
            "created_at": _format_utc(self.created_at),
        }


class ResearchStore:
    """Local SQLite store for project-isolated research sources and claims."""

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
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT,
                    provenance TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    text TEXT NOT NULL,
                    line_count INTEGER NOT NULL CHECK (line_count > 0),
                    byte_count INTEGER NOT NULL CHECK (byte_count > 0),
                    created_at TEXT NOT NULL,
                    UNIQUE (project, digest),
                    UNIQUE (project, id)
                ) STRICT;

                CREATE TABLE IF NOT EXISTS evidence (
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    start_line INTEGER NOT NULL CHECK (start_line >= 1),
                    end_line INTEGER NOT NULL CHECK (end_line >= start_line),
                    excerpt TEXT NOT NULL,
                    excerpt_digest TEXT NOT NULL,
                    note TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE (project, id),
                    FOREIGN KEY (project, source_id) REFERENCES sources (project, id)
                ) STRICT;

                CREATE TABLE IF NOT EXISTS claims (
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (
                        kind IN ('verified', 'hypothesis', 'inference')
                    ),
                    statement TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (project, id)
                ) STRICT;

                CREATE TABLE IF NOT EXISTS claim_evidence (
                    project TEXT NOT NULL,
                    claim_id TEXT NOT NULL,
                    evidence_id TEXT NOT NULL,
                    PRIMARY KEY (project, claim_id, evidence_id),
                    FOREIGN KEY (project, claim_id) REFERENCES claims (project, id),
                    FOREIGN KEY (project, evidence_id) REFERENCES evidence (project, id)
                ) STRICT;

                CREATE INDEX IF NOT EXISTS idx_sources_project_created
                    ON sources (project, created_at, id);

                CREATE INDEX IF NOT EXISTS idx_evidence_project_source
                    ON evidence (project, source_id, start_line, end_line, id);

                CREATE INDEX IF NOT EXISTS idx_claims_project_kind
                    ON claims (project, kind, created_at, id);

                CREATE TRIGGER IF NOT EXISTS sources_no_update
                BEFORE UPDATE ON sources
                BEGIN
                    SELECT RAISE(ABORT, 'sources are immutable');
                END;

                CREATE TRIGGER IF NOT EXISTS sources_no_delete
                BEFORE DELETE ON sources
                BEGIN
                    SELECT RAISE(ABORT, 'sources are immutable');
                END;

                CREATE TRIGGER IF NOT EXISTS evidence_no_update
                BEFORE UPDATE ON evidence
                BEGIN
                    SELECT RAISE(ABORT, 'evidence is immutable');
                END;

                CREATE TRIGGER IF NOT EXISTS evidence_no_delete
                BEFORE DELETE ON evidence
                BEGIN
                    SELECT RAISE(ABORT, 'evidence is immutable');
                END;

                CREATE TRIGGER IF NOT EXISTS claims_no_update
                BEFORE UPDATE ON claims
                BEGIN
                    SELECT RAISE(ABORT, 'claims are immutable');
                END;

                CREATE TRIGGER IF NOT EXISTS claims_no_delete
                BEFORE DELETE ON claims
                BEGIN
                    SELECT RAISE(ABORT, 'claims are immutable');
                END;

                CREATE TRIGGER IF NOT EXISTS claim_evidence_no_update
                BEFORE UPDATE ON claim_evidence
                BEGIN
                    SELECT RAISE(ABORT, 'claim_evidence is immutable');
                END;

                CREATE TRIGGER IF NOT EXISTS claim_evidence_no_delete
                BEFORE DELETE ON claim_evidence
                BEGIN
                    SELECT RAISE(ABORT, 'claim_evidence is immutable');
                END;
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA busy_timeout = 5000")
            yield db
        finally:
            db.close()

    def _now(self) -> datetime:
        return _normalize_utc(self._clock(), "clock()")

    def import_source(
        self,
        project: str,
        title: str,
        text: str,
        provenance: str,
        *,
        url: str | None = None,
    ) -> Source:
        """Import caller-provided UTF-8 text into ``project``.

        Deduplicates per project by SHA-256 digest of the line-ending-normalized
        text. When the same digest already exists in ``project``, returns the
        existing immutable ``Source`` without modifying its metadata.
        """
        project = _validate_identifier(project, "project")
        title = _validate_single_line_text(title, "title", max_chars=MAX_TITLE_CHARS)
        provenance = _validate_single_line_text(
            provenance, "provenance", max_chars=MAX_PROVENANCE_CHARS
        )
        validated_url = _validate_url(url)
        normalized, lines, byte_count, digest = _normalize_source_text(text)
        now = self._now()
        source = Source(
            id=str(uuid.uuid4()),
            project=project,
            title=title,
            url=validated_url,
            provenance=provenance,
            digest=digest,
            line_count=len(lines),
            byte_count=byte_count,
            created_at=now,
        )
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    """
                    SELECT id, project, title, url, provenance,
                           digest, line_count, byte_count, created_at
                    FROM sources
                    WHERE project = ? AND digest = ?
                    """,
                    (project, digest),
                ).fetchone()
                if existing is not None:
                    db.execute("COMMIT")
                    return _row_to_source(existing)
                db.execute(
                    """
                    INSERT INTO sources (
                        id, project, title, url, provenance,
                        digest, text, line_count, byte_count, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source.id,
                        source.project,
                        source.title,
                        source.url,
                        source.provenance,
                        source.digest,
                        normalized,
                        source.line_count,
                        source.byte_count,
                        _format_utc(source.created_at),
                    ),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return source

    def get_source(self, project: str, source_id: str) -> Source | None:
        """Return source metadata from ``project``, or ``None`` if absent."""
        project = _validate_identifier(project, "project")
        source_id = _validate_identifier(source_id, "source_id")
        with self._connect() as db:
            row = db.execute(
                """
                SELECT id, project, title, url, provenance,
                       digest, line_count, byte_count, created_at
                FROM sources
                WHERE project = ? AND id = ?
                """,
                (project, source_id),
            ).fetchone()
        return _row_to_source(row) if row is not None else None

    def get_source_text(self, project: str, source_id: str) -> str | None:
        """Return the stored UTF-8 text for a source in ``project``."""
        project = _validate_identifier(project, "project")
        source_id = _validate_identifier(source_id, "source_id")
        with self._connect() as db:
            row = db.execute(
                "SELECT text FROM sources WHERE project = ? AND id = ?",
                (project, source_id),
            ).fetchone()
        return row[0] if row is not None else None

    def list_sources(self, project: str) -> list[Source]:
        """List sources in ``project`` in deterministic order."""
        project = _validate_identifier(project, "project")
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT id, project, title, url, provenance,
                       digest, line_count, byte_count, created_at
                FROM sources
                WHERE project = ?
                ORDER BY lower(title) ASC, title ASC, digest ASC
                """,
                (project,),
            ).fetchall()
        return [_row_to_source(row) for row in rows]

    def add_evidence(
        self,
        project: str,
        source_id: str,
        start_line: int,
        end_line: int,
        *,
        note: str | None = None,
    ) -> Evidence:
        """Create an immutable citation to an inclusive 1-indexed line span."""
        project = _validate_identifier(project, "project")
        source_id = _validate_identifier(source_id, "source_id")
        start_line = _validate_line_number(start_line, "start_line")
        end_line = _validate_line_number(end_line, "end_line")
        if end_line < start_line:
            raise ValueError("end_line must be >= start_line")
        if (end_line - start_line + 1) > MAX_EVIDENCE_SPAN_LINES:
            raise ValueError(
                f"evidence span exceeds maximum of {MAX_EVIDENCE_SPAN_LINES} lines"
            )
        validated_note: str | None = None
        if note is not None:
            validated_note = _validate_single_line_text(
                note, "note", max_chars=MAX_NOTE_CHARS
            )
        now = self._now()

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT text, line_count FROM sources WHERE project = ? AND id = ?",
                    (project, source_id),
                ).fetchone()
                if row is None:
                    raise ValueError(
                        f"Source {source_id!r} not found in project {project!r}"
                    )
                text, line_count = row
                lines = _split_lines(text)
                if len(lines) != line_count:
                    raise ValueError("Stored source line count does not match content")
                if end_line > line_count:
                    raise ValueError(
                        f"line span {start_line}-{end_line} exceeds source length "
                        f"({line_count} lines)"
                    )
                excerpt = "\n".join(lines[start_line - 1 : end_line])
                if not excerpt.strip():
                    raise ValueError("evidence line span must not be blank")
                if len(excerpt) > MAX_EXCERPT_CHARS:
                    raise ValueError(
                        f"evidence excerpt exceeds maximum length of {MAX_EXCERPT_CHARS}"
                    )
                evidence = Evidence(
                    id=str(uuid.uuid4()),
                    project=project,
                    source_id=source_id,
                    start_line=start_line,
                    end_line=end_line,
                    excerpt=excerpt,
                    excerpt_digest=_sha256_text(excerpt),
                    note=validated_note,
                    created_at=now,
                )
                db.execute(
                    """
                    INSERT INTO evidence (
                        id, project, source_id, start_line, end_line,
                        excerpt, excerpt_digest, note, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        evidence.id,
                        evidence.project,
                        evidence.source_id,
                        evidence.start_line,
                        evidence.end_line,
                        evidence.excerpt,
                        evidence.excerpt_digest,
                        evidence.note,
                        _format_utc(evidence.created_at),
                    ),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return evidence

    def get_evidence(self, project: str, evidence_id: str) -> Evidence | None:
        """Return an evidence reference from ``project``, or ``None`` if absent."""
        project = _validate_identifier(project, "project")
        evidence_id = _validate_identifier(evidence_id, "evidence_id")
        with self._connect() as db:
            row = db.execute(
                """
                SELECT id, project, source_id, start_line, end_line,
                       excerpt, excerpt_digest, note, created_at
                FROM evidence
                WHERE project = ? AND id = ?
                """,
                (project, evidence_id),
            ).fetchone()
        return _row_to_evidence(row) if row is not None else None

    def list_evidence(
        self,
        project: str,
        *,
        source_id: str | None = None,
    ) -> list[Evidence]:
        """List evidence references in ``project`` in deterministic order."""
        project = _validate_identifier(project, "project")
        if source_id is not None:
            source_id = _validate_identifier(source_id, "source_id")
            query = (
                "SELECT id, project, source_id, start_line, end_line, "
                "excerpt, excerpt_digest, note, created_at "
                "FROM evidence WHERE project = ? AND source_id = ? "
                "ORDER BY start_line ASC, end_line ASC, excerpt_digest ASC, id ASC"
            )
            params: tuple[Any, ...] = (project, source_id)
        else:
            query = (
                "SELECT id, project, source_id, start_line, end_line, "
                "excerpt, excerpt_digest, note, created_at "
                "FROM evidence WHERE project = ? "
                "ORDER BY source_id ASC, start_line ASC, end_line ASC, "
                "excerpt_digest ASC, id ASC"
            )
            params = (project,)
        with self._connect() as db:
            rows = db.execute(query, params).fetchall()
        return [_row_to_evidence(row) for row in rows]

    def add_claim(
        self,
        project: str,
        kind: ClaimKind,
        statement: str,
        evidence_ids: Sequence[str] = (),
    ) -> Claim:
        """Record an immutable claim classified as verified, inference, or hypothesis.

        Claims classified as ``verified`` must reference at least one existing
        evidence record in the same ``project``.
        """
        project = _validate_identifier(project, "project")
        kind = _validate_claim_kind(kind)
        statement = _validate_single_line_text(
            statement, "statement", max_chars=MAX_STATEMENT_CHARS
        )
        normalized_evidence_ids = _validate_evidence_ids(evidence_ids)
        if kind == "verified" and not normalized_evidence_ids:
            raise ValueError("verified claims require at least one evidence reference")
        now = self._now()
        claim = Claim(
            id=str(uuid.uuid4()),
            project=project,
            kind=kind,
            statement=statement,
            evidence_ids=normalized_evidence_ids,
            created_at=now,
        )
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if normalized_evidence_ids:
                    placeholders = ", ".join("?" for _ in normalized_evidence_ids)
                    found_rows = db.execute(
                        f"SELECT id FROM evidence WHERE project = ? "
                        f"AND id IN ({placeholders})",
                        (project, *normalized_evidence_ids),
                    ).fetchall()
                    found = {row[0] for row in found_rows}
                    missing = [
                        eid for eid in normalized_evidence_ids if eid not in found
                    ]
                    if missing:
                        raise ValueError(
                            f"Unknown evidence reference(s) in project {project!r}: "
                            f"{', '.join(missing)}"
                        )
                db.execute(
                    """
                    INSERT INTO claims (id, project, kind, statement, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        claim.id,
                        claim.project,
                        claim.kind,
                        claim.statement,
                        _format_utc(claim.created_at),
                    ),
                )
                db.executemany(
                    """
                    INSERT INTO claim_evidence (project, claim_id, evidence_id)
                    VALUES (?, ?, ?)
                    """,
                    [(project, claim.id, eid) for eid in normalized_evidence_ids],
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return claim

    def get_claim(self, project: str, claim_id: str) -> Claim | None:
        """Return a claim from ``project``, or ``None`` if absent."""
        project = _validate_identifier(project, "project")
        claim_id = _validate_identifier(claim_id, "claim_id")
        with self._connect() as db:
            row = db.execute(
                """
                SELECT id, project, kind, statement, created_at
                FROM claims
                WHERE project = ? AND id = ?
                """,
                (project, claim_id),
            ).fetchone()
            if row is None:
                return None
            ev_rows = db.execute(
                """
                SELECT evidence_id FROM claim_evidence
                WHERE project = ? AND claim_id = ?
                ORDER BY evidence_id ASC
                """,
                (project, claim_id),
            ).fetchall()
        claim_id_val, proj_val, kind_val, statement_val, created_at = row
        return Claim(
            id=claim_id_val,
            project=proj_val,
            kind=kind_val,
            statement=statement_val,
            evidence_ids=tuple(ev_row[0] for ev_row in ev_rows),
            created_at=_parse_utc(created_at),
        )

    def list_claims(
        self,
        project: str,
        *,
        kind: ClaimKind | None = None,
    ) -> list[Claim]:
        """List claims in ``project`` in deterministic order."""
        project = _validate_identifier(project, "project")
        if kind is not None:
            kind = _validate_claim_kind(kind)
            query = (
                "SELECT id, project, kind, statement, created_at "
                "FROM claims WHERE project = ? AND kind = ? "
                "ORDER BY statement ASC, id ASC"
            )
            params: tuple[Any, ...] = (project, kind)
        else:
            query = (
                "SELECT id, project, kind, statement, created_at "
                "FROM claims WHERE project = ? "
                "ORDER BY statement ASC, id ASC"
            )
            params = (project,)
        with self._connect() as db:
            claim_rows = db.execute(query, params).fetchall()
            link_rows = db.execute(
                """
                SELECT claim_id, evidence_id FROM claim_evidence
                WHERE project = ?
                ORDER BY claim_id ASC, evidence_id ASC
                """,
                (project,),
            ).fetchall()
        links: dict[str, list[str]] = {}
        for claim_id, evidence_id in link_rows:
            links.setdefault(claim_id, []).append(evidence_id)
        return [
            Claim(
                id=claim_id,
                project=proj_val,
                kind=kind_val,
                statement=statement,
                evidence_ids=tuple(links.get(claim_id, ())),
                created_at=_parse_utc(created_at),
            )
            for claim_id, proj_val, kind_val, statement, created_at in claim_rows
        ]

    def render_report(self, project: str, *, title: str | None = None) -> str:
        """Render a deterministic Markdown report with real citations and excerpts.

        Re-verifies source digests, line spans, excerpt digests, and the rule
        that every ``verified`` claim has linked evidence. Produces identical
        output for equivalent project state with no generated timestamps.
        """
        project = _validate_identifier(project, "project")
        report_title = (
            f"Research Evidence Report: {project}"
            if title is None
            else _validate_single_line_text(title, "title", max_chars=MAX_TITLE_CHARS)
        )

        with self._connect() as db:
            source_rows = db.execute(
                """
                SELECT id, project, title, url, provenance,
                       digest, text, line_count, byte_count, created_at
                FROM sources
                WHERE project = ?
                ORDER BY lower(title) ASC, title ASC, digest ASC
                """,
                (project,),
            ).fetchall()
            evidence_rows = db.execute(
                """
                SELECT id, project, source_id, start_line, end_line,
                       excerpt, excerpt_digest, note, created_at
                FROM evidence
                WHERE project = ?
                """,
                (project,),
            ).fetchall()
            claim_rows = db.execute(
                """
                SELECT id, project, kind, statement, created_at
                FROM claims
                WHERE project = ?
                ORDER BY statement ASC, id ASC
                """,
                (project,),
            ).fetchall()
            link_rows = db.execute(
                """
                SELECT claim_id, evidence_id FROM claim_evidence
                WHERE project = ?
                ORDER BY claim_id ASC, evidence_id ASC
                """,
                (project,),
            ).fetchall()

        sources_by_id: dict[str, tuple[str, Source, list[str]]] = {}
        ordered_sources: list[tuple[str, Source]] = []
        source_order: dict[str, int] = {}
        for idx, row in enumerate(source_rows, start=1):
            (
                src_id,
                proj,
                src_title,
                url,
                provenance,
                digest,
                text,
                line_count,
                byte_count,
                created_at,
            ) = row
            actual_digest = _sha256_text(text)
            if actual_digest != digest:
                raise ValueError(f"Source {src_id!r} digest integrity check failed")
            lines = _split_lines(text)
            if len(lines) != line_count:
                raise ValueError(f"Source {src_id!r} line count integrity check failed")
            source = Source(
                id=src_id,
                project=proj,
                title=src_title,
                url=url,
                provenance=provenance,
                digest=digest,
                line_count=line_count,
                byte_count=byte_count,
                created_at=_parse_utc(created_at),
            )
            label = f"S{idx}"
            sources_by_id[src_id] = (label, source, lines)
            ordered_sources.append((label, source))
            source_order[src_id] = idx

        evidence_by_id: dict[str, Evidence] = {}
        for row in evidence_rows:
            ev = _row_to_evidence(row)
            source_entry = sources_by_id.get(ev.source_id)
            if source_entry is None:
                raise ValueError(
                    f"Evidence {ev.id!r} references missing source {ev.source_id!r}"
                )
            _, _, source_lines = source_entry
            if ev.end_line > len(source_lines):
                raise ValueError(
                    f"Evidence {ev.id!r} line span exceeds source length"
                )
            actual_excerpt = "\n".join(source_lines[ev.start_line - 1 : ev.end_line])
            if actual_excerpt != ev.excerpt or _sha256_text(ev.excerpt) != ev.excerpt_digest:
                raise ValueError(
                    f"Evidence {ev.id!r} excerpt integrity check failed"
                )
            evidence_by_id[ev.id] = ev

        links: dict[str, list[str]] = {}
        for claim_id, evidence_id in link_rows:
            links.setdefault(claim_id, []).append(evidence_id)

        claims_by_kind: dict[ClaimKind, list[tuple[str, list[Evidence]]]] = {
            kind: [] for kind in _REPORT_KIND_ORDER
        }
        for claim_id, _proj, kind, statement, _created_at in claim_rows:
            ev_ids = links.get(claim_id, [])
            if kind == "verified" and not ev_ids:
                raise ValueError(
                    f"Verified claim {claim_id!r} has no linked evidence"
                )
            cited: list[Evidence] = []
            for eid in ev_ids:
                ev = evidence_by_id.get(eid)
                if ev is None:
                    raise ValueError(
                        f"Claim {claim_id!r} references missing evidence {eid!r}"
                    )
                cited.append(ev)
            cited.sort(
                key=lambda item: (
                    source_order[item.source_id],
                    item.start_line,
                    item.end_line,
                    item.excerpt_digest,
                    item.id,
                )
            )
            claims_by_kind[kind].append((statement, cited))

        out: list[str] = [
            f"# {report_title}",
            "",
            f"Project: {_code_span(project)}",
            (
                f"Sources: {len(ordered_sources)} | "
                f"Evidence: {len(evidence_by_id)} | "
                f"Claims: {len(claim_rows)} "
                f"(verified: {len(claims_by_kind['verified'])}, "
                f"inference: {len(claims_by_kind['inference'])}, "
                f"hypothesis: {len(claims_by_kind['hypothesis'])})"
            ),
            "",
            "## Claims",
        ]

        for kind in _REPORT_KIND_ORDER:
            out.extend(["", f"### {kind.capitalize()}", ""])
            entries = claims_by_kind[kind]
            if not entries:
                out.append("_None._")
                continue
            for statement, cited in entries:
                if not cited:
                    out.append(f"- {statement} _(no cited evidence)_")
                    continue
                tags = ", ".join(
                    f"[{sources_by_id[ev.source_id][0]}:{_format_span(ev.start_line, ev.end_line)}]"
                    for ev in cited
                )
                out.append(f"- {statement} ({tags})")
                for ev in cited:
                    label, src, _ = sources_by_id[ev.source_id]
                    span = _format_span(ev.start_line, ev.end_line)
                    header = f"  - [{label}:{span}] {src.title}"
                    if src.url is not None:
                        header += f" — <{src.url}>"
                    header += f" (provenance: {_code_span(src.provenance)})"
                    if ev.note is not None:
                        header += f" — Note: {ev.note}"
                    out.append(header)
                    fence = _code_fence(ev.excerpt)
                    out.append(f"    {fence}text")
                    for line in ev.excerpt.split("\n"):
                        out.append(f"    {line}")
                    out.append(f"    {fence}")

        out.extend(["", "## Sources", ""])
        if not ordered_sources:
            out.append("_None._")
        else:
            for label, src in ordered_sources:
                line = f"- **[{label}]** {src.title}"
                if src.url is not None:
                    line += f" — <{src.url}>"
                line += (
                    f" — provenance: {_code_span(src.provenance)}"
                    f" | lines: {src.line_count}"
                    f" | sha256: {_code_span(src.digest)}"
                )
                out.append(line)

        return "\n".join(out) + "\n"
