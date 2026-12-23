import hashlib
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from lie.bench import (
    DEFAULT_APEX,
    DEFAULT_MODEL_TIMEOUT,
    PROTECTED_TESTS,
    TASKS,
    TASKS_BY_ID,
    BenchEdit,
    BenchProposal,
    BenchTask,
    CommandResult,
    GateResult,
    VerifyResult,
    apply_edits,
    build_prompt,
    check_protected_tests,
    clip_text,
    format_duration,
    format_failure_for_prompt,
    format_file_block,
    parse_gates,
    parse_task_ids,
    render_run_report,
    run_benchmark,
    verify_repository_frozen,
)
from lie.bench_context import (
    MAX_FILE_BYTES,
    ContextError,
    _route_hits,
    _route_pattern_matches,
    _test_urls,
    failure_highlights,
    format_read_summary,
    read_verified,
    referenced_files,
    repository_inventory,
    safe_relpath,
    select_context,
)
from lie.model import OllamaModel

GOAL = (
    "Delete a gadget from the gadget store: mark the gadget deleted, update the "
    "gadget ledger, audit the deletion, keep the summary honest, and return "
    "not-found for an unknown gadget."
)
PASS_TEST = "backend/tests/test_bench_x.py"


def write_files(root: Path, files: dict[str, str | bytes]) -> None:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")


def _store_source() -> str:
    first_chunk = [
        f'PAD_LINE_{index:03d} = "unrelated filler content padding {index:03d}"\n'
        for index in range(80)
    ]
    second_chunk = [
        "class Store:\n",
        '    """Store gadgets and keep the gadget ledger honest."""\n',
        "    def __init__(self):\n",
        "        self.ledger = {}\n",
        "    def delete_gadget(self, gadget_id: str) -> None:\n",
        '        """Delete a gadget from the store and mark it deleted."""\n',
        "        self.update_ledger(gadget_id)\n",
        '        self.audit("deletion", gadget_id)\n',
        "        self.mark_deleted(gadget_id)\n",
        "    def update_ledger(self, gadget_id: str) -> None:\n",
        '        """Update the gadget ledger summary."""\n',
        '        self.ledger[gadget_id] = "deleted"\n',
        "    def mark_deleted(self, gadget_id: str) -> None:\n",
        '        """Mark a gadget deleted in the store."""\n',
        '        self.ledger[gadget_id] = "deleted"\n',
        "    def audit(self, action: str, gadget_id: str) -> None:\n",
        '        """Audit the deletion of a gadget."""\n',
        "        self.last_audit = (action, gadget_id)\n",
    ] + [
        f'    # gadget store padding row {index:03d} "keep audit honest"\n'
        for index in range(19, 81)
    ]
    third_chunk = ['ZZZ_UNIQUE_FILLER_MARKER = "never_shown"\n'] + [
        f'AFTER_LINE_{index:03d} = "unrelated trailing filler padding {index:03d}"\n'
        for index in range(1, 80)
    ]
    return "".join(first_chunk + second_chunk + third_chunk)


@pytest.fixture
def apexish_repo(tmp_path: Path) -> Path:
    files: dict[str, str] = {
        PASS_TEST: (
            "from apex.api import main\n"
            "\n"
            "def test_delete_gadget(client):\n"
            '    response = client.delete("/api/v1/gadgets/g1")\n'
            "    assert response.status_code == 200\n"
        ),
        "backend/apex/api/main.py": (
            "from apex.api.routers import feature\n"
            "from apex.db.store import Store\n"
            "\n"
            "def create_app():\n"
            "    return feature.router\n"
        ),
        "backend/apex/api/routers/feature.py": (
            "from fastapi import APIRouter\n"
            "from apex.db.store import Store\n"
            "\n"
            'router = APIRouter(prefix="/api/v1/gadgets")\n'
            "\n"
            '@router.delete("/{gadget_id}")\n'
            "def delete_gadget(gadget_id: str):\n"
            "    return Store().delete_gadget(gadget_id)\n"
        ),
        "backend/apex/db/store.py": _store_source(),
        "backend/apex/noise.py": "x = 1\n",
        "backend/tests/test_other.py": "def test_other():\n    pass\n",
        "docs/guide.md": "# Guide\n",
        "backend/apex/__init__.py": "",
        "frontend/src/other.ts": "export const other = 1;\n",
    }
    write_files(tmp_path, files)
    return tmp_path


# ---------------------------------------------------------------------------
# Verified chunked reading and context selection
# ---------------------------------------------------------------------------


def test_read_verified_chunks_hashes_and_report(tmp_path):
    text = "".join(f"line_{index} = {index}\n" for index in range(1, 201))
    (tmp_path / "sample.py").write_text(text)
    record = read_verified(tmp_path, "sample.py", chunk_lines=80)

    assert record.coverage == 1.0
    assert record.lines == 200
    assert record.bytes == len(text.encode("utf-8"))
    assert record.chunks == 3
    assert record.sha256 == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert [chunk.start_line for chunk in record.chunk_records] == [1, 81, 161]
    assert [chunk.line_count for chunk in record.chunk_records] == [80, 80, 40]
    lines = text.splitlines(keepends=True)
    expected = [
        hashlib.sha256("".join(lines[index : index + 80]).encode("utf-8")).hexdigest()
        for index in (0, 80, 160)
    ]
    assert [chunk.sha256 for chunk in record.chunk_records] == expected
    assert sum(chunk.bytes for chunk in record.chunk_records) == record.bytes
    assert record.excerpted is False
    assert record.prompt_text() == text

    report = record.to_report()
    assert report["coverage"] == 1.0
    assert report["excerpted"] is False
    assert report["shown_chunks"] is None
    assert report["shown_ranges"] == [{"start_line": 1, "end_line": 200}]
    assert report["prompt_chars"] == len(text)
    assert report["chunk_hashes"] == expected


def test_excerpted_record_prompt_uses_markers_and_reports_ranges(tmp_path):
    text = "".join(f"line_{index} = {index}\n" for index in range(1, 201))
    (tmp_path / "sample.py").write_text(text)
    record = read_verified(tmp_path, "sample.py", chunk_lines=80)
    excerpt = replace(record, shown_chunks=(1,))

    assert excerpt.excerpted is True
    assert excerpt.coverage == 1.0
    assert excerpt.shown_ranges() == [(81, 160)]
    shown = excerpt.prompt_text()
    assert shown.startswith("----- excerpt: lines 81-160 of 200")
    assert "(markers are not file content)" in shown
    assert "line_81 = 81\n" in shown
    assert "line_1 = 1\n" not in shown
    assert "line_200 = 200\n" not in shown

    report = excerpt.to_report()
    assert report["excerpted"] is True
    assert report["shown_chunks"] == [1]
    assert report["shown_ranges"] == [{"start_line": 81, "end_line": 160}]
    assert report["prompt_chars"] == len(shown)
    assert report["coverage"] == 1.0
    assert report["sha256"] == record.sha256
    assert isinstance(report, dict)


