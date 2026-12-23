"""Chunked, coverage-verified repository reading and context selection.

The benchmark engine never edits a file it has not read. Every file that goes
into a model prompt is read through :func:`read_verified`, which splits the file
into line chunks, hashes each chunk, re-assembles them byte-for-byte and checks
that the SHA-256 of the reassembled bytes matches the file on disk. Files that
are not read are reported with an explicit reason.

Selection is intentionally generic: it combines plain task terms, distinctive
test identifiers, failure highlights, endpoint/route matches, and local Python
or TypeScript imports. Large or budget-constrained files are still read and
verified in full, but only their most relevant verified chunks are shown in the
prompt.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable

MAX_FILE_BYTES = 64 * 1024
DEFAULT_CHUNK_LINES = 80
SOURCE_ROOTS = ("backend/apex/", "frontend/src/")
FULL_FILE_LIMIT = 12_000
OPTIONAL_FULL_LIMIT = 6_000
MANDATORY_EXCERPT_CHARS = 9_000
OPTIONAL_EXCERPT_CHARS = 9_000
MAX_OPTIONAL_FILES = 3
OPTIONAL_MIN_SCORE = 20.0
IMPORT_EXPANSION_DEPTH = 3
MIN_EXCERPT_CHARS = 600

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "screenshots",
    "data",
    "registry",
}
BINARY_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".zip",
    ".gz",
    ".tar",
    ".pdf",
    ".duckdb",
    ".sqlite",
    ".db",
    ".parquet",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".mp4",
    ".mov",
}
SOURCE_SUFFIXES = {
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".json",
    ".css",
    ".html",
    ".ini",
    ".toml",
    ".cfg",
    ".yml",
    ".yaml",
    ".sh",
    ".md",
}
TEST_NAME_RE = re.compile(
    r"(^test_.*\.py$|^.*_test\.py$|^test\..*|\.test\.[cm]?[jt]sx?$|\.spec\.[cm]?[jt]sx?$)",
    re.IGNORECASE,
)

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "then",
        "than",
        "not",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "but",
        "its",
        "all",
        "any",
        "can",
        "may",
        "will",
        "would",
        "should",
        "could",
        "you",
        "your",
        "use",
        "using",
        "used",
        "one",
        "two",
        "new",
        "add",
        "get",
        "set",
        "def",
        "class",
        "import",
        "return",
        "const",
        "let",
        "var",
        "function",
        "export",
        "true",
        "false",
        "none",
        "null",
        "undefined",
        "self",
        "cls",
        "test",
        "tests",
        "assert",
        "pytest",
        "response",
        "client",
        "status",
        "code",
        "json",
        "expect",
        "string",
        "number",
        "boolean",
        "object",
        "array",
        "error",
        "errors",
        "value",
        "values",
        "result",
        "results",
        "name",
        "type",
        "list",
        "dict",
        "optional",
        "raise",
        "api",
        "kwargs",
        "args",
        "it",
        "describe",
        "async",
        "await",
    }
)
_ERROR_HINT_RE = re.compile(
    r"AssertionError|ValueError|TypeError|AttributeError|KeyError|NameError|"
    r"ImportError|ModuleNotFoundError|HTTPStatusError|RuntimeError|OperationalError|"
    r"^E\s|^>\s|FAILED|ERROR|DID NOT RAISE|Failed:|Traceback|→|assert |expected |"
    r"Error:|Exception|does not exist|not found"
)


class ContextError(ValueError):
    pass


@dataclass(frozen=True)
class ChunkRecord:
    start_line: int
    line_count: int
    bytes: int
    sha256: str

    def to_dict(self) -> dict:
        return {
            "start_line": self.start_line,
            "line_count": self.line_count,
            "bytes": self.bytes,
            "sha256": self.sha256,
        }


def _render_excerpt(
    lines: list[str], chunk_lines: int, indices: Iterable[int]
) -> str:
    total = len(lines)
    parts: list[str] = []
    for index in sorted(set(indices)):
        start = index * chunk_lines
        piece_lines = lines[start : start + chunk_lines]
        if not piece_lines or start >= total:
            continue
        piece = "".join(piece_lines)
        if not piece.endswith("\n"):
            piece += "\n"
        first = start + 1
        last = start + len(piece_lines)
        parts.append(
            f"----- excerpt: lines {first}-{last} of {total} "
            f"(markers are not file content) -----\n{piece}"
        )
    return "".join(parts)


@dataclass(frozen=True)
class ReadRecord:
    path: str
    bytes: int
    lines: int
    chunks: int
    sha256: str
    coverage: float
    chunk_lines: int
    chunk_records: tuple[ChunkRecord, ...]
    content: str
    shown_chunks: tuple[int, ...] | None = None

    @property
    def excerpted(self) -> bool:
        return self.shown_chunks is not None

    def prompt_text(self) -> str:
        if self.shown_chunks is None:
            return self.content
        return _render_excerpt(
            self.content.splitlines(keepends=True),
            self.chunk_lines,
            self.shown_chunks,
        )

    def shown_ranges(self) -> list[tuple[int, int]]:
        if self.shown_chunks is None:
            if self.lines <= 0:
                return []
            return [(1, self.lines)]
        ranges: list[list[int]] = []
        for index in sorted(set(self.shown_chunks)):
            start = index * self.chunk_lines + 1
            end = min((index + 1) * self.chunk_lines, self.lines)
            if start > self.lines:
                continue
            if ranges and start == ranges[-1][1] + 1:
                ranges[-1][1] = end
            else:
                ranges.append([start, end])
        return [(first, last) for first, last in ranges]

    def to_report(self) -> dict:
        return {
            "path": self.path,
            "bytes": self.bytes,
            "lines": self.lines,
            "chunks": self.chunks,
            "chunk_lines": self.chunk_lines,
            "sha256": self.sha256,
            "coverage": self.coverage,
            "chunk_hashes": [record.sha256 for record in self.chunk_records],
            "excerpted": self.excerpted,
            "shown_chunks": list(self.shown_chunks) if self.shown_chunks is not None else None,
            "shown_ranges": [
                {"start_line": first, "end_line": last}
                for first, last in self.shown_ranges()
            ],
            "prompt_chars": len(self.prompt_text()),
        }


@dataclass(frozen=True)
class SkippedRecord:
    path: str
    reason: str

    def to_dict(self) -> dict:
        return {"path": self.path, "reason": self.reason}


@dataclass(frozen=True)
class ContextResult:
    records: tuple[ReadRecord, ...]
    skipped: tuple[SkippedRecord, ...]
    total_bytes: int
    max_chars: int
    total_prompt_chars: int = 0

    @property
    def files(self) -> dict[str, str]:
        return {record.path: record.content for record in self.records}

    def to_report(self) -> dict:
        skipped_counts = Counter(record.reason for record in self.skipped)
        return {
            "read": [record.to_report() for record in self.records],
            "read_total_bytes": self.total_bytes,
            "read_total_chunks": sum(record.chunks for record in self.records),
            "prompt_total_chars": self.total_prompt_chars,
            "max_context_chars": self.max_chars,
            "max_context_bytes": self.max_chars,
            "coverage_verified": all(record.coverage == 1.0 for record in self.records),
            "summary": format_read_summary_lines(self.records, skipped_counts),
            "skipped": [record.to_dict() for record in self.skipped],
            "skipped_counts": dict(sorted(skipped_counts.items())),
        }


def safe_relpath(path: str) -> str:
    if not isinstance(path, str) or not path or "\\" in path:
        raise ContextError("Unsupported path")
    if any(ord(char) < 0x20 or char in '\n\r"' for char in path):
        raise ContextError("Unsupported path")
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
        raise ContextError("Unsupported path")
    return parsed.as_posix()


def is_test_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if any(part.casefold() in {"tests", "__tests__", "test"} for part in parts[:-1]):
        return True
    return bool(TEST_NAME_RE.search(parts[-1]))


def read_verified(
    root: Path, relative_path: str, chunk_lines: int = DEFAULT_CHUNK_LINES
) -> ReadRecord:
    """Read one file in chunks and prove byte-for-byte full coverage."""
    relative = safe_relpath(relative_path)
    if chunk_lines < 10 or chunk_lines > 400:
        raise ContextError("Chunk size must be between 10 and 400 lines")
    path = root / relative
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise ContextError(f"Could not read {relative}: {error.strerror}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ContextError(f"Not a regular file: {relative}")
        if info.st_size > MAX_FILE_BYTES:
            raise ContextError(f"File exceeds size limit: {relative}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(MAX_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise ContextError(f"File exceeds size limit: {relative}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ContextError(f"File is not valid UTF-8: {relative}") from error

    raw_sha = hashlib.sha256(raw).hexdigest()
    lines = text.splitlines(keepends=True)
    chunks: list[ChunkRecord] = []
    covered_bytes = 0
    covered_lines = 0
    for index in range(0, len(lines), chunk_lines):
        piece = "".join(lines[index : index + chunk_lines])
        piece_bytes = piece.encode("utf-8")
        covered_bytes += len(piece_bytes)
        covered_lines += len(lines[index : index + chunk_lines])
        chunks.append(
            ChunkRecord(
                start_line=index + 1,
                line_count=len(lines[index : index + chunk_lines]),
                bytes=len(piece_bytes),
                sha256=hashlib.sha256(piece_bytes).hexdigest(),
            )
        )
    if covered_lines != len(lines):
        raise ContextError(f"Line coverage verification failed for {relative}")
    reassembled = "".join(lines)
    if reassembled != text or reassembled.encode("utf-8") != raw:
        raise ContextError(f"Byte coverage verification failed for {relative}")
    coverage = 1.0 if not raw else covered_bytes / len(raw)
    if coverage != 1.0 or covered_bytes != len(raw):
        raise ContextError(f"Coverage verification failed for {relative}")
    if hashlib.sha256(reassembled.encode("utf-8")).hexdigest() != raw_sha:
        raise ContextError(f"Digest verification failed for {relative}")
    line_count = len(lines) if text else 0
    return ReadRecord(
        path=relative,
        bytes=len(raw),
        lines=line_count,
        chunks=len(chunks),
        sha256=raw_sha,
        coverage=coverage,
        chunk_lines=chunk_lines,
        chunk_records=tuple(chunks),
        content=text,
    )


def _walk_entries(root: Path) -> list[tuple[str, Path, str | None]]:
    """Return (relative path, absolute path, pre-read skip reason) for every entry."""
    entries: list[tuple[str, Path, str | None]] = []
    for directory, folders, names in os.walk(root, followlinks=False):
        directory_path = Path(directory)
        relative_dir = directory_path.relative_to(root)
        kept_folders = []
        for name in sorted(folders):
            candidate = directory_path / name
            rel = (relative_dir / name).as_posix()
            if name in EXCLUDED_DIRS:
                entries.append((rel + "/", candidate, "excluded directory"))
            elif name.startswith("."):
                entries.append((rel + "/", candidate, "hidden directory"))
            elif candidate.is_symlink():
                entries.append((rel + "/", candidate, "symlink"))
            else:
                kept_folders.append(name)
        folders[:] = kept_folders
        for name in sorted(names):
            candidate = directory_path / name
            rel = (relative_dir / name).as_posix()
            if candidate.is_symlink():
                entries.append((rel, candidate, "symlink"))
            elif name.startswith("."):
                entries.append((rel, candidate, "hidden file"))
            elif candidate.suffix.lower() in BINARY_SUFFIXES:
                entries.append((rel, candidate, "binary or unsupported type"))
            else:
                entries.append((rel, candidate, None))
    return entries


def repository_inventory(root: Path) -> tuple[dict[str, str], list[SkippedRecord]]:
    """Collect readable text files and record every skipped path with a reason."""
    readable: dict[str, str] = {}
    skipped: list[SkippedRecord] = []
    for rel, candidate, reason in _walk_entries(root):
        if reason is not None:
            skipped.append(SkippedRecord(rel, reason))
            continue
        try:
            info = candidate.stat()
        except OSError:
            skipped.append(SkippedRecord(rel, "unreadable"))
            continue
        if info.st_size > MAX_FILE_BYTES:
            skipped.append(SkippedRecord(rel, "exceeds single-file size limit"))
            continue
        if candidate.suffix.lower() not in SOURCE_SUFFIXES:
            skipped.append(SkippedRecord(rel, "unsupported type"))
            continue
        try:
            raw = candidate.read_bytes()
        except OSError:
            skipped.append(SkippedRecord(rel, "unreadable"))
            continue
        if b"\x00" in raw:
            skipped.append(SkippedRecord(rel, "binary content"))
            continue
        try:
            readable[rel] = raw.decode("utf-8")
        except UnicodeDecodeError:
            skipped.append(SkippedRecord(rel, "non UTF-8 text"))
    return readable, skipped


def _tokens(text: str) -> list[str]:
    """Identifier tokens plus sub-tokens split on snake_case and camelCase."""
    output: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        lower = raw.lower()
        if len(lower) >= 3 and lower not in _STOPWORDS:
            output.append(lower)
        parts = [part for part in raw.strip("_").split("_") if part]
        for part in parts:
            subs = _CAMEL_RE.findall(part)
            if len(subs) == 1 and subs[0].lower() == lower:
                continue
            for sub in subs:
                lowered = sub.lower()
                if len(lowered) >= 3 and lowered not in _STOPWORDS:
                    output.append(lowered)
    return output


def _doc_tokens(content: str) -> tuple[set[str], set[str]]:
    full: set[str] = set()
    sub: set[str] = set()
    for raw in _TOKEN_RE.findall(content):
        lower = raw.lower()
        if len(lower) >= 3 and lower not in _STOPWORDS:
            full.add(lower)
        parts = [part for part in raw.strip("_").split("_") if part]
        for part in parts:
            subs = _CAMEL_RE.findall(part)
            if len(subs) == 1 and subs[0].lower() == lower:
                continue
            for sub_token in subs:
                lowered = sub_token.lower()
                if len(lowered) >= 3 and lowered not in _STOPWORDS:
                    sub.add(lowered)
    return full, sub


def _add_weighted_tokens(
    weights: Counter[str], text: str, base: float, *, subtoken_factor: float = 0.3
) -> None:
    full_counter: Counter[str] = Counter()
    sub_counter: Counter[str] = Counter()
    for raw in _TOKEN_RE.findall(text):
        lower = raw.lower()
        if len(lower) >= 3 and lower not in _STOPWORDS:
            full_counter[lower] += 1
        parts = [part for part in raw.strip("_").split("_") if part]
        for part in parts:
            subs = _CAMEL_RE.findall(part)
            if len(subs) == 1 and subs[0].lower() == lower:
                continue
            for sub_token in subs:
                lowered = sub_token.lower()
                if len(lowered) >= 3 and lowered not in _STOPWORDS:
                    sub_counter[lowered] += 1
    for token, count in full_counter.items():
        weights[token] += base * (1.0 + math.log(count))
    for token, count in sub_counter.items():
        weights[token] += base * subtoken_factor * (1.0 + math.log(count))


def _specific_test_text(text: str) -> str:
    """Return identifiers and quoted literals from a test, not generic prose."""
    pieces: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        if len(raw) < 4:
            continue
        if "_" in raw or any(char.isupper() for char in raw[1:]) or raw.isupper():
            pieces.append(raw)
    pieces.extend(
        match.group(1)
        for match in re.finditer(r"""["']([^"'\n]{4,160})["']""", text)
    )
    return " ".join(pieces)


def failure_highlights(text: str, limit: int = 6_000) -> str:
    """Condense noisy verification output to the lines that explain failure."""
    lines = text.splitlines()
    picked: list[str] = []
    for line in lines:
        stripped = line.strip()
        if _ERROR_HINT_RE.search(stripped):
            picked.append(stripped[:260])
    if not picked:
        picked = [line.strip()[:260] for line in lines[-40:]]
    joined = "\n".join(picked)
    if len(joined) <= limit:
        return joined
    head = limit // 2
    tail = limit - head - 32
    return f"{joined[:head]}\n... [failure clipped] ...\n{joined[-tail:]}"


def _query_weights(goal: str, test_content: str, failure_text: str) -> Counter[str]:
    weights: Counter[str] = Counter()
    _add_weighted_tokens(weights, goal, 5.0)
    _add_weighted_tokens(weights, _specific_test_text(test_content), 2.0)
    if failure_text:
        _add_weighted_tokens(weights, failure_highlights(failure_text), 3.0)
    return weights


_PY_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import\s+([^\n#]+)|"
    r"import\s+([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)*))",
    re.M,
)
_TS_IMPORT_RE = re.compile(
    r"""(?:from\s+|import\s*\(\s*|import\s+)["']([^"']+)["']"""
)
_PATH_LITERAL_RE = re.compile(
    r"(?:backend|frontend)/[A-Za-z0-9_./-]+\.(?:py|tsx?|jsx?|json|css|html|md)"
)
_SRC_LITERAL_RE = re.compile(r"""["'](/src/[A-Za-z0-9_./-]+\.(?:tsx?|jsx?|json|css))["']""")
_ROUTE_DECORATOR_RE = re.compile(
    r"""^\s*@\w+\.(get|post|put|patch|delete|websocket)\(\s*["']([^"']+)["']""",
    re.M,
)
_ROUTER_PREFIX_RE = re.compile(r"""\bAPIRouter\(\s*prefix\s*=\s*["']([^"']*)["']""")
_TEST_URL_RE = re.compile(r"""["'](/api/[^"'\n]*?)(?:["']|$)""")


def _python_candidates(module: str) -> list[str]:
    relative = module.replace(".", "/")
    return [f"backend/{relative}.py", f"backend/{relative}/__init__.py"]


def _resolve_ts(base: str, specifier: str) -> list[str]:
    clean = specifier.split("?", 1)[0].split("#", 1)[0]
    if not clean.startswith("."):
        return []
    parent = PurePosixPath(base).parent
    joined = PurePosixPath(os.path.normpath((parent / clean).as_posix())).as_posix()
    candidates = [joined]
    for suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json", ".css"):
        candidates.append(joined + suffix)
    for suffix in ("/index.ts", "/index.tsx", "/index.js", "/index.jsx"):
        candidates.append(joined + suffix)
    return candidates


def _python_import_modules(content: str) -> list[str]:
    modules: list[str] = []
    for match in _PY_IMPORT_RE.finditer(content):
        if match.group(1):
            base = match.group(1)
            if base.split(".")[0] != "apex":
                continue
            modules.append(base)
            for part in match.group(2).split(","):
                name = part.strip().split(" as ")[0].strip()
                if re.fullmatch(r"[A-Za-z_]\w*", name):
                    modules.append(f"{base}.{name}")
        elif match.group(3):
            for item in match.group(3).split(","):
                module = item.strip()
                if module and module.split(".")[0] == "apex":
                    modules.append(module)
    return modules


def _resolve_python_modules(modules: list[str], available: set[str]) -> list[str]:
    found: list[str] = []
    for module in modules:
        for candidate in _python_candidates(module):
            if candidate in available and candidate not in found:
                found.append(candidate)
    return found


def referenced_files(
    test_path: str, test_content: str, available: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Return existing repo files referenced by a test and missing references."""
    available_set = set(available)
    found: list[str] = []
    missing: list[str] = []

    def add(candidate: str) -> None:
        if candidate in available_set and candidate not in found:
            found.append(candidate)

    if test_path.endswith(".py"):
        modules = _python_import_modules(test_content)
        for module in modules:
            existing = [
                candidate
                for candidate in _python_candidates(module)
                if candidate in available_set
            ]
            if existing:
                for candidate in existing:
                    add(candidate)
            elif module.count(".") == 0:
                missing.append(f"module {module}")
        # `from apex.api.routers import live` already resolves apex/api/routers/live.py;
        # only report a missing symbol when the base module itself is absent.
        for match in _PY_IMPORT_RE.finditer(test_content):
            if not match.group(1):
                continue
            base = match.group(1)
            if base.split(".")[0] != "apex":
                continue
            if any(candidate in available_set for candidate in _python_candidates(base)):
                continue
            imported = [
                part.strip().split(" as ")[0].strip()
                for part in match.group(2).split(",")
            ]
            if any(
                re.fullmatch(r"[A-Za-z_]\w*", name)
                and any(
                    candidate in available_set
                    for candidate in _python_candidates(f"{base}.{name}")
                )
                for name in imported
            ):
                # Namespace package: the imported submodule exists even without
                # an __init__.py for the base package.
                continue
            if base not in [item.removeprefix("module ") for item in missing]:
                missing.append(f"module {base}")
    else:
        for specifier in _TS_IMPORT_RE.findall(test_content):
            candidates = _resolve_ts(test_path, specifier)
            existing = [candidate for candidate in candidates if candidate in available_set]
            if existing:
                add(existing[0])
            elif specifier.startswith("."):
                missing.append(specifier)
    for literal in _PATH_LITERAL_RE.findall(test_content):
        add(literal)
    for source_literal in _SRC_LITERAL_RE.findall(test_content):
        add("frontend" + source_literal)
    return found, sorted(set(missing))


def expand_imports(
    selected: Iterable[str],
    files: dict[str, str],
    available: set[str],
) -> dict[str, list[str]]:
    """Return direct local imports of selected files (path -> imported paths)."""
    result: dict[str, list[str]] = {}
    for path in selected:
        content = files.get(path)
        if content is None:
            continue
        imports: list[str] = []
        if path.endswith(".py"):
            modules = _python_import_modules(content)
            for candidate in _resolve_python_modules(modules, available):
                if candidate != path:
                    imports.append(candidate)
        elif path.endswith((".ts", ".tsx", ".js", ".jsx")):
            for specifier in _TS_IMPORT_RE.findall(content):
                candidates = _resolve_ts(path, specifier)
                existing = [
                    candidate
                    for candidate in candidates
                    if candidate in available and candidate != path
                ]
                if existing:
                    imports.append(existing[0])
        result[path] = sorted(set(imports))
    return result


def _import_distances(
    seeds: Iterable[str], files: dict[str, str], max_depth: int = IMPORT_EXPANSION_DEPTH
) -> dict[str, int]:
    available = set(files)
    distances: dict[str, int] = {}
    frontier = list(dict.fromkeys(seeds))
    for depth in range(1, max_depth + 1):
        if not frontier:
            break
        imports = expand_imports(frontier, files, available)
        next_frontier: list[str] = []
        for targets in imports.values():
            for target in targets:
                if target not in distances:
                    distances[target] = depth
                    next_frontier.append(target)
        frontier = next_frontier
    return distances


def _source_candidate(path: str, *, side: str | None = None) -> bool:
    if is_test_path(path) or path.endswith("/__init__.py"):
        return False
    if path.startswith("backend/apex/"):
        file_side = "backend"
    elif path.startswith("frontend/src/"):
        file_side = "frontend"
    else:
        return False
    return side is None or file_side == side


def _test_urls(test_content: str) -> set[str]:
    urls: set[str] = set()
    for match in re.finditer(r"""["'](/api/[^"'\n]*)""", test_content):
        raw = match.group(1)
        if "?" in raw:
            raw = raw.split("?", 1)[0]
        if "{" in raw:
            prefix = raw.split("{", 1)[0]
            if prefix.endswith("/"):
                urls.add(prefix)
                continue
            raw = prefix
        if raw.startswith("/api/") and raw.rstrip("/"):
            urls.add(raw.rstrip("/"))
    return urls


def _route_pattern_matches(route: str, url: str) -> bool:
    if url.endswith("/"):
        return route.startswith(url) and len(route) > len(url)
    parts = re.split(r"(\{[^}/]+\})", route)
    pattern = "".join(
        "[^/]+" if part.startswith("{") and part.endswith("}") else re.escape(part)
        for part in parts
    )
    return re.fullmatch(pattern, url) is not None


def _route_hits(files: dict[str, str], urls: set[str]) -> dict[str, set[str]]:
    if not urls:
        return {}
    hits: dict[str, set[str]] = {}
    for path, content in files.items():
        if not path.endswith(".py") or is_test_path(path):
            continue
        decorators = _ROUTE_DECORATOR_RE.findall(content)
        if not decorators:
            continue
        prefix_match = _ROUTER_PREFIX_RE.search(content)
        prefix = prefix_match.group(1) if prefix_match else ""
        routes: list[str] = []
        for _method, route_path in decorators:
            combined = "/" + "/".join(
                part.strip("/") for part in (prefix, route_path) if part.strip("/")
            )
            if combined != "/":
                combined = combined.rstrip("/")
            routes.append(combined)
        matched = {
            url
            for url in urls
            if any(_route_pattern_matches(route, url) for route in routes)
        }
        if matched:
            hits[path] = matched
    return hits


def _score_files(
    files: dict[str, str],
    paths: Iterable[str],
    weights: Counter[str],
) -> dict[str, float]:
    path_list = list(paths)
    doc_tokens: dict[str, tuple[set[str], set[str]]] = {}
    path_tokens: dict[str, set[str]] = {}
    for path in path_list:
        doc_tokens[path] = _doc_tokens(files[path])
        path_tokens[path] = set(_tokens(path))
    total = max(1, len(path_list))
    document_frequency: Counter[str] = Counter()
    for full, sub in doc_tokens.values():
        for token in full | sub:
            document_frequency[token] += 1
    scores: dict[str, float] = {}
    for path in path_list:
        full, sub = doc_tokens[path]
        score = 0.0
        for token, weight in weights.items():
            matched = 1.0 if token in full else (0.35 if token in sub else 0.0)
            if matched == 0.0 and token not in path_tokens[path]:
                continue
            idf = math.log(1.0 + total / (1.0 + document_frequency.get(token, 0)))
            score += weight * idf * matched
            if token in path_tokens[path]:
                score += weight * idf
        size_factor = 1.0 + math.log10(1.0 + len(full) + len(sub))
        scores[path] = score / size_factor
    return scores


def _choose_excerpt_chunks(
    content: str,
    chunk_lines: int,
    weights: Counter[str],
    max_chars: int,
) -> tuple[int, ...]:
    lines = content.splitlines(keepends=True)
    if not lines or max_chars < 200:
        return ()
    chunks = [
        "".join(lines[index : index + chunk_lines])
        for index in range(0, len(lines), chunk_lines)
    ]
    if len(chunks) <= 1:
        return (0,) if len(_render_excerpt(lines, chunk_lines, (0,))) <= max_chars else ()
    chunk_tokens = [_doc_tokens(piece) for piece in chunks]
    document_frequency: Counter[str] = Counter()
    for full, sub in chunk_tokens:
        for token in full | sub:
            document_frequency[token] += 1
    total = len(chunks)
    scores: list[float] = []
    for index, (full, sub) in enumerate(chunk_tokens):
        chunk_score = 0.0
        for token, weight in weights.items():
            matched = 1.0 if token in full else (0.3 if token in sub else 0.0)
            if matched == 0.0:
                continue
            idf = math.log(1.0 + total / (1.0 + document_frequency.get(token, 0)))
            chunk_score += weight * idf * matched
        if index == 0:
            chunk_score += 12.0
        if index == total - 1:
            chunk_score += 6.0
        scores.append(chunk_score)
    order = sorted(range(total), key=lambda index: (-scores[index], index))
    selected: list[int] = []
    for index in order:
        if scores[index] <= 0.0:
            continue
        candidate = tuple(sorted(selected + [index]))
        cost = len(_render_excerpt(lines, chunk_lines, candidate))
        if cost <= max_chars:
            selected.append(index)
    if not selected:
        return ()
    return tuple(sorted(selected))


def select_context(
    root: Path,
    *,
    goal: str,
    pass_test: str,
    failure_text: str = "",
    max_chars: int = 72_000,
    chunk_lines: int = DEFAULT_CHUNK_LINES,
    pinned: Iterable[str] = (),
    extra_query: str = "",
) -> ContextResult:
    """Select, read, and verify repository context for one model attempt."""
    if max_chars < 8_000:
        raise ContextError("Context budget is too small")
    files, skipped = repository_inventory(root)
    if pass_test not in files:
        raise ContextError(f"Pass test is missing from the workspace: {pass_test}")

    test_content = files[pass_test]
    side = "backend" if pass_test.startswith("backend/") else "frontend"
    mandatory: list[str] = [pass_test]
    for candidate in pinned:
        if candidate in files and candidate not in mandatory:
            mandatory.append(candidate)
    referenced, _missing = referenced_files(pass_test, test_content, files)
    for candidate in referenced:
        if candidate not in mandatory:
            mandatory.append(candidate)

    test_urls = _test_urls(test_content)
    route_hits = _route_hits(files, test_urls)
    seeds = list(mandatory) + [path for path in route_hits if path not in mandatory]
    distances = _import_distances(seeds, files)
    weights = _query_weights(f"{goal}\n{extra_query}", test_content, failure_text)

    all_source = [
        path for path in files if _source_candidate(path) and path not in mandatory
    ]
    score_paths = sorted(set(all_source) | set(mandatory))
    scores = _score_files(files, score_paths, weights)

    def priority(path: str) -> float:
        distance = distances.get(path)
        factor = (
            1.35
            if distance == 1
            else 1.22
            if distance == 2
            else 1.12
            if distance == 3
            else 1.0
        )
        return scores.get(path, 0.0) * factor

    ranked_optional = sorted(
        all_source,
        key=lambda path: (0 if path in route_hits else 1, -priority(path), path),
    )
    route_paths = [
        path
        for path in sorted(route_hits)
        if path in files and path not in mandatory and not is_test_path(path)
    ]
    optional_paths: list[str] = []
    expanded_candidates = [
        path
        for path in ranked_optional
        if _source_candidate(path, side=side)
        and path not in route_hits
        and path in distances
        and scores.get(path, 0.0) >= OPTIONAL_MIN_SCORE
    ]
    optional_paths.extend(expanded_candidates[:MAX_OPTIONAL_FILES])
    non_expanded = [
        path
        for path in ranked_optional
        if _source_candidate(path, side=side)
        and path not in route_hits
        and path not in distances
        and scores.get(path, 0.0) > 0.0
    ]
    if non_expanded and len(optional_paths) < MAX_OPTIONAL_FILES:
        top = non_expanded[0]
        second_score = scores.get(non_expanded[1], 0.0) if len(non_expanded) > 1 else 0.0
        if scores[top] >= 45.0 and scores[top] >= 1.5 * max(second_score, 0.01):
            optional_paths.append(top)

    # ---- Budgeted display plan -------------------------------------------
    plan: dict[str, tuple[int, ...] | None] = {}
    used = 0
    skip_reasons: dict[str, str] = {}

    def full_cost(path: str) -> int:
        return len(files[path].encode("utf-8"))

    def add_full(path: str) -> bool:
        nonlocal used
        if path in plan:
            return True
        cost = full_cost(path)
        if used + cost > max_chars:
            return False
        plan[path] = None
        used += cost
        return True

    def add_excerpt(path: str, cap: int) -> bool:
        nonlocal used
        if path in plan:
            return True
        budget = min(cap, max_chars - used)
        if budget < MIN_EXCERPT_CHARS:
            return False
        indices = _choose_excerpt_chunks(
            files[path], chunk_lines, weights, budget
        )
        if not indices:
            return False
        cost = len(
            _render_excerpt(files[path].splitlines(keepends=True), chunk_lines, indices)
        )
        if cost > budget:
            return False
        plan[path] = indices
        used += cost
        return True

    # 1. The acceptance test is always shown in full first.
    if not add_full(pass_test):
        raise ContextError("Pass test does not fit in context budget")

    # 2. Small mandatory/route files are shown in full before any excerpts.
    full_first = [path for path in mandatory if path != pass_test]
    full_first.extend(path for path in route_paths if path not in full_first)
    for path in full_first:
        if full_cost(path) <= FULL_FILE_LIMIT and not add_full(path):
            skip_reasons[path] = "context budget"

    # 3. Large mandatory/route files are shown as verified excerpts.
    for path in full_first:
        if path in plan:
            continue
        if full_cost(path) > FULL_FILE_LIMIT and not add_excerpt(
            path, MANDATORY_EXCERPT_CHARS
        ):
            skip_reasons[path] = "context budget"

    # 4. Optional relevant files: full when small, verified excerpts when large.
    for path in optional_paths:
        if full_cost(path) <= OPTIONAL_FULL_LIMIT:
            if not add_full(path) and path not in plan:
                skip_reasons[path] = "context budget"
        else:
            if not add_excerpt(path, OPTIONAL_EXCERPT_CHARS):
                skip_reasons[path] = "context budget"

    ordered_paths = [path for path in plan]
    records: list[ReadRecord] = []
    read_total_bytes = 0
    for path in ordered_paths:
        record = read_verified(root, path, chunk_lines=chunk_lines)
        shown = plan[path]
        if shown is not None:
            record = ReadRecord(
                path=record.path,
                bytes=record.bytes,
                lines=record.lines,
                chunks=record.chunks,
                sha256=record.sha256,
                coverage=record.coverage,
                chunk_lines=record.chunk_lines,
                chunk_records=record.chunk_records,
                content=record.content,
                shown_chunks=shown,
            )
        records.append(record)
        read_total_bytes += record.bytes

    chosen_set = set(ordered_paths)
    for path in files:
        if path in chosen_set:
            continue
        if is_test_path(path) and path != pass_test:
            reason = "other test file"
        elif path in mandatory or path in route_hits:
            reason = skip_reasons.get(path, "context budget")
        elif path.endswith("/__init__.py") and path.startswith(SOURCE_ROOTS):
            reason = "package init filler"
        elif _source_candidate(path):
            reason = skip_reasons.get(path, "not relevant to task")
        else:
            reason = "outside task source scope"
        skipped.append(SkippedRecord(path, reason))
    skipped.sort(key=lambda record: record.path)
    prompt_total = sum(len(record.prompt_text()) for record in records)
    return ContextResult(
        records=tuple(records),
        skipped=tuple(skipped),
        total_bytes=read_total_bytes,
        max_chars=max_chars,
        total_prompt_chars=prompt_total,
    )


def format_read_summary_lines(
    records: Iterable[ReadRecord], skipped_counts: Counter[str] | dict[str, int]
) -> list[str]:
    record_list = list(records)
    total_bytes = sum(record.bytes for record in record_list)
    total_chunks = sum(record.chunks for record in record_list)
    prompt_chars = sum(len(record.prompt_text()) for record in record_list)
    lines = [
        f"read {len(record_list)} files, {total_bytes} bytes, {total_chunks} verified chunks, "
        f"prompt_chars={prompt_chars}; coverage_verified="
        f"{all(record.coverage == 1.0 for record in record_list)}"
    ]
    for record in record_list:
        shown = "full"
        if record.shown_chunks is not None:
            ranges = ", ".join(
                f"{first}-{last}" for first, last in record.shown_ranges()
            )
            shown = f"excerpt lines {ranges}"
        lines.append(
            f"  READ {record.path}: {record.lines} lines, {record.bytes} bytes, "
            f"{record.chunks} chunks, sha256={record.sha256[:12]}…, "
            f"coverage={record.coverage}, shown={shown}"
        )
    for reason, count in sorted(skipped_counts.items()):
        lines.append(f"  SKIPPED {count} ({reason})")
    return lines


def format_read_summary(report: dict) -> str:
    """Compact human-readable coverage report for logs and reports."""
    return "\n".join(report.get("summary") or [])
