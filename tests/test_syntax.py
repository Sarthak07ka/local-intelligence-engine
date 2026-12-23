from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from lie.syntax import (
    MAX_SOURCE_BYTES,
    MAX_SPANS,
    SymbolSpan,
    spans,
)


def _require_language(language: str) -> None:
    pytest.importorskip("tree_sitter")
    if language == "python":
        pytest.importorskip("tree_sitter_python")
    elif language == "javascript":
        pytest.importorskip("tree_sitter_javascript")
    elif language in ("typescript", "tsx"):
        pytest.importorskip("tree_sitter_typescript")
    else:
        raise ValueError(f"Unknown test language: {language}")


def test_symbol_span_is_frozen():
    span = SymbolSpan(symbol="Calc.add", start=1, end=3)
    with pytest.raises(FrozenInstanceError):
        span.symbol = "other"  # type: ignore[misc]


@pytest.mark.parametrize(
    "path",
    [
        "",
        "Makefile",
        "README.md",
        "data.json",
        "styles.css",
        ".py",
        "dir/.ts",
        "notes.txt",
        "archive.tar.gz",
    ],
)
def test_unsupported_paths_return_empty_without_loading_tree_sitter(path):
    assert spans(path, "def foo():\n    return 1\n") == []


def test_empty_whitespace_and_oversized_sources_return_empty():
    assert spans("mod.py", "") == []
    assert spans("mod.py", "   \n\t\r\n") == []
    assert spans("mod.ts", "") == []
    oversized = "def f():\n    return 1\n" * ((MAX_SOURCE_BYTES // 10) + 10)
    assert spans("big.py", oversized) == []


def test_invalid_argument_types_raise_type_error():
    with pytest.raises(TypeError):
        spans(123, "def f(): pass")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        spans("mod.py", b"def f(): pass")  # type: ignore[arg-type]


def test_nonexistent_path_does_not_touch_filesystem():
    assert spans("/nonexistent/dir/file.md", "# title\n") == []


def test_python_functions_classes_decorators_nested_and_imports():
    _require_language("python")
    source = (
        "from __future__ import annotations\n"
        "import os, sys as system\n"
        "from pathlib import Path\n"
        "from . import helpers\n"
        "\n"
        "def top_level(x: int) -> int:\n"
        "    def inner(y: int) -> int:\n"
        "        return y + 1\n"
        "    return inner(x)\n"
        "\n"
        "@dataclass\n"
        "class Calculator:\n"
        "    @property\n"
        "    def zero(self) -> int:\n"
        "        return 0\n"
        "\n"
        "    async def add(self, a: int, b: int) -> int:\n"
        "        return a + b\n"
    )
    result = spans("src/calc.py", source)
    assert result == [
        SymbolSpan(symbol="import:__future__", start=1, end=1),
        SymbolSpan(symbol="import:os", start=2, end=2),
        SymbolSpan(symbol="import:sys", start=2, end=2),
        SymbolSpan(symbol="import:pathlib", start=3, end=3),
        SymbolSpan(symbol="import:.helpers", start=4, end=4),
        SymbolSpan(symbol="top_level", start=6, end=9),
        SymbolSpan(symbol="top_level.inner", start=7, end=8),
        SymbolSpan(symbol="Calculator", start=11, end=18),
        SymbolSpan(symbol="Calculator.zero", start=13, end=15),
        SymbolSpan(symbol="Calculator.add", start=17, end=18),
    ]


def test_python_crlf_line_endings_and_pyi_extension():
    _require_language("python")
    source = "import math\r\n\r\ndef area(r: float) -> float: ...\r\n"
    assert spans("stubs/geom.PYI", source) == [
        SymbolSpan(symbol="import:math", start=1, end=1),
        SymbolSpan(symbol="area", start=3, end=3),
    ]


def test_python_syntax_error_recovers_valid_symbols():
    _require_language("python")
    source = (
        "import os\n"
        "\n"
        "def healthy_before():\n"
        "    return 1\n"
        "\n"
        "def broken_signature(:\n"
        "    return 2\n"
        "\n"
        "class Recovered:\n"
        "    def run(self):\n"
        "        return os.name\n"
    )
    result = spans("broken.py", source)
    assert SymbolSpan(symbol="import:os", start=1, end=1) in result
    assert SymbolSpan(symbol="healthy_before", start=3, end=4) in result
    assert SymbolSpan(symbol="Recovered", start=9, end=11) in result
    assert SymbolSpan(symbol="Recovered.run", start=10, end=11) in result


def test_javascript_functions_classes_methods_arrows_and_imports():
    _require_language("javascript")
    source = (
        "import { join } from 'path';\n"
        "\n"
        "export function greet(name) {\n"
        "  return join('hi', name);\n"
        "}\n"
        "\n"
        "const double = (n) => n * 2;\n"
        "\n"
        "export class Counter {\n"
        "  constructor(start) {\n"
        "    this.value = start;\n"
        "  }\n"
        "  inc = (step) => {\n"
        "    this.value += step;\n"
        "  };\n"
        "  get current() {\n"
        "    return this.value;\n"
        "  }\n"
        "}\n"
    )
    result = spans("web/app.mjs", source)
    assert result == [
        SymbolSpan(symbol="import:path", start=1, end=1),
        SymbolSpan(symbol="greet", start=3, end=5),
        SymbolSpan(symbol="double", start=7, end=7),
        SymbolSpan(symbol="Counter", start=9, end=19),
        SymbolSpan(symbol="Counter.constructor", start=10, end=12),
        SymbolSpan(symbol="Counter.inc", start=13, end=15),
        SymbolSpan(symbol="Counter.current", start=16, end=18),
    ]


def test_typescript_declarations_interfaces_enums_namespaces_and_imports():
    _require_language("typescript")
    source = (
        'import type { Config } from "./config";\n'
        "\n"
        "export interface Logger {\n"
        "  log(msg: string): void;\n"
        "}\n"
        "\n"
        "export type UserId = string;\n"
        "\n"
        "export enum Status {\n"
        "  Open,\n"
        "  Closed,\n"
        "}\n"
        "\n"
        "namespace Util {\n"
        "  export abstract class BaseService {\n"
        "    abstract run(cfg: Config): void;\n"
        "    handler = (x: number) => x + 1;\n"
        "  }\n"
        "}\n"
    )
    result = spans("src/service.ts", source)
    assert result == [
        SymbolSpan(symbol="import:./config", start=1, end=1),
        SymbolSpan(symbol="Logger", start=3, end=5),
        SymbolSpan(symbol="Logger.log", start=4, end=4),
        SymbolSpan(symbol="UserId", start=7, end=7),
        SymbolSpan(symbol="Status", start=9, end=12),
        SymbolSpan(symbol="Util", start=14, end=19),
        SymbolSpan(symbol="Util.BaseService", start=15, end=18),
        SymbolSpan(symbol="Util.BaseService.run", start=16, end=16),
        SymbolSpan(symbol="Util.BaseService.handler", start=17, end=17),
    ]


def test_tsx_components_and_nested_handlers():
    _require_language("tsx")
    source = (
        'import React from "react";\n'
        "\n"
        "export const Card = ({ title }: { title: string }) => {\n"
        "  const handleClick = () => console.log(title);\n"
        "  return <button onClick={handleClick}>{title}</button>;\n"
        "};\n"
        "\n"
        "export default function App() {\n"
        '  return <Card title="hi" />;\n'
        "}\n"
    )
    result = spans("desktop/App.tsx", source)
    assert result == [
        SymbolSpan(symbol="import:react", start=1, end=1),
        SymbolSpan(symbol="Card", start=3, end=6),
        SymbolSpan(symbol="Card.handleClick", start=4, end=4),
        SymbolSpan(symbol="App", start=8, end=10),
    ]


def test_js_ts_syntax_error_and_deep_nesting_are_bounded_and_deterministic():
    _require_language("javascript")
    broken = (
        "function broken( {\n"
        "  return 1;\n"
        "\n"
        "function recovered(a, b) {\n"
        "  return a + b;\n"
        "}\n"
    )
    first = spans("broken.js", broken)
    second = spans("broken.js", broken)
    assert first == second
    assert all(1 <= s.start <= s.end <= 6 for s in first)

    deep = "function root() {\n" + ("if (true) {\n" * 120) + ("}\n" * 120) + "}\n"
    deep_spans = spans("deep.js", deep)
    assert deep_spans[0].symbol == "root"

    many = "\n".join(f"function f{i}() {{ return {i}; }}" for i in range(MAX_SPANS + 50))
    capped = spans("many.js", many)
    assert len(capped) == MAX_SPANS