@pytest.mark.parametrize("relative", ["../escape.py", "/abs.py", "a\\b.py", "", "a\nb.py"])
def test_safe_relpath_rejects_unsupported_paths(relative):
    with pytest.raises(ContextError, match="Unsupported path"):
        safe_relpath(relative)


def test_read_verified_rejects_bad_files(tmp_path):
    (tmp_path / "ok.py").write_text("ok = 1\n")
    (tmp_path / "dir").mkdir()
    (tmp_path / "link.py").symlink_to(tmp_path / "ok.py")
    (tmp_path / "big.py").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    (tmp_path / "binary.py").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "latin.py").write_bytes("caf\xe9\n".encode("latin-1"))

    with pytest.raises(ContextError, match="Not a regular file"):
        read_verified(tmp_path, "dir")
    with pytest.raises(ContextError, match="Could not read"):
        read_verified(tmp_path, "link.py")
    with pytest.raises(ContextError, match="exceeds size limit"):
        read_verified(tmp_path, "big.py")
    with pytest.raises(ContextError, match="not valid UTF-8"):
        read_verified(tmp_path, "latin.py")
    with pytest.raises(ContextError, match="Chunk size"):
        read_verified(tmp_path, "ok.py", chunk_lines=5)
    with pytest.raises(ContextError, match="Chunk size"):
        read_verified(tmp_path, "ok.py", chunk_lines=500)


