"""Per-run project configuration for Auto Debug.

The engine detects the language, build system and commands from the repository
and writes a small override-friendly ``project-config.json`` next to each run.
A user-supplied config file (``--config PATH``) can override language, image,
commands, environment and source suffixes without changing engine code.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from .adapters.base import Adapter

PROJECT_CONFIG_SCHEMA_VERSION = 1
PROJECT_CONFIG_FILENAME = "project-config.json"
MAX_CONFIG_FILE_BYTES = 256 * 1024
MAX_COMMAND_CHARS = 2000
MAX_COMMAND_COUNT = 24
MAX_ENV_VALUE_CHARS = 4000
MAX_SUFFIX_COUNT = 64

ALLOWED_CONFIG_KEYS = {
    "schema_version",
    "language",
    "adapter",
    "framework",
    "build_system",
    "image",
    "install_commands",
    "build_commands",
    "test_commands",
    "environment",
    "source_suffixes",
}
COMMAND_KEYS = ("install_commands", "build_commands", "test_commands")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,511}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9][A-Za-z0-9_+-]*$")
_BAD_TEXT = ("\x00", "\n", "\r")
PROTECTED_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "IFS",
        "ENV",
        "BASH_ENV",
        "SHELL",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "NODE_OPTIONS",
        "RUBYOPT",
        "PERL5OPT",
        "PERL5LIB",
        "GIT_CONFIG",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_EXEC_PATH",
        "GIT_SSH_COMMAND",
    }
)
PROTECTED_ENV_PREFIXES = ("LD_", "DYLD_", "BASH_FUNC_")


def is_protected_env_name(name: str) -> bool:
    upper = name.upper()
    return upper in PROTECTED_ENV_NAMES or upper.startswith(PROTECTED_ENV_PREFIXES)


class ProjectConfigError(ValueError):
    """A project config override or generated config is invalid."""


def validate_image_name(value: Any) -> str:
    """Validate a local Docker image reference without allowing option syntax."""
    if not isinstance(value, str) or not value:
        raise ProjectConfigError("image must be a non-empty string")
    if not _IMAGE_RE.fullmatch(value) or ".." in value or "//" in value:
        raise ProjectConfigError(
            "image must be a normal Docker image reference (letters, digits, ., _, /, :, @, +, -) and must not start with '-'"
        )
    return value


def _validate_text(value: Any, name: str, *, limit: int, empty_ok: bool = False) -> str:
    if not isinstance(value, str):
        raise ProjectConfigError(f"{name} must be a string")
    if not empty_ok and not value.strip():
        raise ProjectConfigError(f"{name} must not be empty")
    if len(value) > limit:
        raise ProjectConfigError(f"{name} exceeds {limit} characters")
    if any(char in value for char in _BAD_TEXT):
        raise ProjectConfigError(f"{name} must be a single line without NUL bytes")
    return value


def _validate_commands(value: Any, name: str) -> list[str]:
    if not isinstance(value, list):
        raise ProjectConfigError(f"{name} must be a list of command strings")
    if len(value) > MAX_COMMAND_COUNT:
        raise ProjectConfigError(f"{name} has more than {MAX_COMMAND_COUNT} commands")
    commands: list[str] = []
    for index, item in enumerate(value, 1):
        if not isinstance(item, str):
            raise ProjectConfigError(f"{name}[{index}] must be a string")
        command = item.strip()
        if not command:
            raise ProjectConfigError(f"{name}[{index}] must not be empty")
        _validate_text(command, f"{name}[{index}]", limit=MAX_COMMAND_CHARS)
        commands.append(command)
    return commands


def validate_project_config(data: Any) -> dict[str, Any]:
    """Validate and normalize a project config override object."""
    if not isinstance(data, dict):
        raise ProjectConfigError("project config must be a JSON object")
    unknown = sorted(set(data) - ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ProjectConfigError(
            "unknown project config key(s): " + ", ".join(str(item) for item in unknown)
        )
    normalized: dict[str, Any] = {}
    if "schema_version" in data:
        version = data["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int):
            raise ProjectConfigError("schema_version must be the integer 1")
        if version != PROJECT_CONFIG_SCHEMA_VERSION:
            raise ProjectConfigError(
                f"unsupported project config schema_version {version}; expected {PROJECT_CONFIG_SCHEMA_VERSION}"
            )
    for key in ("language", "adapter", "framework", "build_system"):
        if key in data:
            normalized[key] = _validate_text(
                data[key], key, limit=120
            )
    if "image" in data:
        try:
            normalized["image"] = validate_image_name(data["image"])
        except ProjectConfigError as error:
            raise ProjectConfigError(str(error)) from None
    for key in COMMAND_KEYS:
        if key in data:
            normalized[key] = _validate_commands(data[key], key)
    if "environment" in data:
        environment = data["environment"]
        if not isinstance(environment, dict):
            raise ProjectConfigError("environment must be an object of string values")
        clean_env: dict[str, str] = {}
        for key, value in environment.items():
            if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key):
                raise ProjectConfigError(f"invalid environment variable name: {key!r}")
            if is_protected_env_name(key):
                raise ProjectConfigError(
                    f"environment.{key} overrides a protected runtime variable"
                )
            if not isinstance(value, str):
                raise ProjectConfigError(f"environment.{key} must be a string")
            if len(value) > MAX_ENV_VALUE_CHARS:
                raise ProjectConfigError(
                    f"environment.{key} exceeds {MAX_ENV_VALUE_CHARS} characters"
                )
            if any(char in value for char in _BAD_TEXT):
                raise ProjectConfigError(
                    f"environment.{key} must be a single line without NUL bytes"
                )
            clean_env[key] = value
        normalized["environment"] = clean_env
    if "source_suffixes" in data:
        suffixes = data["source_suffixes"]
        if not isinstance(suffixes, list) or not suffixes:
            raise ProjectConfigError("source_suffixes must be a non-empty list")
        if len(suffixes) > MAX_SUFFIX_COUNT:
            raise ProjectConfigError(
                f"source_suffixes has more than {MAX_SUFFIX_COUNT} entries"
            )
        clean_suffixes: list[str] = []
        for item in suffixes:
            if not isinstance(item, str) or not _SUFFIX_RE.fullmatch(item):
                raise ProjectConfigError(
                    f"invalid source suffix: {item!r} (expected a single leading-dot suffix)"
                )
            lowered = item.lower()
            if lowered not in clean_suffixes:
                clean_suffixes.append(lowered)
        normalized["source_suffixes"] = clean_suffixes
    normalized.setdefault("schema_version", PROJECT_CONFIG_SCHEMA_VERSION)
    return normalized


def load_project_config_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read and validate a local JSON project config override file."""
    candidate = Path(path).expanduser()
    try:
        fd = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        if isinstance(error, FileNotFoundError):
            raise ProjectConfigError(f"Project config file not found: {path}") from error
        raise ProjectConfigError(
            f"Project config file must be a regular non-symlink file: {path}"
        ) from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProjectConfigError(f"Project config path is not a regular file: {path}")
        if info.st_size > MAX_CONFIG_FILE_BYTES:
            raise ProjectConfigError(
                f"Project config file exceeds {MAX_CONFIG_FILE_BYTES} bytes"
            )
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_CONFIG_FILE_BYTES:
            chunk = os.read(fd, MAX_CONFIG_FILE_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_CONFIG_FILE_BYTES:
            raise ProjectConfigError(
                f"Project config file exceeds {MAX_CONFIG_FILE_BYTES} bytes"
            )
        raw = b"".join(chunks)
    except OSError as error:
        raise ProjectConfigError(f"Could not read project config file: {error}") from error
    finally:
        os.close(fd)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProjectConfigError(f"Project config file is not valid JSON: {error}") from error
    return validate_project_config(parsed)


class ConfiguredAdapter(Adapter):
    """Adapter view with project-config command, environment and suffix overrides."""

    def __init__(
        self,
        inner: Adapter,
        *,
        language: str | None = None,
        framework: str | None = None,
        build_system_override: str | None = None,
        image: str | None = None,
        install_commands: list[str] | None = None,
        build_commands: list[str] | None = None,
        test_commands: list[str] | None = None,
        environment_overrides: dict[str, str] | None = None,
        source_suffixes: list[str] | None = None,
    ) -> None:
        self._inner = inner
        self.name = inner.name
        self.display_name = inner.display_name
        self.language = language or inner.language
        self.source_suffixes = (
            tuple(source_suffixes) if source_suffixes is not None else inner.source_suffixes
        )
        self.default_image = image or inner.default_image
        self.framework = framework or inner.framework
        self._build_system_override = build_system_override
        self._install_commands = install_commands
        self._build_commands = build_commands
        self._test_commands = test_commands
        self._environment_overrides = dict(environment_overrides or {})
        self._source_suffixes_overridden = source_suffixes is not None

    def detect(self, root: Path) -> int:
        return self._inner.detect(root)

    def install_commands(self, root: Path) -> list[str]:
        if self._install_commands is not None:
            return list(self._install_commands)
        return list(self._inner.install_commands(root))

    def build_commands(self, root: Path) -> list[str]:
        if self._build_commands is not None:
            return list(self._build_commands)
        return list(self._inner.build_commands(root))

    def build_system(self, root: Path) -> str:
        if self._build_system_override is not None:
            return self._build_system_override
        return self._inner.build_system(root)

    def test_commands(self, root: Path) -> list[str]:
        if self._test_commands is not None:
            return list(self._test_commands)
        return list(self._inner.test_commands(root))

    def environment(self, root: Path) -> dict[str, str]:
        environment = dict(self._inner.environment(root))
        environment.update(self._environment_overrides)
        return environment

    def read_errors(self, output: str, returncode: int):
        return self._inner.read_errors(output, returncode)

    def is_test_path(self, relative: str) -> bool:
        return self._inner.is_test_path(relative)

    def proof_test_path(self, root: Path, index: int, slug: str) -> str:
        return self._inner.proof_test_path(root, index, slug)

    def proof_test_hint(self, root: Path, relative: str) -> str:
        hint = self._inner.proof_test_hint(root, relative)
        if self._test_commands is not None and self._inner.name == "generic":
            commands = self.test_commands(root)
            rendered = ", ".join(f"`{command}`" for command in commands) or "(none detected)"
            return (
                f"Write a complete NEW test file at `{relative}` using the project's existing "
                "test framework and conventions (read any existing test files and build/test "
                f"configuration shown in the context). The project test command(s) are {rendered}; "
                "the new file must be discovered and executed by them. Use the language's normal "
                "assertion facility so the test fails with an assertion failure on the current "
                "code and passes once the change is made. Do not modify any existing file, test "
                "or build configuration."
            )
        if self._test_commands is not None:
            commands = ", ".join(f"`{command}`" for command in self.test_commands(root))
            return f"{hint} Configured test command(s): {commands}."
        return hint

    def is_source_path(self, relative: str) -> bool:
        if not self._source_suffixes_overridden:
            return self._inner.is_source_path(relative)
        if self._inner.name == "typescript" and relative.lower().endswith(".d.ts"):
            return False
        return super().is_source_path(relative)


def apply_project_config(
    adapter: Adapter,
    root: Path,
    overrides: dict[str, Any] | None = None,
    *,
    image_override: str | None = None,
) -> tuple[Adapter, dict[str, Any]]:
    """Apply validated overrides to an adapter and return its generated config."""
    overrides = dict(overrides or {})
    if image_override:
        overrides["image"] = validate_image_name(image_override)

    command_overrides = {
        key: list(overrides[key]) if key in overrides else None for key in COMMAND_KEYS
    }
    build_system_override = overrides.get("build_system")
    framework = overrides.get("framework")
    language = overrides.get("language")
    environment_overrides = overrides.get("environment")
    source_suffixes = overrides.get("source_suffixes")

    base_image = adapter.default_image
    resolved_image = overrides.get("image") or base_image
    validate_image_name(resolved_image)

    needs_wrapper = any(
        key in overrides
        for key in (
            "language",
            "framework",
            "build_system",
            "image",
            "install_commands",
            "build_commands",
            "test_commands",
            "environment",
            "source_suffixes",
        )
    )
    effective = adapter
    if needs_wrapper:
        effective = ConfiguredAdapter(
            adapter,
            language=language,
            framework=framework,
            build_system_override=build_system_override,
            image=resolved_image,
            install_commands=command_overrides["install_commands"],
            build_commands=command_overrides["build_commands"],
            test_commands=command_overrides["test_commands"],
            environment_overrides=environment_overrides,
            source_suffixes=source_suffixes,
        )

    config = {
        "schema_version": PROJECT_CONFIG_SCHEMA_VERSION,
        "language": effective.language,
        "adapter": effective.name,
        "framework": effective.framework,
        "build_system": effective.build_system(root) or "none",
        "image": resolved_image,
        "install_commands": effective.install_commands(root),
        "build_commands": effective.build_commands(root),
        "test_commands": effective.test_commands(root),
        "environment": effective.environment(root),
        "source_suffixes": list(effective.source_suffixes),
    }
    # The generated config is itself a valid override file.
    config = validate_project_config(config)
    return effective, config


def write_project_config(path: Path, config: dict[str, Any]) -> None:
    """Atomically write the generated project config with owner-only permissions."""
    data = json.dumps(config, indent=2, ensure_ascii=True, sort_keys=True) + "\n"
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(data, encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, path)
