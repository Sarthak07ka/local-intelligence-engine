from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lie.research import (
    CLAIM_KINDS,
    MAX_CLAIM_EVIDENCE,
    MAX_EVIDENCE_SPAN_LINES,
    MAX_EXCERPT_CHARS,
    MAX_NOTE_CHARS,
    MAX_PROVENANCE_CHARS,
    MAX_SOURCE_BYTES,
    MAX_STATEMENT_CHARS,
    MAX_TITLE_CHARS,
    MAX_URL_CHARS,
    Claim,
    Evidence,
    ResearchStore,
    Source,
)


def _make_store(path: Path, ts: datetime | None = None) -> ResearchStore:
    fixed = ts or datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    return ResearchStore(path, clock=lambda: fixed)


def test_import_source_persists_provenance_and_frozen_models(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "research" / "db.sqlite")
    text = "alpha line\nbeta line\ngamma line\n"
    source = store.import_source(
        "proj-a",
        "Design Notes",
        text,
        "manual:cli",
        url="https://example.com/notes",
    )
    assert isinstance(source, Source)
    assert source.project == "proj-a"
    assert source.title == "Design Notes"
    assert source.url == "https://example.com/notes"
    assert source.provenance == "manual:cli"
    assert source.line_count == 3
    assert source.byte_count == len(text.encode("utf-8"))
    assert source.digest == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert json.loads(json.dumps(source.to_dict())) == source.to_dict()

    with pytest.raises(FrozenInstanceError):
        source.title = "changed"  # type: ignore[misc]

    reopened = _make_store(store.path)
    assert reopened.get_source("proj-a", source.id) == source
    assert reopened.get_source_text("proj-a", source.id) == text


def test_per_project_deduplication_and_line_ending_normalization(
    tmp_path: Path,
) -> None:
    t1 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 22, 13, 0, 0, tzinfo=timezone.utc)
    store_t1 = _make_store(tmp_path / "db.sqlite", t1)
    first = store_t1.import_source(
        "proj-a",
        "Original Title",
        "line one\nline two\n",
        "user:paste-1",
        url="https://example.com/original",
    )

    # Same content with CRLF line endings deduplicates within the same project
    # and preserves the original immutable source metadata.
    store_t2 = _make_store(tmp_path / "db.sqlite", t2)
    dup = store_t2.import_source(
        "proj-a",
        "Different Title",
        "line one\r\nline two\r\n",
        "user:paste-2",
        url="https://example.com/duplicate",
    )
    assert dup == first
    assert len(store_t2.list_sources("proj-a")) == 1

    # Different project importing the identical text gets its own isolated record.
    other = store_t2.import_source(
        "proj-b",
        "Project B Copy",
        "line one\nline two\n",
        "user:proj-b",
    )
    assert other.id != first.id
    assert other.project == "proj-b"
    assert other.digest == first.digest
    assert other.url is None
    assert len(store_t2.list_sources("proj-b")) == 1


def test_project_isolation_across_sources_evidence_claims_and_reports(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path / "db.sqlite")
    src_a = store.import_source("alpha", "Alpha Spec", "alpha fact 1\nalpha fact 2\n", "user:a")
    src_b = store.import_source("beta", "Beta Spec", "beta fact 1\nbeta fact 2\n", "user:b")

    ev_a = store.add_evidence("alpha", src_a.id, 1, 1, note="Primary statement")
    ev_b = store.add_evidence("beta", src_b.id, 2, 2)

    assert store.get_source("alpha", src_b.id) is None
    assert store.get_source_text("alpha", src_b.id) is None
    assert store.get_evidence("alpha", ev_b.id) is None
    assert store.list_evidence("alpha") == [ev_a]
    assert store.list_evidence("alpha", source_id=src_b.id) == []

    with pytest.raises(ValueError, match="not found in project"):
        store.add_evidence("alpha", src_b.id, 1, 1)

    with pytest.raises(ValueError, match="Unknown evidence reference"):
        store.add_claim("alpha", "verified", "Cross-project cite", [ev_b.id])

    claim_a = store.add_claim("alpha", "verified", "Alpha holds.", [ev_a.id])
    claim_b = store.add_claim("beta", "verified", "Beta holds.", [ev_b.id])

    assert store.get_claim("alpha", claim_b.id) is None
    assert store.list_claims("alpha") == [claim_a]
    assert store.list_claims("beta") == [claim_b]

    report_a = store.render_report("alpha")
    assert "Alpha Spec" in report_a
    assert "alpha fact 1" in report_a
    assert "Beta Spec" not in report_a
    assert "beta fact 2" not in report_a

    # Database foreign keys also block cross-project links directly.
    with sqlite3.connect(store.path) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO claim_evidence (project, claim_id, evidence_id) "
                "VALUES (?, ?, ?)",
                ("alpha", claim_a.id, ev_b.id),
            )