def test_repository_inventory_reports_every_skipped_entry(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    repo = tmp_path / "repo"
    write_files(
        repo,
        {
            "src/app.py": "print(1)\n",
            ".git/config": "[core]\n",
            "node_modules/pkg/index.js": "x\n",
            "src/data/blob.py": "x\n",
            "src/.hidden_dir/x.py": "x\n",
            "src/.hidden.py": "x\n",
            "src/link.py": "placeholder\n",
            "src/pic.png": b"\x89PNG\r\n",
            "src/unknown.xyz": "hello\n",
            "src/embedded_null.py": b"x = 1\x00\n",
            "src/big.py": b"#" * (MAX_FILE_BYTES + 1),
            "src/latin.py": b"\xe9\n",
        },
    )
    (repo / "src" / "link.py").unlink()
    (repo / "src" / "link.py").symlink_to(outside)

    readable, skipped = repository_inventory(repo)
    assert readable == {"src/app.py": "print(1)\n"}
    reasons = {record.path: record.reason for record in skipped}
    assert reasons[".git/"] == "excluded directory"
    assert reasons["node_modules/"] == "excluded directory"
    assert reasons["src/data/"] == "excluded directory"
    assert reasons["src/.hidden_dir/"] == "hidden directory"
    assert reasons["src/.hidden.py"] == "hidden file"
    assert reasons["src/link.py"] == "symlink"
    assert reasons["src/pic.png"] == "binary or unsupported type"
    assert reasons["src/unknown.xyz"] == "unsupported type"
    assert reasons["src/embedded_null.py"] == "binary content"
    assert reasons["src/big.py"] == "exceeds single-file size limit"
    assert reasons["src/latin.py"] == "non UTF-8 text"
    assert set(reasons) == {
        ".git/",
        "node_modules/",
        "src/data/",
        "src/.hidden_dir/",
        "src/.hidden.py",
        "src/link.py",
        "src/pic.png",
        "src/unknown.xyz",
        "src/embedded_null.py",
        "src/big.py",
        "src/latin.py",
    }


def test_referenced_files_resolves_python_and_typescript():
    available = {
        "backend/apex/api/main.py",
        "backend/apex/db/store.py",
        "frontend/src/api/client.ts",
        "frontend/src/utils/queryCsv.ts",
    }
    found, missing = referenced_files(
        "backend/tests/test_x.py",
        "from apex.api import main\n"
        "from apex.db import store\n"
        "from apex.missing import thing\n",
        available,
    )
    assert found == ["backend/apex/api/main.py", "backend/apex/db/store.py"]
    assert missing == ["module apex.missing"]

    found, missing = referenced_files(
        "frontend/src/api/client.test.ts",
        'import { apiGet } from "./client";\n'
        'import nope from "./missing";\n'
        'const entry = "/src/utils/queryCsv.ts";\n'
        'const literal = "frontend/src/api/client.ts";\n',
        available,
    )
    assert "frontend/src/api/client.ts" in found
    assert "frontend/src/utils/queryCsv.ts" in found
    assert missing == ["./missing"]


def test_route_matching_and_test_urls():
    assert _test_urls('client.get("/api/v1/a/b?x=1")') == {"/api/v1/a/b"}
    assert _test_urls('f"/api/v1/a/{item_id}/ack"') == {"/api/v1/a/"}
    assert _route_pattern_matches("/api/v1/a/{id}", "/api/v1/a/123")
    assert not _route_pattern_matches("/api/v1/a/{id}", "/api/v1/a/123/ack")
    files = {
        "backend/apex/routers/things.py": (
            'router = APIRouter(prefix="/api/v1/things")\n'
            '@router.delete("/{thing_id}")\n'
            "def remove():\n"
            "    pass\n"
        ),
        "backend/apex/routers/other.py": "router = APIRouter()\n",
        "backend/tests/test_things.py": 'client.delete("/api/v1/things/1")\n',
    }
    hits = _route_hits(files, {"/api/v1/things/1"})
    assert hits == {"backend/apex/routers/things.py": {"/api/v1/things/1"}}


def test_select_context_reads_references_routes_and_excerpts(apexish_repo):
    result = select_context(
        apexish_repo,
        goal=GOAL,
        pass_test=PASS_TEST,
        max_chars=42_000,
    )
    paths = [record.path for record in result.records]
    assert paths[0] == PASS_TEST
    assert "backend/apex/api/main.py" in paths
    assert "backend/apex/api/routers/feature.py" in paths
    assert "backend/apex/db/store.py" in paths
    assert "backend/apex/noise.py" not in paths
    assert "frontend/src/other.ts" not in paths
    assert "backend/tests/test_other.py" not in paths
    assert all(record.coverage == 1.0 for record in result.records)

    store = next(
        record for record in result.records if record.path == "backend/apex/db/store.py"
    )
    assert store.excerpted is True
    assert store.bytes > 6_000
    assert store.chunks > 1
    shown_lines = store.prompt_text()
    assert "----- excerpt: lines " in shown_lines
    assert "(markers are not file content)" in shown_lines
    assert "delete_gadget" in shown_lines
    assert "ZZZ_UNIQUE_FILLER_MARKER" not in shown_lines
    assert 1 in store.shown_chunks
    assert 2 not in store.shown_chunks

    report = result.to_report()
    assert report["coverage_verified"] is True
    assert report["prompt_total_chars"] == sum(
        len(record.prompt_text()) for record in result.records
    )
    assert report["prompt_total_chars"] == result.total_prompt_chars
    assert report["read_total_bytes"] == sum(record.bytes for record in result.records)
    assert report["read_total_chunks"] == sum(record.chunks for record in result.records)

    by_path = {item["path"]: item for item in report["read"]}
    assert by_path[PASS_TEST]["shown_ranges"] == [
        {"start_line": 1, "end_line": len((apexish_repo / PASS_TEST).read_text().splitlines())}
    ]
    assert by_path["backend/apex/db/store.py"]["excerpted"] is True
    assert by_path["backend/apex/db/store.py"]["shown_ranges"]
    assert by_path["backend/apex/db/store.py"]["prompt_chars"] == len(shown_lines)

    skipped = {item["path"]: item["reason"] for item in report["skipped"]}
    assert skipped["backend/apex/noise.py"] == "not relevant to task"
    assert skipped["backend/tests/test_other.py"] == "other test file"
    assert skipped["docs/guide.md"] == "outside task source scope"
    assert skipped["backend/apex/__init__.py"] == "package init filler"
    assert report["skipped_counts"]["other test file"] == 1
    assert any("shown=excerpt lines" in line for line in report["summary"])
    assert any(
        line.startswith("  SKIPPED 1 (other test file)") for line in report["summary"]
    )
    assert format_read_summary(report) == "\n".join(report["summary"])


def test_select_context_frontend_resolves_relative_imports(tmp_path):
    pass_test = "frontend/src/api/client.benchmark.test.ts"
    write_files(
        tmp_path,
        {
            pass_test: (
                'import { apiGet, getLiveWsUrl } from "./client";\n'
                "export function check() {\n"
                '  return [apiGet("/research/findings"), getLiveWsUrl()];\n'
                "}\n"
            ),
            "frontend/src/api/client.ts": (
                "const API_URL = import.meta.env.VITE_API_URL;\n"
                "export function apiGet(path: string) {\n"
                "  return fetch(`${API_URL}${path}`);\n"
                "}\n"
                "export function getLiveWsUrl() {\n"
                "  return `${API_URL.replace(/^http/, 'ws')}/live/ws`;\n"
                "}\n"
            ),
            "frontend/src/other.ts": "export const other = 1;\n",
            "backend/apex/noise.py": "x = 1\n",
        },
    )
    goal = "Normalize a trailing slash in VITE_API_URL for apiGet and getLiveWsUrl."
    result = select_context(
        tmp_path,
        goal=goal,
        pass_test=pass_test,
        max_chars=42_000,
    )
    assert [record.path for record in result.records] == [
        pass_test,
        "frontend/src/api/client.ts",
    ]
    skipped = {record.path: record.reason for record in result.skipped}
    assert skipped["frontend/src/other.ts"] == "not relevant to task"
    assert skipped["backend/apex/noise.py"] == "not relevant to task"


def test_select_context_budget_skip_and_validation(tmp_path):
    pass_test = "backend/tests/test_bench_budget.py"
    write_files(
        tmp_path,
        {
            pass_test: "from apex.api import main\n",
            "backend/apex/api/main.py": 'VALUE = "0123456789"\n' * 500,
        },
    )
    with pytest.raises(ContextError, match="Context budget is too small"):
        select_context(tmp_path, goal=GOAL, pass_test=pass_test, max_chars=7_999)
    with pytest.raises(ContextError, match="Pass test is missing"):
        select_context(
            tmp_path, goal=GOAL, pass_test="backend/tests/missing.py", max_chars=8_100
        )

    result = select_context(tmp_path, goal=GOAL, pass_test=pass_test, max_chars=8_100)
    assert [record.path for record in result.records] == [pass_test]
    skipped = {record.path: record.reason for record in result.skipped}
    assert skipped["backend/apex/api/main.py"] == "context budget"


def test_failure_highlights_extracts_error_lines():
    text = (
        "noisy header line\n"
        "FAILED tests/test_x.py::test_delete\n"
        "assert 2 == 3\n"
        "some ordinary source line\n"
        "ValueError: unknown gadget\n"
        "unrelated footer\n"
    )
    highlights = failure_highlights(text)
    assert "FAILED tests/test_x.py::test_delete" in highlights
    assert "assert 2 == 3" in highlights
    assert "ValueError: unknown gadget" in highlights
    assert "some ordinary source line" not in highlights


def test_format_failure_for_prompt_preserves_short_and_condenses_long():
    short = "Edit application failed: matched 0 times"
    assert format_failure_for_prompt(short) == short

    long_failure = (
        "\n".join(["ordinary noise line without keywords"] * 400)
        + "\nAssertionError: assert 2 == 3\n"
        + "\n".join(["more trailing noise"] * 600)
    )
    formatted = format_failure_for_prompt(long_failure)
    assert len(long_failure) > 20_000
    assert "AssertionError: assert 2 == 3" in formatted
    assert "Key failure lines:" in formatted
    assert "Raw output excerpt (head/tail):" in formatted
    assert "truncated" in formatted
    assert len(formatted) <= 6_400


def test_format_file_block_marks_excerpts():
    plain = format_file_block("a.py", "x = 1\n", "abcdef0123456789")
    assert plain.startswith("===== FILE: a.py, sha256 abcdef012345 =====\n")
    assert plain.endswith("===== END FILE: a.py =====\n")
    assert "EXCERPT" not in plain

    excerpt = format_file_block(
        "big.py", "----- excerpt: lines 1-80 of 200 -----\nx = 1\n", "deadbeef", excerpted=True, lines=200
    )
    assert "EXCERPT of a verified full file (200 lines, full coverage verified)" in excerpt
    assert excerpt.endswith("===== END FILE: big.py =====\n")


def test_build_prompt_uses_excerpts_history_and_failure(apexish_repo):
    task = BenchTask(
        id="X1",
        kind="backend",
        title="Delete gadget",
        slug="delete-gadget",
        goal=GOAL,
        pass_test=PASS_TEST,
    )
    context = select_context(
        apexish_repo, goal=GOAL, pass_test=PASS_TEST, max_chars=42_000
    )
    prompt = build_prompt(
        task,
        context,
        failure_text="AssertionError: expected 200",
        history=["Attempt 1: edit rejected"],
    )
    assert GOAL in prompt
    assert "PREVIOUS ATTEMPTS:\nAttempt 1: edit rejected" in prompt
    assert "AssertionError: expected 200" in prompt
    assert "===== FILE: backend/tests/test_bench_x.py" in prompt
    assert "EXCERPT of a verified full file" in prompt
    assert "----- excerpt: lines " in prompt
    assert "ZZZ_UNIQUE_FILLER_MARKER" not in prompt
    assert "===== END FILE: backend/apex/db/store.py =====" in prompt
    assert "OUTPUT FORMAT:" in prompt
    assert '"action": "replace"' in prompt
    assert "New code or blocks that are not present yet cannot be `replace`d" in prompt
    assert "never use replace for new blocks that do not exist yet" in prompt
    assert "do not repeat a rejected edit" in prompt


# ---------------------------------------------------------------------------
# Edit application
# ---------------------------------------------------------------------------


def test_apply_edits_replace_create_append_overwrite(tmp_path):
    write_files(tmp_path, {"backend/apex/app.py": "def add(a, b):\n    return a - b\n"})
    edits = [
        BenchEdit(
            path="backend/apex/app.py",
            action="replace",
            old="return a - b",
            new="return a + b",
        ),
        BenchEdit(
            path="backend/apex/new.py",
            action="create",
            old="",
            new="VALUE = 1\n",
        ),
        BenchEdit(
            path="backend/apex/log.py",
            action="create",
            old="",
            new="LOG = []\n",
        ),
        BenchEdit(
            path="backend/apex/log.py",
            action="append",
            old="",
            new="LOG.append(1)\n",
        ),
        BenchEdit(
            path="frontend/src/utils/queryCsv.ts",
            action="create",
            old="",
            new="placeholder\n",
        ),
        BenchEdit(
            path="frontend/src/utils/queryCsv.ts",
            action="overwrite",
            old="",
            new="export function queryResultToCsv() { return ''; }\n",
        ),
    ]
    changed = apply_edits(tmp_path, edits)
    assert changed == [
        "backend/apex/app.py",
        "backend/apex/new.py",
        "backend/apex/log.py",
        "frontend/src/utils/queryCsv.ts",
    ]
    assert (tmp_path / "backend/apex/app.py").read_text() == (
        "def add(a, b):\n    return a + b\n"
    )
    assert (tmp_path / "backend/apex/new.py").read_text() == "VALUE = 1\n"
    assert (tmp_path / "backend/apex/log.py").read_text() == "LOG = []\nLOG.append(1)\n"
    assert (tmp_path / "frontend/src/utils/queryCsv.ts").read_text() == (
        "export function queryResultToCsv() { return ''; }\n"
    )


def test_apply_edits_sequential_on_same_file_and_newline_fallback(tmp_path):
    write_files(tmp_path, {"backend/apex/app.py": "value = 1\nother = 2\n"})
    changed = apply_edits(
        tmp_path,
        [
            BenchEdit(
                path="backend/apex/app.py",
                action="replace",
                old="value = 1\n",
                new="value = 2\n",
            ),
            BenchEdit(
                path="backend/apex/app.py",
                action="replace",
                old="value = 2\n",
                new="value = 3\n",
            ),
            BenchEdit(
                path="backend/apex/app.py",
                action="replace",
                old="other = 2\n\n",
                new="other = 4\n",
            ),
        ],
    )
    assert changed == ["backend/apex/app.py"]
    assert (tmp_path / "backend/apex/app.py").read_text() == (
        "value = 3\nother = 4\n\n"
    )


def test_apply_edits_whitespace_tolerant_unique_anchor_and_reindent(tmp_path):
    write_files(
        tmp_path,
        {
            "backend/apex/app.py": (
                "class Request(BaseModel):\n"
                '    dataset: str = Field(default="encounters")\n'
                "\n"
                "def choose(ready):\n"
                "    if ready:\n"
                "        return 1\n"
                "    return 0\n"
            )
        },
    )
    changed = apply_edits(
        tmp_path,
        [
            BenchEdit(
                path="backend/apex/app.py",
                action="replace",
                old='        dataset: str = Field(default="encounters")',
                new='        dataset: str = Field(default="incidents")',
            ),
            BenchEdit(
                path="backend/apex/app.py",
                action="replace",
                old="        if ready:\n            return 1\n",
                new="        if ready:\n            return 2\n",
            ),
        ],
    )
    assert changed == ["backend/apex/app.py"]
    assert (tmp_path / "backend/apex/app.py").read_text() == (
        "class Request(BaseModel):\n"
        '    dataset: str = Field(default="incidents")\n'
        "\n"
        "def choose(ready):\n"
        "    if ready:\n"
        "        return 2\n"
        "    return 0\n"
    )


def test_apply_edits_whitespace_tolerant_requires_unique_match(tmp_path):
    write_files(
        tmp_path,
        {
            "backend/apex/dup.py": (
                "def a():\n    value = 1\n\ndef b():\n    value = 1\n"
            ),
            "backend/apex/one.py": "def a():\n    value = 1\n",
        },
    )
    with pytest.raises(ValueError, match="matched old text 2 times"):
        apply_edits(
            tmp_path,
            [
                BenchEdit(
                    path="backend/apex/dup.py",
                    action="replace",
                    old="        value = 1",
                    new="        value = 2",
                )
            ],
        )
    with pytest.raises(ValueError, match="matched old text 0 times"):
        apply_edits(
            tmp_path,
            [
                BenchEdit(
                    path="backend/apex/one.py",
                    action="replace",
                    old="        value = 2",
                    new="        value = 3",
                )
            ],
        )
    with pytest.raises(ValueError, match="replace produced no change"):
        apply_edits(
            tmp_path,
            [
                BenchEdit(
                    path="backend/apex/one.py",
                    action="replace",
                    old="        value = 1",
                    new="        value = 1",
                )
            ],
        )


def test_apply_edits_is_atomic(tmp_path):
    write_files(tmp_path, {"backend/apex/app.py": "alpha = 1\n"})
    with pytest.raises(ValueError, match="matched old text 0 times"):
        apply_edits(
            tmp_path,
            [
                BenchEdit(
                    path="backend/apex/new.py",
                    action="create",
                    old="",
                    new="CREATED = True\n",
                ),
                BenchEdit(
                    path="backend/apex/app.py",
                    action="replace",
                    old="alpha = 1\n",
                    new="alpha = 2\n",
                ),
                BenchEdit(
                    path="backend/apex/app.py",
                    action="replace",
                    old="missing",
                    new="x",
                ),
            ],
        )
    assert (tmp_path / "backend/apex/app.py").read_text() == "alpha = 1\n"
    assert not (tmp_path / "backend/apex/new.py").exists()


@pytest.mark.parametrize(
    "path",
    [
        "backend/tests/test_bench_b1_query_summary.py",
        "backend/tests/test_new.py",
        "frontend/src/api/client.benchmark.test.ts",
        "backend/apex/.hidden.py",
        "backend/apex/data/store.json",
        "backend/apex/node_modules/pkg/index.js",
        "../escape.py",
        "/absolute.py",
    ],
)
def test_apply_edits_rejects_protected_paths(tmp_path, path):
    with pytest.raises(ValueError):
        apply_edits(
            tmp_path,
            [BenchEdit(path=path, action="create", old="", new="x = 1\n")],
        )


def test_apply_edits_validation_errors(tmp_path):
    write_files(
        tmp_path,
        {
            "backend/apex/dup.py": "foo foo\n",
            "backend/apex/same.py": "value = 1\n",
        },
    )
    cases = [
        ([], "Expected one to twelve edits"),
        (
            [
                BenchEdit(
                    path="scripts/tool.py", action="create", old="", new="x = 1\n"
                )
            ],
            "outside backend/apex/ or frontend/src/",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/same.py",
                    action="create",
                    old="",
                    new="x = 1\n",
                )
            ],
            "create target already exists",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/dup.py",
                    action="replace",
                    old="foo",
                    new="bar",
                )
            ],
            "matched old text 2 times",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/same.py",
                    action="replace",
                    old="value = 1",
                    new="value = 1",
                )
            ],
            "replace produced no change",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/same.py",
                    action="replace",
                    old="",
                    new="x",
                )
            ],
            "replace requires non-empty old text",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/missing.py",
                    action="append",
                    old="",
                    new="x",
                )
            ],
            "append target does not exist",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/missing.py",
                    action="overwrite",
                    old="",
                    new="x",
                )
            ],
            "overwrite target does not exist",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/same.py",
                    action="overwrite",
                    old="",
                    new="x" * (MAX_FILE_BYTES + 1),
                )
            ],
            "resulting file exceeds size limit",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/fresh.py",
                    action="create",
                    old="unexpected",
                    new="x = 1\n",
                )
            ],
            "create must have an empty old field",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/fresh.py",
                    action="replace",
                    old="x",
                    new="y",
                )
            ],
            "replace target does not exist",
        ),
        (
            [
                BenchEdit(
                    path="backend/apex/same.py",
                    action="delete",
                    old="",
                    new="",
                )
            ],
            "unsupported action",
        ),
    ]
    for edits, message in cases:
        with pytest.raises(ValueError, match=message):
            apply_edits(tmp_path, edits)
    assert (tmp_path / "backend/apex/dup.py").read_text() == "foo foo\n"
    assert not (tmp_path / "backend/apex/fresh.py").exists()


