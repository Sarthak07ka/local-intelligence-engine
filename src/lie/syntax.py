"""Bounded Tree-sitter symbol span extraction for Python, JS, TS, and TSX."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

__all__ = [
    "MAX_DEPTH",
    "MAX_NODES",
    "MAX_SOURCE_BYTES",
    "MAX_SPANS",
    "MAX_SYMBOL_CHARS",
    "SymbolSpan",
    "spans",
]

MAX_SOURCE_BYTES = 256 * 1024
MAX_NODES = 100_000
MAX_DEPTH = 64
MAX_SPANS = 512
MAX_SYMBOL_CHARS = 256

_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_EXTENSION_LANGUAGES: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
}

_JS_TS_LANGUAGES = frozenset({"javascript", "typescript", "tsx"})

_PYTHON_DEF_TYPES = frozenset({"function_definition", "class_definition"})
_PYTHON_IMPORT_TYPES = frozenset(
    {"import_statement", "import_from_statement", "future_import_statement"}
)

_JS_TS_DECL_TYPES = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "type_alias_declaration",
        "enum_declaration",
        "internal_module",
    }
)
_JS_TS_NO_DESCEND_DECL_TYPES = frozenset(
    {"type_alias_declaration", "enum_declaration"}
)
_JS_TS_METHOD_TYPES = frozenset(
    {"method_definition", "method_signature", "abstract_method_signature"}
)
_JS_TS_FIELD_TYPES = frozenset({"field_definition", "public_field_definition"})
_JS_TS_ASSIGNABLE_VALUE_TYPES = frozenset(
    {
        "arrow_function",
        "function_expression",
        "function",
        "generator_function",
        "class",
    }
)

_NAME_NODE_TYPES = frozenset(
    {
        "identifier",
        "property_identifier",
        "type_identifier",
        "private_property_identifier",
        "dotted_name",
        "nested_identifier",
    }
)


@dataclass(frozen=True)
class SymbolSpan:
    """An extracted symbol with 1-indexed inclusive line provenance."""

    symbol: str
    start: int
    end: int


def _language_key(path: str) -> str | None:
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    dot = name.rfind(".")
    if dot <= 0:
        return None
    return _EXTENSION_LANGUAGES.get(name[dot:])


@lru_cache(maxsize=None)
def _load_language(language_key: str) -> Any:
    from tree_sitter import Language

    if language_key == "python":
        import tree_sitter_python

        return Language(tree_sitter_python.language())
    if language_key == "javascript":
        import tree_sitter_javascript

        return Language(tree_sitter_javascript.language())
    if language_key == "typescript":
        import tree_sitter_typescript

        return Language(tree_sitter_typescript.language_typescript())
    if language_key == "tsx":
        import tree_sitter_typescript

        return Language(tree_sitter_typescript.language_tsx())
    raise ValueError(f"Unsupported language key: {language_key}")


def _normalize_newlines(source: str) -> tuple[str, int]:
    lines = _LINE_SPLIT_RE.split(source)
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        return "", 0
    return "\n".join(lines) + "\n", len(lines)


def _node_text(source_bytes: bytes, node: Any) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")


def _clean_text(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned or _CONTROL_CHAR_RE.search(cleaned):
        return None
    if len(cleaned) > MAX_SYMBOL_CHARS:
        return None
    return cleaned


def _extract_name(source_bytes: bytes, node: Any) -> str | None:
    if node is None or node.is_missing or node.is_error or node.has_error:
        return None
    if node.type not in _NAME_NODE_TYPES:
        return None
    cleaned = _clean_text(_node_text(source_bytes, node))
    if cleaned is None or any(ch.isspace() for ch in cleaned):
        return None
    return cleaned


def _node_line_span(node: Any, line_count: int) -> tuple[int, int] | None:
    if node.is_missing or node.start_byte >= node.end_byte or line_count <= 0:
        return None
    start_row, _start_col = node.start_point
    end_row, end_col = node.end_point
    start = start_row + 1
    end = end_row if end_row > start_row and end_col == 0 else end_row + 1
    start = max(1, min(start, line_count))
    end = max(start, min(end, line_count))
    return start, end


def _qualify(scope: list[str], name: str) -> str | None:
    qualname = ".".join((*scope, name)) if scope else name
    if len(qualname) > MAX_SYMBOL_CHARS:
        return None
    return qualname


def _python_import_symbols(source_bytes: bytes, node: Any) -> list[str]:
    if node.type == "future_import_statement":
        return ["import:__future__"]

    if node.type == "import_from_statement":
        module_node = node.child_by_field_name("module_name")
        if (
            module_node is not None
            and not module_node.is_missing
            and not module_node.is_error
        ):
            module_name = _clean_text(_node_text(source_bytes, module_node))
            if module_name is not None and not any(ch.isspace() for ch in module_name):
                if module_name.rstrip(".") == "":
                    names = node.children_by_field_name("name")
                    if names:
                        symbols: list[str] = []
                        for name_child in names:
                            target = _import_target_name(source_bytes, name_child)
                            if target is not None:
                                sym = _clean_text(f"import:{module_name}{target}")
                                if sym is not None:
                                    symbols.append(sym)
                        if symbols:
                            return symbols
                sym = _clean_text(f"import:{module_name}")
                return [sym] if sym is not None else []
        return []

    symbols: list[str] = []
    for name_child in node.children_by_field_name("name"):
        target = _import_target_name(source_bytes, name_child)
        if target is not None:
            sym = _clean_text(f"import:{target}")
            if sym is not None:
                symbols.append(sym)
    return symbols


def _import_target_name(source_bytes: bytes, node: Any) -> str | None:
    if node is None or node.is_missing or node.is_error or node.has_error:
        return None
    target = node.child_by_field_name("name") if node.type == "aliased_import" else node
    if target is None or target.is_missing or target.is_error or target.has_error:
        return None
    cleaned = _clean_text(_node_text(source_bytes, target))
    if cleaned is None or any(ch.isspace() for ch in cleaned):
        return None
    return cleaned


def _js_ts_import_symbol(source_bytes: bytes, node: Any) -> str | None:
    source_node = node.child_by_field_name("source")
    if source_node is None or source_node.is_missing or source_node.is_error:
        return None
    raw = _node_text(source_bytes, source_node).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"', "`"):
        raw = raw[1:-1]
    cleaned = _clean_text(raw)
    if cleaned is None:
        return None
    return _clean_text(f"import:{cleaned}")


def _extract_spans(
    language_key: str,
    root_node: Any,
    source_bytes: bytes,
    line_count: int,
) -> list[SymbolSpan]:
    collected: list[SymbolSpan] = []
    seen: set[tuple[str, int, int]] = set()
    scope: list[str] = []
    # Each frame matches one active ancestor: (pushed_scope, suppress_child_key).
    frames: list[tuple[str | None, tuple[str, int] | None]] = []
    visited = 0
    is_python = language_key == "python"
    is_js_ts = language_key in _JS_TS_LANGUAGES

    def record(symbol: str | None, span_range: tuple[int, int] | None) -> None:
        if symbol is None or span_range is None or len(collected) >= MAX_SPANS:
            return
        start, end = span_range
        key = (symbol, start, end)
        if key in seen:
            return
        seen.add(key)
        collected.append(SymbolSpan(symbol=symbol, start=start, end=end))

    def handle_node(
        node: Any,
        parent_suppress: tuple[str, int] | None,
    ) -> tuple[str | None, tuple[str, int] | None, bool]:
        if node.is_missing:
            return None, None, False
        if node.is_error:
            return None, None, True

        node_type = node.type
        suppressed = parent_suppress == (node_type, node.start_byte)

        if is_python:
            if node_type == "decorator":
                return None, None, False

            if node_type in _PYTHON_IMPORT_TYPES:
                span_range = _node_line_span(node, line_count)
                for sym in _python_import_symbols(source_bytes, node):
                    record(sym, span_range)
                return None, None, False

            if node_type == "decorated_definition":
                defn = node.child_by_field_name("definition")
                if (
                    defn is not None
                    and not defn.is_missing
                    and not defn.is_error
                    and defn.type in _PYTHON_DEF_TYPES
                ):
                    name = _extract_name(source_bytes, defn.child_by_field_name("name"))
                    if name is not None:
                        record(_qualify(scope, name), _node_line_span(node, line_count))
                        return name, (defn.type, defn.start_byte), True
                    return None, (defn.type, defn.start_byte), True
                return None, None, True

            if node_type in _PYTHON_DEF_TYPES:
                if suppressed:
                    return None, None, True
                name = _extract_name(source_bytes, node.child_by_field_name("name"))
                if name is not None:
                    record(_qualify(scope, name), _node_line_span(node, line_count))
                    return name, None, True
                return None, None, True

            return None, None, True

        if is_js_ts:
            if node_type == "import_statement":
                record(
                    _js_ts_import_symbol(source_bytes, node),
                    _node_line_span(node, line_count),
                )
                return None, None, False

            if node_type == "export_statement":
                decl = node.child_by_field_name("declaration")
                if (
                    decl is not None
                    and not decl.is_missing
                    and not decl.is_error
                    and decl.type in _JS_TS_DECL_TYPES
                ):
                    name = _extract_name(source_bytes, decl.child_by_field_name("name"))
                    if name is not None:
                        record(_qualify(scope, name), _node_line_span(node, line_count))
                        should_descend = decl.type not in _JS_TS_NO_DESCEND_DECL_TYPES
                        if not should_descend:
                            return None, None, False
                        return name, (decl.type, decl.start_byte), True
                    return None, (decl.type, decl.start_byte), True
                return None, None, True

            if node_type in _JS_TS_DECL_TYPES:
                should_descend = node_type not in _JS_TS_NO_DESCEND_DECL_TYPES
                if suppressed:
                    return None, None, should_descend
                name = _extract_name(source_bytes, node.child_by_field_name("name"))
                if name is not None:
                    record(_qualify(scope, name), _node_line_span(node, line_count))
                    return (name if should_descend else None), None, should_descend
                return None, None, should_descend

            if node_type in _JS_TS_METHOD_TYPES:
                name = _extract_name(source_bytes, node.child_by_field_name("name"))
                should_descend = node_type == "method_definition"
                if name is not None:
                    record(_qualify(scope, name), _node_line_span(node, line_count))
                    return (name if should_descend else None), None, should_descend
                return None, None, should_descend

            if node_type in _JS_TS_FIELD_TYPES:
                value = node.child_by_field_name("value")
                if (
                    value is not None
                    and not value.is_missing
                    and not value.is_error
                    and value.type in _JS_TS_ASSIGNABLE_VALUE_TYPES
                ):
                    name_node = node.child_by_field_name(
                        "name"
                    ) or node.child_by_field_name("property")
                    name = _extract_name(source_bytes, name_node)
                    if name is not None:
                        record(_qualify(scope, name), _node_line_span(node, line_count))
                        return name, None, True
                return None, None, True

            if node_type == "variable_declarator":
                value = node.child_by_field_name("value")
                if (
                    value is not None
                    and not value.is_missing
                    and not value.is_error
                    and value.type in _JS_TS_ASSIGNABLE_VALUE_TYPES
                ):
                    name = _extract_name(source_bytes, node.child_by_field_name("name"))
                    if name is not None:
                        record(_qualify(scope, name), _node_line_span(node, line_count))
                        return name, None, True
                return None, None, True

            return None, None, True

        return None, None, False

    cursor = root_node.walk()
    visited_children = False

    while True:
        if not visited_children:
            visited += 1
            if visited > MAX_NODES or len(collected) >= MAX_SPANS:
                break

            parent_suppress = frames[-1][1] if frames else None
            pushed_scope, suppress_child, should_descend = handle_node(
                cursor.node, parent_suppress
            )
            frames.append((pushed_scope, suppress_child))
            if pushed_scope is not None:
                scope.append(pushed_scope)

            if (
                should_descend
                and len(frames) < MAX_DEPTH
                and len(collected) < MAX_SPANS
                and cursor.goto_first_child()
            ):
                visited_children = False
            else:
                visited_children = True
        else:
            pushed_scope, _ = frames.pop()
            if pushed_scope is not None:
                scope.pop()

            if cursor.goto_next_sibling():
                visited_children = False
            elif cursor.goto_parent():
                visited_children = True
            else:
                break

    collected.sort(key=lambda item: (item.start, item.end, item.symbol))
    return collected


def spans(path: str, source: str) -> list[SymbolSpan]:
    """Extract deterministic 1-indexed inclusive symbol spans from ``source``.

    Supports Python, JavaScript, TypeScript, and TSX files via py-tree-sitter
    language wheels. Returns ``[]`` for unsupported paths, empty/whitespace-only
    content, or sources exceeding ``MAX_SOURCE_BYTES``. Never reads the local
    filesystem.
    """
    if not isinstance(path, str):
        raise TypeError("path must be a string")
    if not isinstance(source, str):
        raise TypeError("source must be a string")

    language_key = _language_key(path)
    if language_key is None or not source.strip():
        return []

    normalized, line_count = _normalize_newlines(source)
    if line_count == 0:
        return []

    source_bytes = normalized.encode("utf-8")
    if len(source_bytes) > MAX_SOURCE_BYTES:
        return []

    from tree_sitter import Parser

    language = _load_language(language_key)
    parser = Parser(language)
    tree = parser.parse(source_bytes)
    return _extract_spans(language_key, tree.root_node, source_bytes, line_count)