def test_evidence_immutability_and_claim_classification_rules(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "db.sqlite")
    assert CLAIM_KINDS == {"verified", "hypothesis", "inference"}

    src = store.import_source("proj", "Notes", "line 1\nline 2\nline 3\n", "user:cli")
    ev = store.add_evidence("proj", src.id, 2, 3, note="Exact quote")
    assert isinstance(ev, Evidence)
    assert ev.excerpt == "line 2\nline 3"
    assert ev.excerpt_digest == hashlib.sha256(b"line 2\nline 3").hexdigest()
    assert json.loads(json.dumps(ev.to_dict())) == ev.to_dict()

    with pytest.raises(FrozenInstanceError):
        ev.excerpt = "tampered"  # type: ignore[misc]

    # Verified claims require at least one evidence reference.
    with pytest.raises(ValueError, match="require at least one evidence"):
        store.add_claim("proj", "verified", "Unsupported verified claim")

    # Duplicate evidence IDs are deduplicated deterministically.
    verified = store.add_claim(
        "proj", "verified", "Supported claim.", [ev.id, ev.id]
    )
    assert isinstance(verified, Claim)
    assert verified.evidence_ids == (ev.id,)
    assert json.loads(json.dumps(verified.to_dict())) == verified.to_dict()

    inference = store.add_claim("proj", "inference", "Reasoned step.", [ev.id])
    hypothesis = store.add_claim("proj", "hypothesis", "Open question.")
    assert store.list_claims("proj", kind="verified") == [verified]
    assert store.list_claims("proj", kind="inference") == [inference]
    assert store.list_claims("proj", kind="hypothesis") == [hypothesis]

    # SQLite triggers enforce immutability across all four tables.
    with sqlite3.connect(store.path) as db:
        for stmt in (
            "UPDATE sources SET title = 'x'",
            "DELETE FROM sources",
            "UPDATE evidence SET excerpt = 'x'",
            "DELETE FROM evidence",
            "UPDATE claims SET statement = 'x'",
            "DELETE FROM claims",
            "UPDATE claim_evidence SET evidence_id = 'x'",
            "DELETE FROM claim_evidence",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(stmt)


def test_deterministic_markdown_report_and_backtick_fencing(tmp_path: Path) -> None:
    src_b_text = "b1\n```python\nprint('hi')\n```\nb5\n"
    src_a_text = "a1\na2\n"

    # Populate two separate databases in opposite order with different timestamps.
    s1 = _make_store(
        tmp_path / "db1.sqlite", datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    )
    s1_b = s1.import_source("proj", "Zeta Source", src_b_text, "manual:z")
    s1_a = s1.import_source(
        "proj", "Alpha Source", src_a_text, "manual:a", url="https://example.com/a"
    )
    s1_ev_b = s1.add_evidence("proj", s1_b.id, 2, 4, note="Includes fenced block")
    s1_ev_a = s1.add_evidence("proj", s1_a.id, 1, 1)
    s1.add_claim("proj", "hypothesis", "Future test needed.")
    s1.add_claim("proj", "inference", "Likely compatible.", [s1_ev_a.id])
    s1.add_claim("proj", "verified", "Code example matches.", [s1_ev_b.id, s1_ev_a.id])

    s2 = _make_store(
        tmp_path / "db2.sqlite", datetime(2027, 6, 15, 9, 30, 0, tzinfo=timezone.utc)
    )
    s2_a = s2.import_source(
        "proj", "Alpha Source", src_a_text, "manual:a", url="https://example.com/a"
    )
    s2_b = s2.import_source("proj", "Zeta Source", src_b_text, "manual:z")
    s2_ev_a = s2.add_evidence("proj", s2_a.id, 1, 1)
    s2_ev_b = s2.add_evidence("proj", s2_b.id, 2, 4, note="Includes fenced block")
    s2.add_claim("proj", "verified", "Code example matches.", [s2_ev_a.id, s2_ev_b.id])
    s2.add_claim("proj", "inference", "Likely compatible.", [s2_ev_a.id])
    s2.add_claim("proj", "hypothesis", "Future test needed.")

    r1 = s1.render_report("proj")
    r2 = s2.render_report("proj")
    assert r1 == r2
    assert r1.endswith("\n")

    # Verify canonical ordering, citations, URLs, provenance, and safe 4-backtick fence.
    assert "### Verified" in r1
    assert "### Inference" in r1
    assert "### Hypothesis" in r1
    assert r1.index("### Verified") < r1.index("### Inference") < r1.index("### Hypothesis")
    assert "([S1:L1], [S2:L2-L4])" in r1
    assert "    ````text\n    ```python\n    print('hi')\n    ```\n    ````" in r1
    assert "Future test needed. _(no cited evidence)_" in r1
    assert f"**[S1]** Alpha Source — <https://example.com/a> — provenance: `manual:a` | lines: 2 | sha256: `{s1_a.digest}`" in r1
    assert f"**[S2]** Zeta Source — provenance: `manual:z` | lines: 5 | sha256: `{s1_b.digest}`" in r1

    # Empty project renders cleanly and deterministically.
    empty = s1.render_report("empty-proj", title="Empty Report")
    assert empty.startswith("# Empty Report\n")
    assert "Sources: 0 | Evidence: 0 | Claims: 0" in empty
    assert empty.count("_None._") == 4


def test_validation_bounds_and_injection_safety(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="filesystem path"):
        ResearchStore(":memory:")

    store = _make_store(tmp_path / "db.sqlite")

    with pytest.raises(ValueError, match="non-empty"):
        store.import_source("proj", "Title", "   \n  ", "user")

    with pytest.raises(ValueError, match="NUL"):
        store.import_source("proj", "Title", "abc\x00def", "user")

    with pytest.raises(ValueError, match="valid UTF-8"):
        store.import_source("proj", "Title", "bad\ud800text", "user")

    with pytest.raises(ValueError, match="maximum size"):
        store.import_source("proj", "Title", "a" * (MAX_SOURCE_BYTES + 1), "user")

    for bad_url in (
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://",
        "https://example.com/a b",
        "https://example.com/<tag>",
        "https://example.com/" + "a" * MAX_URL_CHARS,
    ):
        with pytest.raises(ValueError, match="url"):
            store.import_source("proj", "Title", "ok", "user", url=bad_url)

    with pytest.raises(ValueError, match="title"):
        store.import_source("proj", "x" * (MAX_TITLE_CHARS + 1), "ok", "user")

    with pytest.raises(ValueError, match="provenance"):
        store.import_source("proj", "ok", "ok", "x" * (MAX_PROVENANCE_CHARS + 1))

    with pytest.raises(ValueError, match="control characters"):
        store.import_source("proj", "bad\ntitle", "ok", "user")

    long_lines = "\n".join(f"line {i}" for i in range(1, MAX_EVIDENCE_SPAN_LINES + 5))
    src = store.import_source("proj", "Many", long_lines, "user")

    with pytest.raises(TypeError, match="integer"):
        store.add_evidence("proj", src.id, True, 2)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match=">="):
        store.add_evidence("proj", src.id, 3, 2)

    with pytest.raises(ValueError, match="exceeds source length"):
        store.add_evidence(
            "proj",
            src.id,
            MAX_EVIDENCE_SPAN_LINES + 1,
            MAX_EVIDENCE_SPAN_LINES + 10,
        )

    with pytest.raises(ValueError, match="maximum of"):
        store.add_evidence("proj", src.id, 1, MAX_EVIDENCE_SPAN_LINES + 1)

    with pytest.raises(ValueError, match="note"):
        store.add_evidence("proj", src.id, 1, 1, note="x" * (MAX_NOTE_CHARS + 1))

    blank_src = store.import_source("proj", "Blanks", "line1\n   \nline3\n", "user")
    with pytest.raises(ValueError, match="blank"):
        store.add_evidence("proj", blank_src.id, 2, 2)

    huge_line_src = store.import_source(
        "proj", "Huge", "x" * (MAX_EXCERPT_CHARS + 10), "user"
    )
    with pytest.raises(ValueError, match="excerpt exceeds"):
        store.add_evidence("proj", huge_line_src.id, 1, 1)

    ev = store.add_evidence("proj", src.id, 1, 1)
    with pytest.raises(TypeError, match="sequence of strings"):
        store.add_claim("proj", "verified", "Bad ids type", ev.id)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="maximum count"):
        store.add_claim(
            "proj", "hypothesis", "Too many", [ev.id] * (MAX_CLAIM_EVIDENCE + 1)
        )

    with pytest.raises(ValueError, match="statement"):
        store.add_claim("proj", "hypothesis", "x" * (MAX_STATEMENT_CHARS + 1))

    with pytest.raises(ValueError, match="kind must be one of"):
        store.add_claim("proj", "rumor", "Bad kind")  # type: ignore[arg-type]

    # SQL-injection-shaped inputs stay strictly parameterized.
    hostile_project = "proj' OR '1'='1"
    hostile_src = store.import_source(
        hostile_project,
        "'); DROP TABLE sources; --",
        "safe body",
        "user:test",
    )
    assert store.list_sources(hostile_project) == [hostile_src]
    assert len(store.list_sources("proj")) == 3