def test_proposal_schema_is_strict():
    valid = BenchProposal.model_validate(
        {
            "plan": "fix it",
            "edits": [
                {
                    "path": "backend/apex/app.py",
                    "action": "replace",
                    "old": "a",
                    "new": "b",
                }
            ],
        }
    )
    assert valid.plan == "fix it"
    with pytest.raises(ValidationError):
        BenchProposal.model_validate({"plan": "p", "edits": []})
    with pytest.raises(ValidationError):
        BenchProposal.model_validate(
            {
                "plan": "p",
                "edits": [
                    {
                        "path": "a",
                        "action": "replace",
                        "old": "x",
                        "new": "y",
                        "extra": 1,
                    }
                ],
            }
        )
    with pytest.raises(ValidationError):
        BenchProposal.model_validate({"plan": "p", "edits": []} | {"unexpected": True})


# ---------------------------------------------------------------------------
# Gates, verification results, task metadata and reports
# ---------------------------------------------------------------------------


def test_parse_gates_ignores_mismatched_markers():
    output = (
        "noise\n"
        "===== GATE: pass-test =====\n"
        "FAILED tests/test_x.py::test_x\n"
        "AssertionError\n"
        "===== EXIT: pass-test 1 =====\n"
        "===== GATE: backend-existing =====\n"
        "28 passed\n"
        "===== EXIT: backend-existing 0 =====\n"
        "===== GATE: bogus =====\n"
        "body\n"
        "===== EXIT: other 3 =====\n"
    )
    gates = parse_gates(output)
    assert set(gates) == {"pass-test", "backend-existing"}
    assert gates["pass-test"].returncode == 1
    assert "FAILED tests/test_x.py::test_x" in gates["pass-test"].output
    assert gates["pass-test"].output.endswith("AssertionError\n")
    assert gates["backend-existing"].returncode == 0
    assert gates["backend-existing"].output == "28 passed\n"


