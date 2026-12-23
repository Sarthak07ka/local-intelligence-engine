from __future__ import annotations

import ast
import hashlib
import sqlite3
from dataclasses import FrozenInstanceError

import pytest

import lie.retrieval as retrieval
from lie.retrieval import (
    MAX_CHUNK_LINES,
    MAX_FILE_BYTES,
    MAX_LIMIT,
    Hit,
    IndexedHit,
    RepositoryIndex,
    search,
)


def test_hit_is_frozen():
    hit = Hit(path="a.py", start=1, end=2, text="x = 1", symbol="foo")
    with pytest.raises(FrozenInstanceError):
        hit.symbol = "bar"  # type: ignore[misc]


@pytest.mark.parametrize("query", ["", "   ", "\t\n", "!!! --- ()", '"', "::::"])
def test_empty_or_punctuation_only_queries_return_empty(query):
    files = {"calc.py": "def add(a, b):\n    return a + b\n"}
    assert search(files, query) == []


def test_empty_files_and_non_positive_limit():
    files = {"calc.py": "def add(a, b):\n    return a + b\n"}
    assert search({}, "add") == []
    assert search(files, "add", limit=0) == []
    assert search(files, "add", limit=-3) == []


def test_ast_symbol_provenance_and_nested_scopes():
    source = (
        "DEFAULT_OFFSET = 1\n"
        "\n"
        "class Calculator:\n"
        "    @staticmethod\n"
        "    def add(a, b):\n"
        "        return a + b\n"
        "\n"
        "    async def compute_sum(self, items):\n"
        "        def helper(x):\n"
        "            return x + DEFAULT_OFFSET\n"
        "        return sum(helper(i) for i in items)\n"
    )
    hits = search({"calculator.py": source}, "add")
    assert hits
    top = hits[0]
    assert top.path == "calculator.py"
    assert top.symbol == "Calculator.add"
    assert top.start == 4
    assert top.end == 6
    assert "@staticmethod" in top.text
    assert "return a + b" in top.text

    nested_hits = search({"calculator.py": source}, "helper")
    assert nested_hits
    assert nested_hits[0].symbol == "Calculator.compute_sum.helper"
    assert nested_hits[0].start == 9
    assert nested_hits[0].end == 10

    const_hits = search({"calculator.py": source}, "DEFAULT_OFFSET")
    assert any(h.symbol is None and h.start == 1 and h.end == 1 for h in const_hits)


def test_malformed_syntax_fallback_preserves_provenance():
    broken = (
        "def good_before():\n"
        "    return 1\n"
        "\n"
        "def broken_signature(:\n"
        "    needle_token = 42\n"
        "    return needle_token\n"
    )
    hits = search({"broken.py": broken}, "needle_token")
    assert hits
    hit = hits[0]
    assert hit.path == "broken.py"
    assert hit.symbol is None
    assert hit.start == 1
    assert hit.end == 6
    assert "needle_token = 42" in hit.text


def test_null_byte_and_non_python_fallback():
    files = {
        "corrupt.py": "def bad():\n    return 'alpha_marker'\x00\n",
        "notes.txt": "line one\nbeta_marker here\nline three\n",
    }
    py_hits = search(files, "alpha_marker")
    assert len(py_hits) == 1
    assert py_hits[0].path == "corrupt.py"
    assert py_hits[0].symbol is None

    txt_hits = search(files, "beta_marker")
    assert len(txt_hits) == 1
    assert txt_hits[0].path == "notes.txt"
    assert txt_hits[0].symbol is None
    assert txt_hits[0].start == 1
    assert txt_hits[0].end == 3


def test_ranking_prefers_symbol_definition_and_tighter_match():
    files = {
        "service.py": (
            "def orchestrate():\n"
            "    # mentions normalize_token in a comment\n"
            "    return 'done'\n"
            "\n"
            "def caller():\n"
            "    value = normalize_token('x')\n"
            "    return value\n"
        ),
        "tokens.py": (
            "class TokenUtils:\n"
            "    def helper_a(self):\n"
            "        return 1\n"
            "\n"
            "    def normalize_token(self, raw):\n"
            "        return raw.strip().lower()\n"
            "\n"
            "    def helper_b(self):\n"
            "        return 2\n"
        ),
    }
    hits = search(files, "normalize_token")
    assert hits
    assert hits[0].path == "tokens.py"
    assert hits[0].symbol == "TokenUtils.normalize_token"
    assert hits[0].start == 5
    assert hits[0].end == 6


