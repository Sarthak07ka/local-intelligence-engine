"""Language adapters used by Auto Debug.

Each supported language lives in its own small module with detection, install
commands, test commands, error reading and test-file placement helpers.
"""

from .base import Adapter, RunAnalysis
from .cpp import CppAdapter
from .go import GoAdapter
from .java import JavaAdapter
from .python import PythonAdapter
from .rust import RustAdapter
from .typescript import TypeScriptAdapter

ADAPTERS: tuple[type[Adapter], ...] = (
    PythonAdapter,
    TypeScriptAdapter,
    JavaAdapter,
    GoAdapter,
    RustAdapter,
    CppAdapter,
)


def build_adapters() -> list[Adapter]:
    return [adapter() for adapter in ADAPTERS]


def adapter_by_name(name: str) -> Adapter | None:
    wanted = name.strip().lower()
    aliases = {
        "py": "python",
        "python": "python",
        "ts": "typescript",
        "js": "typescript",
        "jsx": "typescript",
        "tsx": "typescript",
        "javascript": "typescript",
        "typescript": "typescript",
        "java": "java",
        "go": "go",
        "golang": "go",
        "rust": "rust",
        "rs": "rust",
        "c": "cpp",
        "c++": "cpp",
        "cpp": "cpp",
        "cxx": "cpp",
    }
    target = aliases.get(wanted)
    if target is None:
        return None
    for adapter in build_adapters():
        if adapter.name == target:
            return adapter
    return None


__all__ = [
    "ADAPTERS",
    "Adapter",
    "RunAnalysis",
    "adapter_by_name",
    "build_adapters",
]