def _verify_result(codes: dict[str, int | None], command_code: int = 1, output: str = "raw"):
    gates = {
        name: GateResult(name, code, f"{name} output\n")
        for name, code in codes.items()
        if code is not None
    }
    return VerifyResult(
        CommandResult(command_code, output, 1.5, timed_out=False), gates
    )


def test_verify_result_pass_fail_and_failure_text():
    passing = _verify_result(
        {
            "pass-test": 0,
            "backend-existing": 0,
            "frontend-existing": 0,
            "frontend-build": 0,
        },
        command_code=0,
    )
    assert passing.passed is True
    assert passing.codes() == {
        "pass-test": 0,
        "backend-existing": 0,
        "frontend-existing": 0,
        "frontend-build": 0,
    }

    failing = _verify_result(
        {
            "pass-test": 1,
            "backend-existing": 0,
            "frontend-existing": 0,
            "frontend-build": 0,
        },
        command_code=1,
    )
    assert failing.passed is False
    failure = failing.failure_text()
    assert "pass-test failed (exit 1)" in failure
    assert "pass-test output" in failure
    assert "backend-existing failed" not in failure

    missing = _verify_result({"pass-test": 1}, command_code=1)
    assert missing.passed is False
    assert "no gate result" in missing.failure_text()

    timed_out = VerifyResult(
        CommandResult(0, "raw", 1.0, timed_out=True),
        passing.gates,
    )
    assert timed_out.passed is False
    assert "timed_out=True" in timed_out.failure_text()


