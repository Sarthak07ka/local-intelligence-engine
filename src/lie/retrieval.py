"""Bounded, in-memory Python lexical and AST-symbol retrieval."""

from __future__ import annotations

import ast
import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass

__all__ = [
    "CHUNK_OVERLAP_LINES",
    "MAX_CHUNKS",
    "MAX_CHUNK_LINES",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_LIMIT",
    "MAX_QUERY_CHARS",
    "MAX_QUERY_TERMS",
    "MAX_TOTAL_BYTES",
    "Hit",
    "search",
]

MAX_FILES = 256
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 512 * 1024
MAX_CHUNKS = 2048
MAX_CHUNK_LINES = 80
CHUNK_OVERLAP_LINES = 10
MAX_QUERY_CHARS = 1024
MAX_QUERY_TERMS = 24
MAX_LIMIT = 64

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SYMBOL_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True)
class Hit:
    """A retrieved source span with 1-indexed inclusive line provenance."""

    path: str
    start: int
    end: int
    text: str
    symbol: str | None


def _split_lines(content: str) -> list[str]:
    if not content:
        return []
    lines = _LINE_SPLIT_RE.split(content)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _expand_identifier_parts(token: str) -> list[str]:
    parts: list[str] = []
    for piece in token.split("_"):
        if not piece:
            continue
        for sub in _CAMEL_BOUNDARY_RE.split(piece):
            lowered = sub.lower()
            if lowered:
                parts.append(lowered)
    return parts


def _split_terms(*segments: str) -> str:
    seen: dict[str, None] = {}
    for segment in segments:
        for token in _TOKEN_RE.findall(segment):
            lowered = token.lower()
            seen.setdefault(lowered, None)
            for part in _expand_identifier_parts(token):
                seen.setdefault(part, None)
    return " ".join(seen)


def _query_terms(query: str) -> list[str]:
    bounded = query[:MAX_QUERY_CHARS]
    seen: dict[str, None] = {}
    for token in _TOKEN_RE.findall(bounded):
        seen.setdefault(token.lower(), None)
        if len(seen) >= MAX_QUERY_TERMS:
            break
    return list(seen)


def _make_match_expr(terms: list[str]) -> str:
    # Quote every term so FTS5 operators and punctuation are always literal.
    return " OR ".join(f'"{term}"' for term in terms)


def _window_chunk(
    path: str,
    lines: list[str],
    start: int,
    end: int,
    symbol: str | None,
) -> list[Hit]:
    hits: list[Hit] = []
    step = MAX_CHUNK_LINES - CHUNK_OVERLAP_LINES
    cursor = start
    while cursor <= end:
        window_end = min(cursor + MAX_CHUNK_LINES - 1, end)
        text = "\n".join(lines[cursor - 1 : window_end])
        if text.strip():
            hits.append(
                Hit(path=path, start=cursor, end=window_end, text=text, symbol=symbol)
            )
        if window_end >= end:
            break
        cursor += step
    return hits


def _node_span(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, line_count: int
) -> tuple[int, int]:
    start = min([node.lineno, *(dec.lineno for dec in node.decorator_list)])
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    start = max(1, min(start, line_count))
    end = max(start, min(end, line_count))
    return start, end


def _extract_uncovered_chunks(
    path: str,
    lines: list[str],
    covered: set[int],
) -> list[Hit]:
    chunks: list[Hit] = []
    line_count = len(lines)
    idx = 1
    while idx <= line_count:
        while idx <= line_count and (idx in covered or not lines[idx - 1].strip()):
            idx += 1
        if idx > line_count:
            break
        start = idx
        while idx <= line_count and idx not in covered:
            idx += 1
        end = idx - 1
        while end > start and not lines[end - 1].strip():
            end -= 1
        chunks.extend(_window_chunk(path, lines, start, end, symbol=None))
    return chunks