def test_ranking_prefers_multi_term_match_and_handles_goal_words():
    files = {
        "billing.py": ("def add_tax(amount):\n    return amount * 1.1\n"),
        "calculator.py": (
            "def add(a, b):\n"
            "    return a + b\n"
            "\n"
            "def subtract(a, b):\n"
            "    return a - b\n"
        ),
    }
    hits = search(files, "Repair addition bug in calculator add")
    assert hits
    assert hits[0].path == "calculator.py"
    assert hits[0].symbol == "add"


def test_camelcase_and_snake_case_partial_matching():
    files = {
        "parser.py": (
            "class ParseConfigError(Exception):\n"
            "    pass\n"
            "\n"
            "def calculate_invoice_total(items):\n"
            "    return sum(items)\n"
        ),
    }
    camel_hits = search(files, "parse config")
    assert camel_hits
    assert camel_hits[0].symbol == "ParseConfigError"

    snake_hits = search(files, "invoice total")
    assert snake_hits
    assert snake_hits[0].symbol == "calculate_invoice_total"


def test_fts5_special_characters_and_operators_are_safe():
    files = {
        "logic.py": ("def check_not_flag(flag):\n    return not flag\n"),
    }
    hits = search(files, 'NOT check_not_flag(flag): "OR" AND (x*) ^path:y')
    assert hits
    assert hits[0].symbol == "check_not_flag"


def test_deterministic_ordering_independent_of_dict_order():
    content = "def target(x):\n    return x\n"
    forward = {f"m{i}.py": content for i in range(5)}
    reverse = dict(reversed(list(forward.items())))
    assert search(forward, "target", limit=5) == search(reverse, "target", limit=5)
    assert [h.path for h in search(reverse, "target", limit=5)] == [
        f"m{i}.py" for i in range(5)
    ]


