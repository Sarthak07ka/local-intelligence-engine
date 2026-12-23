"""Language adapters used by Auto Debug.

Each supported language lives in its own small module with detection, install
commands, test commands, error reading and test-file placement helpers. A
generic project adapter covers other languages/build systems by trying their
own build and test commands and labeling results untested when they cannot run.
"""

from .base import Adapter, RunAnalysis
from .cpp import CppAdapter
from .generic import GenericAdapter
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
        "generic": "generic",
    }
    target = aliases.get(wanted)
    if target is None:
        return None
    if target == "generic":
        return GenericAdapter()
    for adapter in build_adapters():
        if adapter.name == target:
            return adapter
    return None


__all__ = [
    "ADAPTERS",
    "Adapter",
    "GenericAdapter",
    "RunAnalysis",
    "adapter_by_name",
    "build_adapters",
]