def _extract_file_chunks(path: str, content: str) -> list[Hit]:
    lines = _split_lines(content)
    if not lines or not content.strip():
        return []

    if not path.endswith(".py"):
        return _window_chunk(path, lines, 1, len(lines), symbol=None)

    try:
        tree = ast.parse(content, filename=path)
    except (SyntaxError, ValueError, RecursionError):
        return _window_chunk(path, lines, 1, len(lines), symbol=None)

    line_count = len(lines)
    chunks: list[Hit] = []
    covered: set[int] = set()

    def visit_body(body: list[ast.stmt], scope: tuple[str, ...]) -> None:
        for stmt in body:
            if not isinstance(stmt, _SYMBOL_NODES):
                continue
            start, end = _node_span(stmt, line_count)
            qualname = ".".join((*scope, stmt.name))
            if not scope:
                covered.update(range(start, end + 1))

            child_symbols = [
                child for child in stmt.body if isinstance(child, _SYMBOL_NODES)
            ]
            if (
                isinstance(stmt, ast.ClassDef)
                and child_symbols
                and (end - start + 1) > MAX_CHUNK_LINES
            ):
                first_child_start = min(
                    _node_span(child, line_count)[0] for child in child_symbols
                )
                header_end = max(start, min(first_child_start - 1, end))
                while header_end > start and not lines[header_end - 1].strip():
                    header_end -= 1
                chunks.extend(
                    _window_chunk(path, lines, start, header_end, symbol=qualname)
                )
            else:
                chunks.extend(_window_chunk(path, lines, start, end, symbol=qualname))

            visit_body(stmt.body, (*scope, stmt.name))

    visit_body(tree.body, ())
    chunks.extend(_extract_uncovered_chunks(path, lines, covered))
    return chunks


def _collect_chunks(files: Mapping[str, str]) -> list[Hit]:
    chunks: list[Hit] = []
    seen: set[tuple[str, int, int, str | None]] = set()
    total_bytes = 0
    files_indexed = 0

    for path in sorted(files):
        if files_indexed >= MAX_FILES or len(chunks) >= MAX_CHUNKS:
            break
        content = files[path]
        if not isinstance(path, str) or not isinstance(content, str):
            raise TypeError("files must map string paths to string contents")
        encoded_size = len(content.encode("utf-8"))
        if encoded_size == 0 or encoded_size > MAX_FILE_BYTES:
            continue
        if total_bytes + encoded_size > MAX_TOTAL_BYTES:
            continue

        file_chunks = _extract_file_chunks(path, content)
        total_bytes += encoded_size
        files_indexed += 1

        for hit in file_chunks:
            key = (hit.path, hit.start, hit.end, hit.symbol)
            if key in seen:
                continue
            seen.add(key)
            chunks.append(hit)
            if len(chunks) >= MAX_CHUNKS:
                break

    return chunks


def search(files: dict[str, str], query: str, limit: int = 8) -> list[Hit]:
    """Retrieve ranked code spans matching ``query`` from a source snapshot.

    Uses Python AST function/class spans (with line-window fallback for syntax
    errors or non-Python content) and an in-memory SQLite FTS5 BM25 index.
    """
    if not isinstance(files, Mapping):
        raise TypeError("files must be a mapping of paths to strings")
    if not isinstance(query, str):
        raise TypeError("query must be a string")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError("limit must be an integer")

    effective_limit = min(limit, MAX_LIMIT)
    if effective_limit <= 0 or not files:
        return []

    terms = _query_terms(query)
    if not terms:
        return []

    chunks = _collect_chunks(files)
    if not chunks:
        return []

    match_expr = _make_match_expr(terms)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            """
            CREATE VIRTUAL TABLE chunks USING fts5(
                path,
                symbol,
                body,
                terms,
                start UNINDEXED,
                end UNINDEXED,
                text UNINDEXED,
                raw_symbol UNINDEXED,
                tokenize = 'unicode61'
            )
            """
        )
        db.executemany(
            """
            INSERT INTO chunks(path, symbol, body, terms, start, end, text, raw_symbol)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    hit.path,
                    hit.symbol or "",
                    hit.text,
                    _split_terms(hit.path, hit.symbol or "", hit.text),
                    hit.start,
                    hit.end,
                    hit.text,
                    hit.symbol,
                )
                for hit in chunks
            ],
        )
        rows = db.execute(
            """
            SELECT path, start, end, text, raw_symbol
            FROM chunks
            WHERE chunks MATCH ?
            ORDER BY
                bm25(chunks, 1.5, 5.0, 2.0, 0.5, 0.0, 0.0, 0.0, 0.0) ASC,
                path ASC,
                start ASC,
                end ASC,
                COALESCE(raw_symbol, '') ASC
            LIMIT ?
            """,
            (match_expr, effective_limit),
        ).fetchall()

    return [
        Hit(path=path, start=start, end=end, text=text, symbol=raw_symbol)
        for path, start, end, text, raw_symbol in rows
    ]