def test_clip_text_and_format_duration():
    assert clip_text("short", 200) == "short"
    long = "a" * 1000
    clipped = clip_text(long, 200)
    assert "truncated" in clipped
    assert len(clipped) <= 260
    assert format_duration(None) == "—"
    assert format_duration(0) == "0m 00s"
    assert format_duration(125.4) == "2m 05s"


def test_default_model_timeout_is_accepted_by_ollama_client():
    client = OllamaModel("qwen3:8b", timeout=DEFAULT_MODEL_TIMEOUT)
    assert client.timeout == DEFAULT_MODEL_TIMEOUT


def test_task_table_and_protected_tests_are_consistent():
    assert len(TASKS) == 10
    assert len({task.id for task in TASKS}) == 10
    assert {task.pass_test for task in TASKS} == set(PROTECTED_TESTS)
    assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in PROTECTED_TESTS.values())
    assert TASKS_BY_ID["B1"].verify_target == "test_bench_b1_query_summary.py"
    assert (
        TASKS_BY_ID["B3"].verify_target
        == "src/api/client.benchmark.test.ts"
    )

    doc = (Path(__file__).resolve().parents[1] / "BENCHMARK.md").read_text(
        encoding="utf-8"
    )
    start = doc.index("### Bug fixes")
    end = doc.index("### Pass-test and freeze plan")
    digest = hashlib.sha256(doc[start:end].encode("utf-8")).hexdigest()
    assert digest == "eb7d84941117db987a24f847dda73525680f3cecb7c789a230c3040d20ae5243"


def test_parse_task_ids_and_run_id_validation(tmp_path):
    assert [task.id for task in parse_task_ids("all")] == [task.id for task in TASKS]
    assert [task.id for task in parse_task_ids(" b1, F3 ")] == ["B1", "F3"]
    with pytest.raises(ValueError, match="Unknown task IDs"):
        parse_task_ids("B1,ZZ")
    with pytest.raises(ValueError, match="No tasks selected"):
        parse_task_ids(" , ")

    engine = SimpleNamespace(
        state=tmp_path,
        model_name="test-model",
        num_ctx=2048,
        context_chars=42_000,
        attempts=1,
        repo=tmp_path,
        sandbox=SimpleNamespace(image="test-image"),
    )
    with pytest.raises(ValueError, match="run_id"):
        run_benchmark(engine, run_id="x")
    (tmp_path / "runs" / "run1").mkdir(parents=True)
    with pytest.raises(FileExistsError):
        run_benchmark(engine, run_id="run1")


def test_check_protected_tests_and_optional_apex_repo(tmp_path):
    with pytest.raises(ValueError, match="Frozen pass test is missing"):
        check_protected_tests(tmp_path)
    if not (DEFAULT_APEX / ".git").exists():
        pytest.skip("local Apex checkout is not present")
    verify_repository_frozen(DEFAULT_APEX)


def test_render_run_report_includes_evidence(apexish_repo):
    context = select_context(
        apexish_repo, goal=GOAL, pass_test=PASS_TEST, max_chars=42_000
    )
    read_report = context.to_report()
    run_summary = {
        "run_id": "unitrun",
        "started_at": "2026-12-23T00:00:00+00:00",
        "finished_at": "2026-12-23T00:01:00+00:00",
        "model": "qwen3:8b",
        "num_ctx": 20480,
        "image": "lie-apex-test:phase2-frozen",
        "attempts": 5,
        "passed_count": 1,
        "task_count": 1,
        "elapsed_seconds": 60.0,
    }
    attempt = {
        "attempt": 1,
        "outcome": "passed",
        "gates": {
            "pass-test": 0,
            "backend-existing": 0,
            "frontend-existing": 0,
            "frontend-build": 0,
        },
        "model_elapsed_seconds": 12.0,
        "verification_elapsed_seconds": 8.0,
        "usage": {
            "prompt_eval_count": 100,
            "eval_count": 20,
            "prompt_chars": 400,
            "response_chars": 80,
        },
        "plan": "add delete_gadget to store",
        "prompt_file": "/tmp/attempt-1-prompt.txt",
        "diff_file": "/tmp/attempt-1.patch",
        "output_file": "/tmp/attempt-1-output.txt",
    }
    task_summary = {
        "id": "T1",
        "title": "Delete gadget",
        "kind": "backend",
        "goal": GOAL,
        "branch": "benchmark/unitrun/delete-gadget",
        "worktree": "/tmp/worktree",
        "model": "qwen3:8b",
        "status": "passed",
        "passed": True,
        "commit": "abcdef1234567890abcdef1234567890abcdef12",
        "attempts": [attempt],
        "elapsed_seconds": 60.0,
        "baseline": {
            "gates": {
                "pass-test": 1,
                "backend-existing": 0,
                "frontend-existing": 0,
                "frontend-build": 0,
            }
        },
        "read_reports": [read_report],
        "committed_diff": "diff --git a/x b/x\n+fixed\n",
        "final_diff": "",
        "final_output": "verification output line\n",
    }
    rendered = render_run_report(run_summary, [task_summary])
    assert "Tasks passed: 1/1" in rendered
    assert "| T1 | backend | PASS | 1 | 1m 00s | 100/20 | `qwen3:8b` | `abcdef1234` |" in rendered
    assert "READ backend/tests/test_bench_x.py" in rendered
    assert "shown=excerpt lines" in rendered
    assert "Attempt 1: outcome=passed" in rendered
    assert "prompt_file: `/tmp/attempt-1-prompt.txt`" in rendered
    assert "+fixed" in rendered
    assert "verification output line" in rendered


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError])
def test_run_checkpoint_tracks_active_task_and_preserves_partial_results(tmp_path, failure):
    import json

    path = tmp_path / "runs" / "interrupted" / "run.json"
    observed = []

    def execute(task, run_id, run_dir, **options):
        checkpoint = json.loads(path.read_text())
        observed.append(checkpoint)
        assert checkpoint["state"] == "running"
        assert checkpoint["active_task"] == task.id
        assert checkpoint["finished_at"] is None
        if task.id == "B2":
            raise failure("interrupted during B2")
        return {
            "id": task.id, "title": task.title, "goal": task.goal, "kind": task.kind,
            "model": "test-model", "branch": "fixture", "worktree": str(tmp_path),
            "status": "failed", "passed": False, "attempts": [], "commit": None,
            "elapsed_seconds": 0, "read_reports": [],
        }

    engine = SimpleNamespace(
        state=tmp_path, model_name="test-model", num_ctx=2048,
        context_chars=42000, attempts=1, repo=tmp_path,
        sandbox=SimpleNamespace(image="test-image"), run_task=execute,
        _write_json=lambda target, payload: target.write_text(json.dumps(payload)),
    )
    with pytest.raises(failure):
        run_benchmark(engine, run_id="interrupted", task_ids="B1,B2")
    result = json.loads(path.read_text())
    assert result["state"] == ("interrupted" if failure is KeyboardInterrupt else "failed")
    assert result["tasks"] == ["B1"]
    assert result["active_task"] == "B2"
    assert result["finished_at"] is None
    assert result["stopped_at"]
    assert len(result["results"]) == 1
    assert len(observed) == 2


