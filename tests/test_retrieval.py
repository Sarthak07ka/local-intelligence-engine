from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from lie.retrieval import (
    MAX_CHUNK_LINES,
    MAX_FILE_BYTES,
    MAX_LIMIT,
    Hit,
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