def test_render_report_rejects_tampered_database_state(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "db.sqlite")
    src = store.import_source("proj", "Original", "real line\n", "user:cli")
    store.add_evidence("proj", src.id, 1, 1)

    with sqlite3.connect(store.path) as db:
        db.execute("DROP TRIGGER evidence_no_update")
        db.execute("UPDATE evidence SET excerpt = 'fabricated line'")
    with pytest.raises(ValueError, match="excerpt integrity check failed"):
        store.render_report("proj")

    # Separate DB verifying verified-claim invariant even if rows are forced in.
    store2 = _make_store(tmp_path / "db2.sqlite")
    with sqlite3.connect(store2.path) as db:
        db.execute(
            "INSERT INTO claims (id, project, kind, statement, created_at) "
            "VALUES ('c1', 'proj', 'verified', 'No evidence', '2026-12-22T12:00:00.000000Z')"
        )
    with pytest.raises(ValueError, match="no linked evidence"):
        store2.render_report("proj")


def test_module_has_no_network_or_pdf_dependencies() -> None:
    module_path = Path(__file__).resolve().parent.parent / "src" / "lie" / "research.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".")[0])
    forbidden = {
        "http",
        "socket",
        "ssl",
        "subprocess",
        "requests",
        "httpx",
        "pypdf",
        "pypdf2",
        "fitz",
        "pdfplumber",
        "pdfminer",
    }
    assert imported.isdisjoint(forbidden)
    assert "urllib.request" not in module_path.read_text(encoding="utf-8")