def test_completed_benchmark_has_terminal_timestamp(tmp_path):
    import json

    engine = SimpleNamespace(
        state=tmp_path, model_name="test-model", num_ctx=2048,
        context_chars=42000, attempts=1, repo=tmp_path,
        sandbox=SimpleNamespace(image="test-image"),
        _write_json=lambda target, payload: target.write_text(json.dumps(payload)),
    )
    task = TASKS_BY_ID["B1"]
    engine.run_task = lambda *args, **kwargs: {
        "id": task.id, "title": task.title, "goal": task.goal, "kind": task.kind,
        "model": "test-model", "branch": "fixture", "worktree": str(tmp_path),
        "status": "failed", "passed": False, "attempts": [], "commit": None,
        "elapsed_seconds": 0, "read_reports": [],
    }
    result = run_benchmark(engine, run_id="completed", task_ids="B1")
    assert result["state"] == "complete"
    assert result["finished_at"]
    assert result["active_task"] is None
    assert result["passed_count"] == 0


def test_checkpoint_write_failure_preserves_last_complete_json(tmp_path, monkeypatch):
    import json

    from lie import bench

    path = tmp_path / "run.json"
    bench.BenchmarkEngine._write_json(path, {"state": "running"})

    def fail_replace(source, destination):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(bench.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        bench.BenchmarkEngine._write_json(path, {"state": "complete"})
    assert json.loads(path.read_text()) == {"state": "running"}
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "path",
    [
        "pytest.ini",
        "frontend/package.json",
        "frontend/vite.config.ts",
        "frontend/tsconfig.json",
    ],
)
def test_apply_edits_rejects_config_files_for_all_actions(tmp_path, path):
    write_files(tmp_path, {path: "original = 1\n"})
    for action, old, new in [
        ("replace", "original = 1\n", "tampered = 2\n"),
        ("append", "", "extra = 3\n"),
        ("overwrite", "", "tampered = 2\n"),
    ]:
        with pytest.raises(ValueError, match="outside backend/apex/ or frontend/src/"):
            apply_edits(
                tmp_path,
                [BenchEdit(path=path, action=action, old=old, new=new)],
            )
    assert (tmp_path / path).read_text() == "original = 1\n"


def test_apply_edits_restores_partially_written_file_on_oserror(tmp_path, monkeypatch):
    import os

    from lie import bench

    write_files(
        tmp_path,
        {
            "backend/apex/one.py": "alpha = 1\n",
            "backend/apex/two.py": "beta = 1\n",
        },
    )
    real_fdopen = os.fdopen
    failed_once = False

    class PartialStream:
        def __init__(self, stream):
            self._stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._stream.__exit__(*args)

        def write(self, data):
            nonlocal failed_once
            if not failed_once and data == b"beta = 2\n":
                failed_once = True
                self._stream.write(data[:3])
                self._stream.flush()
                raise OSError("disk full mid-write")
            return self._stream.write(data)

    def fake_fdopen(fd, mode="r", *args, **kwargs):
        return PartialStream(real_fdopen(fd, mode, *args, **kwargs))

    monkeypatch.setattr(bench.os, "fdopen", fake_fdopen)
    with pytest.raises(OSError, match="disk full mid-write"):
        apply_edits(
            tmp_path,
            [
                BenchEdit(path="backend/apex/one.py", action="overwrite", old="", new="alpha = 2\n"),
                BenchEdit(path="backend/apex/two.py", action="overwrite", old="", new="beta = 2\n"),
            ],
        )
    assert failed_once
    assert (tmp_path / "backend/apex/one.py").read_text() == "alpha = 1\n"
    assert (tmp_path / "backend/apex/two.py").read_text() == "beta = 1\n"


def test_apex_sandbox_rejects_flag_like_image_names():
    from lie.bench import ApexSandbox

    for bad in ("--network=host", "-it", "bad image", "repo/../tag", ""):
        with pytest.raises(ValueError, match="Unsupported Docker image name"):
            ApexSandbox(image=bad)


def test_whitespace_tolerant_replace_matches_eof_without_newline():
    from lie.bench import _whitespace_tolerant_replace

    replaced, count = _whitespace_tolerant_replace(
        "def f():\n    return 1",
        "    return 1\n",
        "    return 2\n",
    )
    assert count == 1
    assert replaced == "def f():\n    return 2\n"


def test_run_task_rejects_timed_out_baseline(tmp_path, monkeypatch):
    from lie import bench
    from lie.bench import BenchmarkEngine, CommandResult, VerifyResult

    task = TASKS_BY_ID["B1"]
    repo = tmp_path / "repo"
    repo.mkdir()
    worktrees = tmp_path / "wt"
    monkeypatch.setattr(bench, "create_worktree", lambda *args, **kwargs: None)
    monkeypatch.setattr(bench, "reset_worktree", lambda *args, **kwargs: None)
    sandbox = SimpleNamespace(
        image="lie-apex-test:phase2-frozen",
        verify=lambda *args, **kwargs: VerifyResult(
            CommandResult(returncode=124, output="timed out", elapsed_seconds=1.0, timed_out=True),
            {
                "pass-test": bench.GateResult("pass-test", 1, "failed"),
                "backend-existing": bench.GateResult("backend-existing", 0, "ok"),
                "frontend-existing": bench.GateResult("frontend-existing", 0, "ok"),
                "frontend-build": bench.GateResult("frontend-build", 0, "ok"),
            },
        ),
    )
    monkeypatch.setattr(bench, "verify_repository_frozen", lambda *args, **kwargs: None)
    engine = BenchmarkEngine(
        repo,
        state_dir=tmp_path / "state",
        worktrees=worktrees,
        model_name="test-model",
    )
    engine.sandbox = sandbox
    with pytest.raises(RuntimeError, match="expected exit status 1"):
        engine.run_task(task, "r1", tmp_path / "run", verify_only=True)