def test_bounds_limit_chunk_size_and_oversized_file_skip():
    long_lines = ["def big_func():"] + [f"    line_{i} = {i}" for i in range(1, 200)]
    oversized = "x = 'huge_marker'\n" * (MAX_FILE_BYTES // 10)
    files = {
        "big.py": "\n".join(long_lines) + "\n",
        "huge.py": oversized,
        "small.py": "def find_me():\n    return 'huge_marker'\n",
    }
    hits = search(files, "line_150")
    assert hits
    assert hits[0].path == "big.py"
    assert hits[0].symbol == "big_func"
    assert (hits[0].end - hits[0].start + 1) <= MAX_CHUNK_LINES
    assert "line_150 = 150" in hits[0].text

    huge_hits = search(files, "huge_marker")
    assert [h.path for h in huge_hits] == ["small.py"]

    many_files = {
        f"f{i:03d}.py": "def shared():\n    return 1\n" for i in range(MAX_LIMIT + 20)
    }
    capped = search(many_files, "shared", limit=MAX_LIMIT + 50)
    assert len(capped) == MAX_LIMIT


def test_crlf_line_endings_keep_accurate_line_numbers():
    source = "def first():\r\n    return 1\r\n\r\ndef second():\r\n    return 2\r\n"
    hits = search({"crlf.py": source}, "second")
    assert hits
    assert hits[0].symbol == "second"
    assert hits[0].start == 4
    assert hits[0].end == 5
    assert hits[0].text == "def second():\n    return 2"


def test_large_class_indexes_header_and_methods_without_duplicating_body():
    methods = [f"    def method_{i}(self):\n        return {i}\n" for i in range(40)]
    source = "class LargeService:\n    '''Service docstring marker.'''\n\n" + "\n".join(
        methods
    )
    header_hits = search({"svc.py": source}, "docstring")
    assert header_hits
    assert header_hits[0].symbol == "LargeService"
    assert header_hits[0].start == 1
    assert header_hits[0].end == 2

    method_hits = search({"svc.py": source}, "method_35")
    assert method_hits
    assert method_hits[0].symbol == "LargeService.method_35"


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def test_indexed_hit_is_frozen_and_extends_hit():
    hit = IndexedHit(
        path="a.py",
        start=1,
        end=2,
        text="x = 1",
        symbol="foo",
        version=_sha256("x = 1"),
    )
    assert isinstance(hit, Hit)
    with pytest.raises(FrozenInstanceError):
        hit.version = "other"  # type: ignore[misc]


def test_repository_index_reopen_preserves_results_and_provenance(tmp_path):
    db_path = tmp_path / "state" / "repo.sqlite3"
    files = {
        "calculator.py": (
            "class Calculator:\n    def add(self, a, b):\n        return a + b\n"
        ),
        "notes.txt": "addition helper documentation\n",
    }

    index = RepositoryIndex(db_path)
    counts = index.sync(files)
    assert counts == {"changed": 2, "deleted": 0, "unchanged": 0}

    reopened = RepositoryIndex(db_path)
    expected = search(files, "add")
    actual = reopened.query("add")
    assert len(actual) == len(expected)
    assert [(h.path, h.start, h.end, h.text, h.symbol) for h in actual] == [
        (h.path, h.start, h.end, h.text, h.symbol) for h in expected
    ]
    assert all(isinstance(h, IndexedHit) for h in actual)
    for hit in actual:
        assert hit.version == _sha256(files[hit.path])

    assert reopened.sync(files) == {"changed": 0, "deleted": 0, "unchanged": 2}


def test_repository_index_skips_ast_parse_for_unchanged_files(tmp_path, monkeypatch):
    db_path = tmp_path / "repo.sqlite3"
    files = {
        "a.py": "def alpha():\n    return 1\n",
        "b.py": "def beta():\n    return 2\n",
    }

    index = RepositoryIndex(db_path)
    assert index.sync(files) == {"changed": 2, "deleted": 0, "unchanged": 0}

    parsed: list[str] = []
    real_parse = ast.parse

    def tracking_parse(source, filename="<unknown>", *args, **kwargs):
        parsed.append(filename)
        return real_parse(source, filename=filename, *args, **kwargs)

    monkeypatch.setattr(retrieval.ast, "parse", tracking_parse)

    assert index.sync(files) == {"changed": 0, "deleted": 0, "unchanged": 2}
    assert parsed == []

    updated = {
        "a.py": files["a.py"],
        "b.py": "def beta_updated():\n    return 3\n",
    }
    assert index.sync(updated) == {"changed": 1, "deleted": 0, "unchanged": 1}
    assert parsed == ["b.py"]

    a_hits = index.query("alpha")
    b_hits = index.query("beta_updated")
    assert a_hits and a_hits[0].version == _sha256(updated["a.py"])
    assert b_hits and b_hits[0].version == _sha256(updated["b.py"])


def test_repository_index_handles_edits_and_deletions(tmp_path):
    db_path = tmp_path / "repo.sqlite3"
    index = RepositoryIndex(db_path)

    initial = {
        "a.py": "def run():\n    return 'old_token'\n",
        "b.py": "def keep():\n    return 'shared_marker'\n",
        "c.py": "def remove_me():\n    return 'gone_marker'\n",
    }
    assert index.sync(initial) == {"changed": 3, "deleted": 0, "unchanged": 0}

    next_snapshot = {
        "a.py": "def run():\n    return 'new_token'\n",
        "b.py": initial["b.py"],
    }
    assert index.sync(next_snapshot) == {"changed": 1, "deleted": 1, "unchanged": 1}

    assert index.query("old_token") == []
    assert index.query("gone_marker") == []

    new_hits = index.query("new_token")
    assert len(new_hits) == 1
    assert new_hits[0].path == "a.py"
    assert new_hits[0].version == _sha256(next_snapshot["a.py"])

    kept_hits = index.query("shared_marker")
    assert len(kept_hits) == 1
    assert kept_hits[0].path == "b.py"
    assert kept_hits[0].version == _sha256(next_snapshot["b.py"])

    assert index.sync({}) == {"changed": 0, "deleted": 2, "unchanged": 0}
    assert index.query("new_token") == []
    assert index.query("shared_marker") == []


def test_repository_index_transaction_rolls_back_on_failure(tmp_path, monkeypatch):
    db_path = tmp_path / "repo.sqlite3"
    index = RepositoryIndex(db_path)
    original = {
        "a.py": "def stable():\n    return 'stable_marker'\n",
        "old.py": "def old_item():\n    return 'old_marker'\n",
    }
    assert index.sync(original) == {"changed": 2, "deleted": 0, "unchanged": 0}

    real_extract = retrieval._extract_file_chunks

    def failing_extract(path: str, content: str):
        if path == "b.py":
            raise RuntimeError("parse failure")
        return real_extract(path, content)

    monkeypatch.setattr(retrieval, "_extract_file_chunks", failing_extract)

    with pytest.raises(RuntimeError, match="parse failure"):
        index.sync(
            {
                "a.py": "def stable():\n    return 'mutated_marker'\n",
                "b.py": "def new_item():\n    return 'new_marker'\n",
            }
        )

    reopened = RepositoryIndex(db_path)
    stable_hits = reopened.query("stable_marker")
    assert len(stable_hits) == 1
    assert stable_hits[0].version == _sha256(original["a.py"])
    assert len(reopened.query("old_marker")) == 1
    assert reopened.query("mutated_marker") == []
    assert reopened.query("new_marker") == []


def test_repository_index_bounds_and_invalid_queries(tmp_path):
    db_path = tmp_path / "repo.sqlite3"
    index = RepositoryIndex(db_path)
    oversized = "x = 'oversized_marker'\n" * (MAX_FILE_BYTES // 10)

    assert index.sync(
        {
            "a.py": "def keep():\n    return 'alpha_marker'\n",
            "huge.py": oversized,
        }
    ) == {"changed": 1, "deleted": 0, "unchanged": 0}
    assert [h.path for h in index.query("alpha_marker")] == ["a.py"]
    assert index.query("oversized_marker") == []

    assert index.query("", limit=5) == []
    assert index.query("!!!", limit=5) == []
    assert index.query("alpha_marker", limit=0) == []
    assert index.query("alpha_marker", limit=-2) == []

    assert index.sync({"a.py": ""}) == {"changed": 0, "deleted": 1, "unchanged": 0}
    assert index.query("alpha_marker") == []

    many_files = {
        f"f{i:03d}.py": "def shared():\n    return 1\n" for i in range(MAX_LIMIT + 10)
    }
    index.sync(many_files)
    assert len(index.query("shared", limit=MAX_LIMIT + 20)) == MAX_LIMIT


def test_repository_index_chunk_budget_truncation_and_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(retrieval, "MAX_CHUNKS", 4)
    db_path = tmp_path / "repo.sqlite3"
    index = RepositoryIndex(db_path)

    files = {
        "a.py": (
            "def a1():\n    return 1\n\n"
            "def a2():\n    return 2\n\n"
            "def a3():\n    return 3\n"
        ),
        "b.py": (
            "def b1():\n    return 1\n\n"
            "def b2():\n    return 2\n\n"
            "def b3():\n    return 3\n"
        ),
    }
    assert index.sync(files) == {"changed": 2, "deleted": 0, "unchanged": 0}
    assert [h.symbol for h in index.query("b1")] == ["b1"]
    assert index.query("b2") == []

    parsed: list[str] = []
    real_parse = ast.parse

    def tracking_parse(source, filename="<unknown>", *args, **kwargs):
        parsed.append(filename)
        return real_parse(source, filename=filename, *args, **kwargs)

    monkeypatch.setattr(retrieval.ast, "parse", tracking_parse)

    assert index.sync(files) == {"changed": 0, "deleted": 0, "unchanged": 2}
    assert parsed == []

    shrunk = {"a.py": "def a1():\n    return 1\n", "b.py": files["b.py"]}
    assert index.sync(shrunk) == {"changed": 2, "deleted": 0, "unchanged": 0}
    assert [h.symbol for h in index.query("b2")] == ["b2"]
    assert [h.symbol for h in index.query("b3")] == ["b3"]


def test_repository_index_rejects_invalid_inputs_and_bad_schema_version(tmp_path):
    db_path = tmp_path / "repo.sqlite3"
    index = RepositoryIndex(db_path)
    index.sync({"a.py": "def ok():\n    return 1\n"})

    with pytest.raises(TypeError):
        index.sync("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        index.sync({"a.py": 123})  # type: ignore[dict-item]
    assert len(index.query("ok")) == 1

    with pytest.raises(TypeError):
        index.query(123)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        index.query("ok", limit=True)  # type: ignore[arg-type]

    bad_db = tmp_path / "bad.sqlite3"
    with sqlite3.connect(bad_db) as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(ValueError, match="Unsupported index schema version"):
        RepositoryIndex(bad_db)


def test_typescript_search_returns_qualified_tree_sitter_symbols():
    code = (
        "export class Calculator {\n  add(a: number, b: number) { return a + b }\n}\n"
    )
    hits = search({"calculator.ts": code}, "add")
    assert any(hit.symbol == "Calculator.add" and hit.start == 2 for hit in hits)


def test_exact_symbol_precedes_nested_mentions_in_both_indexes(tmp_path):
    source = "export function MainPanel() {\n  const open = () => 'MainPanel';\n  return open();\n}\n"
    files = {"main.ts": source}
    index = RepositoryIndex(tmp_path / "repository.sqlite")
    index.sync(files)
    assert search(files, "MainPanel", 1)[0].symbol == "MainPanel"
    assert index.query("MainPanel", 1)[0].symbol == "MainPanel"
