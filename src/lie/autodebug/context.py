"""Private snapshots, verified chunked reads, module grouping and prompt context."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..bench_context import ContextError, ReadRecord, read_verified, safe_relpath
from .adapters.base import Adapter

MAX_COPY_FILES = 3000
MAX_COPY_BYTES = 50 * 1024 * 1024
MAX_COPY_FILE = 10 * 1024 * 1024
MAX_READ_FILES = 2000
REVIEW_UNIT_CHARS = 20_000
PROMPT_CONTEXT_CHARS = 20_000
LARGE_FILE_CHARS = 12_000

EXCLUDED_COPY_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "vendor",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "dist",
    "build",
    "out",
    "target",
    ".next",
    ".nuxt",
    ".parcel-cache",
    ".turbo",
    ".gradle",
    ".idea",
}
SECRET_FILE_RE = re.compile(
    r"(^\.env(?:\.|$)|^\.npmrc$|^\.pypirc$|\.pem$|\.key$|\.p12$|\.pfx$|"
    r"^id_(?:rsa|dsa|ecdsa|ed25519)|^credentials\.json$|^secrets\.json$)",
    re.IGNORECASE,
)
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
    ".bz2",
    ".xz",
    ".7z",
    ".pdf",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
    ".o",
    ".a",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".mp4",
    ".mov",
    ".class",
    ".jar",
}
GITHUB_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?"
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_relative(path: str) -> str | None:
    raw = path.strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    try:
        return safe_relpath(raw)
    except ContextError:
        return None


def snapshot_tree_digest(root: Path) -> str:
    """Hash paths and regular-file contents without following symlinks."""
    digest = hashlib.sha256()
    for directory, folders, names in os.walk(root, followlinks=False):
        base = Path(directory)
        kept_folders: list[str] = []
        for name in sorted(folders):
            if name in EXCLUDED_COPY_DIRS or name.startswith("."):
                continue
            candidate = base / name
            relative = candidate.relative_to(root).as_posix()
            try:
                info = os.lstat(candidate)
            except OSError:
                digest.update(f"missing-dir:{relative}\n".encode())
                continue
            if stat.S_ISLNK(info.st_mode):
                try:
                    target = os.readlink(candidate)
                except OSError:
                    target = "?"
                digest.update(f"linkdir:{relative}:{target}\n".encode())
                continue
            if stat.S_ISDIR(info.st_mode):
                kept_folders.append(name)
        folders[:] = kept_folders
        for name in sorted(names):
            candidate = base / name
            relative = candidate.relative_to(root).as_posix()
            try:
                info = os.lstat(candidate)
            except OSError:
                digest.update(f"missing:{relative}\n".encode())
                continue
            if stat.S_ISLNK(info.st_mode):
                try:
                    target = os.readlink(candidate)
                except OSError:
                    target = "?"
                digest.update(f"link:{relative}:{target}\n".encode())
            elif stat.S_ISREG(info.st_mode):
                file_hash = hashlib.sha256()
                try:
                    with candidate.open("rb") as stream:
                        while chunk := stream.read(1024 * 1024):
                            file_hash.update(chunk)
                except OSError:
                    file_hash.update(b"unreadable")
                digest.update(
                    f"file:{relative}:{info.st_mode}:{info.st_size}:{file_hash.hexdigest()}\n".encode()
                )
    return digest.hexdigest()


@dataclass
class CopyResult:
    copied: list[str]
    skipped: list[dict[str, str]]
    total_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "copied_count": len(self.copied),
            "total_bytes": self.total_bytes,
            "skipped": self.skipped,
        }


def copy_repository(source: Path, destination: Path) -> CopyResult:
    """Copy regular files into a private working copy; never follow symlinks."""
    source = source.resolve()
    destination = destination.resolve()
    if not source.is_dir():
        raise ValueError("Source repository is not a directory")
    if destination == source or destination.is_relative_to(source):
        raise ValueError("Destination must be outside the source repository")
    copied: list[str] = []
    skipped: list[dict[str, str]] = []
    total_bytes = 0
    destination.mkdir(parents=True, exist_ok=False, mode=0o755)
    os.chmod(destination, 0o755)
    for directory, folders, names in os.walk(source, followlinks=False):
        base = Path(directory)
        relative_dir = base.relative_to(source)
        kept: list[str] = []
        for name in sorted(folders):
            candidate = base / name
            relative = (relative_dir / name).as_posix()
            if name in EXCLUDED_COPY_DIRS:
                skipped.append({"path": relative + "/", "reason": "excluded directory (dependencies, VCS, build, cache or tool state)"})
            elif name.startswith("."):
                skipped.append({"path": relative + "/", "reason": "hidden directory"})
            elif candidate.is_symlink():
                skipped.append({"path": relative, "reason": "symlink"})
            else:
                kept.append(name)
        folders[:] = kept
        for name in sorted(names):
            candidate = base / name
            relative = (relative_dir / name).as_posix()
            try:
                info = os.lstat(candidate)
            except OSError:
                skipped.append({"path": relative, "reason": "unreadable"})
                continue
            if stat.S_ISLNK(info.st_mode):
                skipped.append({"path": relative, "reason": "symlink"})
                continue
            if not stat.S_ISREG(info.st_mode):
                skipped.append({"path": relative, "reason": "not a regular file"})
                continue
            if SECRET_FILE_RE.search(name):
                skipped.append({"path": relative, "reason": "possible secret or credential file"})
                continue
            if name.startswith("."):
                skipped.append({"path": relative, "reason": "hidden file"})
                continue
            if info.st_size > MAX_COPY_FILE:
                skipped.append({"path": relative, "reason": "single file exceeds 10 MB copy limit"})
                continue
            if len(copied) >= MAX_COPY_FILES or total_bytes + info.st_size > MAX_COPY_BYTES:
                raise ValueError(
                    "Repository exceeds Auto Debug snapshot limits (3000 files or 50 MB)"
                )
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            file_bytes = 0
            try:
                with candidate.open("rb") as reader, target.open("wb") as writer:
                    while chunk := reader.read(1024 * 1024):
                        file_bytes += len(chunk)
                        if file_bytes > MAX_COPY_FILE:
                            raise ValueError(
                                f"Repository file {relative} exceeds 10 MB copy limit"
                            )
                        if total_bytes + file_bytes > MAX_COPY_BYTES:
                            raise ValueError(
                                "Repository exceeds Auto Debug snapshot limits (3000 files or 50 MB)"
                            )
                        writer.write(chunk)
                os.chmod(target, (stat.S_IMODE(info.st_mode) & 0o777) | 0o644)
            except OSError as error:
                raise ValueError(f"Could not copy repository file {relative}: {error}") from None
            copied.append(relative)
            total_bytes += file_bytes
    copied.sort()
    return CopyResult(copied, skipped, total_bytes)


@dataclass
class Inventory:
    readable: dict[str, ReadRecord]
    skipped: list[dict[str, str]]


def collect_inventory(
    root: Path, chunk_lines: int = 80, *, max_files: int = MAX_READ_FILES
) -> Inventory:
    readable: dict[str, ReadRecord] = {}
    skipped: list[dict[str, str]] = []
    all_files: list[str] = []
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(name for name in folders if name != ".git")
        base = Path(directory)
        relative_dir = base.relative_to(root)
        for name in sorted(names):
            all_files.append((relative_dir / name).as_posix())
    all_files.sort()
    for relative in all_files:
        if len(readable) >= max_files:
            skipped.append({"path": relative, "reason": "read file limit reached"})
            continue
        if Path(relative).suffix.lower() in BINARY_SUFFIXES:
            skipped.append({"path": relative, "reason": "binary or unsupported type"})
            continue
        try:
            readable[relative] = read_verified(root, relative, chunk_lines=chunk_lines)
        except ContextError as error:
            skipped.append({"path": relative, "reason": str(error)})
    return Inventory(readable, skipped)


def summarize_readable(readable: dict[str, ReadRecord], adapter: Adapter) -> dict[str, object]:
    entries = []
    for path in sorted(readable):
        record = readable[path]
        if adapter.is_source_path(path):
            kind = "source"
        elif adapter.is_test_path(path):
            kind = "test_context"
        else:
            kind = "other_context"
        entries.append(
            {
                "path": path,
                "kind": kind,
                "bytes": record.bytes,
                "lines": record.lines,
                "chunks": record.chunks,
                "sha256": record.sha256,
                "coverage": record.coverage,
            }
        )
    return {
        "files": entries,
        "read_count": len(entries),
        "read_bytes": sum(int(item["bytes"]) for item in entries),
        "read_chunks": sum(int(item["chunks"]) for item in entries),
        "coverage_verified": all(item["coverage"] == 1.0 for item in entries),
    }


def _numbered_lines(content: str, start_line: int = 1) -> str:
    lines = content.splitlines()
    return "\n".join(f"{start_line + index}: {line}" for index, line in enumerate(lines))


def render_numbered_block(
    path: str,
    content: str,
    *,
    digest: str | None = None,
    total_lines: int | None = None,
    total_chunks: int | None = None,
    chunk_start: int | None = None,
    chunk_end: int | None = None,
) -> str:
    detail = f", sha256 {digest[:12]}" if digest else ""
    if chunk_start is not None:
        header = (
            f"===== FILE: {path} ({total_lines} lines, {total_chunks} verified chunks{detail}; "
            f"EXCERPT showing verified chunk lines {chunk_start}-{chunk_end} of {total_lines}; "
            "line numbers are for reference only) ====="
        )
        body = _numbered_lines(content, chunk_start)
    else:
        header = f"===== FILE: {path} ({total_lines if total_lines is not None else len(content.splitlines())} lines{detail}) ====="
        body = _numbered_lines(content, 1)
    return f"{header}\n{body}\n===== END FILE: {path} ====="


def render_raw_block(path: str, content: str) -> str:
    body = content if content.endswith("\n") or not content else content + "\n"
    return f"===== FILE: {path} =====\n{body}===== END FILE: {path} ====="


def build_review_units(
    adapter: Adapter,
    readable: dict[str, ReadRecord],
    *,
    chunk_lines: int = 80,
) -> list[dict[str, object]]:
    """Group source files into module review units, chunking large files."""
    groups: dict[str, list[str]] = {}
    for path in sorted(readable):
        if adapter.is_source_path(path):
            parent = PurePosixPath(path).parent.as_posix()
            groups.setdefault(parent, []).append(path)

    units: list[dict[str, object]] = []
    for parent in sorted(groups):
        small_paths: list[str] = []
        for path in groups[parent]:
            record = readable[path]
            needs_chunks = record.lines > chunk_lines or len(record.content) > REVIEW_UNIT_CHARS
            if not needs_chunks:
                small_paths.append(path)
                continue
            lines = record.content.splitlines(keepends=True)
            for chunk_index, chunk in enumerate(record.chunk_records, 1):
                offset = chunk.start_line - 1
                chunk_text = "".join(lines[offset : offset + chunk.line_count])
                if not chunk_text:
                    continue
                start = chunk.start_line
                end = start + chunk.line_count - 1
                blocks = [
                    render_numbered_block(
                        path,
                        chunk_text,
                        digest=record.sha256,
                        total_lines=record.lines,
                        total_chunks=record.chunks,
                        chunk_start=start,
                        chunk_end=end,
                    )
                ]
                units.append(
                    {
                        "module": parent,
                        "kind": "chunk",
                        "files": [
                            {
                                "path": path,
                                "sha256": record.sha256,
                                "verified_chunk_sha256": chunk.sha256,
                                "chunk_index": chunk_index,
                                "lines": record.lines,
                                "chunks": record.chunks,
                                "bytes": record.bytes,
                                "excerpt": not (start == 1 and end == record.lines),
                                "line_start": start,
                                "line_end": end,
                            }
                        ],
                        "chars": sum(len(block) for block in blocks),
                        "blocks": blocks,
                    }
                )
        batch: list[str] = []
        batch_chars = 0

        def flush() -> None:
            nonlocal batch, batch_chars
            if not batch:
                return
            blocks = []
            files = []
            for path in batch:
                record = readable[path]
                blocks.append(
                    render_numbered_block(
                        path,
                        record.content,
                        digest=record.sha256,
                        total_lines=record.lines,
                    )
                )
                files.append(
                    {
                        "path": path,
                        "sha256": record.sha256,
                        "lines": record.lines,
                        "chunks": record.chunks,
                        "bytes": record.bytes,
                        "excerpt": False,
                        "line_start": None,
                        "line_end": None,
                    }
                )
            units.append(
                {
                    "module": parent,
                    "kind": "files",
                    "files": files,
                    "chars": sum(len(block) for block in blocks),
                    "blocks": blocks,
                }
            )
            batch = []
            batch_chars = 0

        for path in small_paths:
            record = readable[path]
            block_len = len(record.content) + 160
            if batch and batch_chars + block_len > REVIEW_UNIT_CHARS:
                flush()
            batch.append(path)
            batch_chars += block_len
        flush()
    units.sort(
        key=lambda unit: (
            str(unit["module"]),
            unit["files"][0]["path"] if unit["files"] else "",
            unit["files"][0].get("line_start") or 0,
        )
    )
    for index, unit in enumerate(units, 1):
        unit["unit_index"] = index
    return units


def compact_reading_record(record: ReadRecord) -> dict[str, object]:
    return {
        "path": record.path,
        "bytes": record.bytes,
        "lines": record.lines,
        "chunks": record.chunks,
        "sha256": record.sha256,
        "coverage": record.coverage,
        "chunk_hashes": [chunk.sha256 for chunk in record.chunk_records],
    }


def _excerpt_around(record: ReadRecord, focus_line: int, chunk_lines: int = 80) -> tuple[int, str, int]:
    lines = record.content.splitlines(keepends=True)
    total = len(lines)
    if total <= chunk_lines * 2:
        return 1, record.content, total
    center = max(1, min(total, focus_line or 1))
    chunk_index = (center - 1) // chunk_lines
    start = max(0, (chunk_index - 1) * chunk_lines)
    end = min(total, start + chunk_lines * 2)
    if start == 0:
        end = min(total, chunk_lines * 2)
    return start + 1, "".join(lines[start:end]), end


def select_prompt_context(
    adapter: Adapter,
    readable: dict[str, ReadRecord],
    target_path: str | None,
    *,
    focus_line: int = 0,
    max_chars: int = PROMPT_CONTEXT_CHARS,
    proof_path: str | None = None,
    chunk_lines: int = 80,
) -> dict[str, object]:
    """Choose verified source/test context for a proof or fix prompt."""
    blocks: list[str] = []
    files_shown: list[dict[str, object]] = []
    remaining = max_chars

    def add_block(path: str, text: str, kind: str, *, excerpted: bool = False, line_start: int | None = None, line_end: int | None = None) -> None:
        nonlocal remaining
        block = render_raw_block(path, text)
        if len(block) > remaining:
            return
        blocks.append(block)
        remaining -= len(block)
        files_shown.append(
            {
                "path": path,
                "kind": kind,
                "excerpted": excerpted,
                "line_start": line_start,
                "line_end": line_end,
            }
        )

    ordered_targets: list[str] = []
    if target_path and target_path in readable:
        ordered_targets.append(target_path)
    if proof_path and proof_path in readable and proof_path not in ordered_targets:
        ordered_targets.append(proof_path)
    for path in ordered_targets:
        record = readable[path]
        is_proof = path == proof_path
        kind = "proof_test" if is_proof else "target"
        if len(record.content) <= LARGE_FILE_CHARS or is_proof:
            if len(record.content) > 32_000 and not is_proof:
                start, text, end = _excerpt_around(record, focus_line, chunk_lines)
                add_block(path, text, kind, excerpted=True, line_start=start, line_end=end)
            else:
                add_block(path, record.content, kind)
        else:
            start, text, end = _excerpt_around(record, focus_line, chunk_lines)
            add_block(path, text, kind, excerpted=True, line_start=start, line_end=end)

    test_paths = [
        path
        for path in sorted(readable)
        if adapter.is_test_path(path) and path != proof_path and path not in ordered_targets
    ]
    for path in test_paths[:3]:
        record = readable[path]
        if len(record.content) <= 4000:
            add_block(path, record.content, "existing_test")
        else:
            start, text, end = _excerpt_around(record, 1, chunk_lines)
            add_block(path, text, "existing_test", excerpted=True, line_start=start, line_end=end)

    parent = PurePosixPath(target_path).parent.as_posix() if target_path else ""
    sibling_paths = [
        path
        for path in sorted(readable)
        if adapter.is_source_path(path)
        and path != target_path
        and PurePosixPath(path).parent.as_posix() == parent
    ]
    other_paths = [
        path
        for path in sorted(readable)
        if adapter.is_source_path(path)
        and path != target_path
        and path not in sibling_paths
    ]
    for path in sibling_paths + other_paths:
        record = readable[path]
        if len(record.content) > 4000:
            continue
        add_block(path, record.content, "source_context")

    return {
        "blocks": "\n\n".join(blocks),
        "files_shown": files_shown,
        "chars": sum(len(block) for block in blocks),
        "target_shown": any(item["kind"] == "target" for item in files_shown),
    }