def test_apex_sandbox_cleanup_passes_config_and_runs_before_tempdir_exit(tmp_path, monkeypatch):
    from lie import bench

    monkeypatch.setattr(bench, "docker_host", lambda: "unix:///tmp/fake.sock")
    seen_rm: list[list[str]] = []

    class FakeStdout:
        def __init__(self):
            self.closed = False

        def fileno(self):
            return 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

    class FakeProcess:
        def __init__(self, cmd, **kwargs):
            self.stdout = FakeStdout()
            self._polled = None

        def poll(self):
            return self._polled

        def kill(self):
            self._polled = -9

        def wait(self, timeout=None):
            self._polled = -9
            return -9

    class FakeSelector:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def register(self, *args):
            pass

        def select(self, timeout):
            return []

    def fake_run(cmd, **kwargs):
        if "rm" in cmd:
            seen_rm.append(list(cmd))
            config_idx = cmd.index("--config") + 1
            assert Path(cmd[config_idx]).is_dir()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(bench.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(bench.subprocess, "run", fake_run)
    monkeypatch.setattr(bench.selectors, "DefaultSelector", FakeSelector)
    with pytest.raises(bench.SandboxError, match="timed out"):
        bench.ApexSandbox()._run(tmp_path, ["verify", "backend", "test_x.py"], 1.0)
    assert len(seen_rm) == 1
    assert "--config" in seen_rm[0]


def test_apply_edits_rejects_parent_symlink_and_case_bypass(tmp_path):
    from lie import bench
    from lie.bench_context import is_test_path

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("original\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / "backend" / "apex").mkdir(parents=True)
    (repo / "backend" / "apex" / "linkdir").symlink_to(outside)

    with pytest.raises(ValueError, match="Symlink path is forbidden"):
        apply_edits(
            repo,
            [BenchEdit(path="backend/apex/linkdir/secret.py", action="overwrite", old="", new="bad\n")],
        )
    assert (outside / "secret.py").read_text(encoding="utf-8") == "original\n"

    # Case-insensitive blocked_dirs and test dirs
    with pytest.raises(ValueError, match="forbidden"):
        apply_edits(
            repo,
            [BenchEdit(path="backend/apex/Data/store.py", action="create", old="", new="x = 1\n")],
        )
    assert is_test_path("backend/apex/Tests/check.py") is True
    assert is_test_path("frontend/src/App.TEST.TS") is True

    # Trailing spaces at EOF
    replaced, count = bench._whitespace_tolerant_replace("x = 1   ", "x = 1\n", "x = 2\n")
    assert (replaced, count) == ("x = 2\n", 1)

    # Non-finite timeout rejected
    for bad_timeout in (float("inf"), float("nan"), 0.0, -1.0):
        with pytest.raises(ValueError, match="positive finite"):
            bench.ApexSandbox(verify_timeout=bad_timeout)


def test_commit_worktree_blocks_rename_from_outside_allowlist(tmp_path, monkeypatch):
    import subprocess

    from lie import bench

    repo = tmp_path / "repo"
    (repo / "backend" / "apex").mkdir(parents=True)
    (repo / "backend" / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (repo / "backend" / "apex" / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    # Move file from outside allowlist into backend/apex/
    (repo / "backend" / "requirements.txt").rename(repo / "backend" / "apex" / "requirements.txt")
    monkeypatch.setattr(bench, "check_protected_tests", lambda *args: None)
    with pytest.raises(ValueError, match="outside backend/apex/ or frontend/src/"):
        bench.commit_worktree(repo, "bad rename")


def test_duplicate_proposal_preserves_previous_failure_details(tmp_path, monkeypatch):
    from lie import bench
    from lie.bench import BenchmarkEngine, BenchProposal, CommandResult, VerifyResult

    task = TASKS_BY_ID["B1"]
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(bench, "verify_repository_frozen", lambda *args, **kwargs: None)
    monkeypatch.setattr(bench, "create_worktree", lambda *args, **kwargs: None)
    monkeypatch.setattr(bench, "reset_worktree", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        bench,
        "select_context",
        lambda *args, **kwargs: SimpleNamespace(
            to_report=lambda: {
                "read": [],
                "read_total_bytes": 0,
                "read_total_chunks": 0,
                "coverage_verified": True,
                "skipped_counts": {},
            }
        ),
    )
    seen_failures: list[str] = []

    def fake_build_prompt(task, context, *, failure_text, history):
        seen_failures.append(failure_text)
        return "prompt"

    monkeypatch.setattr(bench, "build_prompt", fake_build_prompt)
    dup_proposal = BenchProposal(
        plan="same edit",
        edits=[BenchEdit(path="backend/apex/x.py", action="overwrite", old="", new="x = 1\n")],
    )
    monkeypatch.setattr(
        bench,
        "apply_edits",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("UNIQUE_FAILURE_DETAIL")),
    )
    engine = BenchmarkEngine(repo, state_dir=tmp_path / "state", worktrees=tmp_path / "wt", attempts=3)
    engine.sandbox = SimpleNamespace(
        image="lie-apex-test:phase2-frozen",
        verify=lambda *args, **kwargs: VerifyResult(
            CommandResult(returncode=1, output="baseline fail", elapsed_seconds=0.1, timed_out=False),
            {
                "pass-test": bench.GateResult("pass-test", 1, "baseline fail"),
                "backend-existing": bench.GateResult("backend-existing", 0, "ok"),
                "frontend-existing": bench.GateResult("frontend-existing", 0, "ok"),
                "frontend-build": bench.GateResult("frontend-build", 0, "ok"),
            },
        ),
    )
    engine.call_model = lambda prompt, attempt: (dup_proposal, {"prompt_eval_count": 1, "eval_count": 1}, 0.1, 0.1)
    result = engine.run_task(task, "dup-test", tmp_path / "run")
    assert result["status"] == "failed_attempts_exhausted"
    assert "UNIQUE_FAILURE_DETAIL" in seen_failures[1]
    assert "UNIQUE_FAILURE_DETAIL" in seen_failures[2]
    assert "repeated an earlier attempt" in seen_failures[2]
