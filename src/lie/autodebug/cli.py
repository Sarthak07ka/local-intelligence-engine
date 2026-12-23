"""CLI command for Auto Debug."""

from __future__ import annotations

import argparse
import math
from pathlib import Path

from .engine import (
    DEFAULT_ATTEMPTS,
    DEFAULT_CHUNK_LINES,
    DEFAULT_MAX_BUGS,
    DEFAULT_MAX_SECONDS,
    DEFAULT_MAX_TOKENS,
    AutoDebugEngine,
)
from .model import DEFAULT_MODEL, DEFAULT_MODEL_TIMEOUT, DEFAULT_NUM_CTX
from .project_config import load_project_config_file
from .sandbox import DEFAULT_TEST_TIMEOUT


def register(commands) -> None:
    parser = commands.add_parser(
        "auto-debug",
        help="Review a folder or public GitHub repo, prove bugs with new tests, and fix them in Docker",
    )
    parser.add_argument("source", help="Local repository folder or public GitHub URL")
    parser.add_argument("--run-id", default=None, help="Unique local run ID (optional)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Local Ollama model name")
    parser.add_argument(
        "--language",
        default="auto",
        help="auto, python, typescript/javascript, java, go, rust, cpp/c++ or generic",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Local project-config.json override file (language, image, commands, environment)",
    )
    parser.add_argument(
        "--goal",
        default=None,
        help="Implement a requested feature/change instead of reviewing for bugs (goal mode)",
    )
    parser.add_argument("--max-bugs", type=int, default=DEFAULT_MAX_BUGS)
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=DEFAULT_MAX_SECONDS / 60.0,
        help="Wall-clock limit in minutes",
    )
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument(
        "--attempts",
        type=int,
        default=DEFAULT_ATTEMPTS,
        choices=range(1, 6),
        help="Maximum proof attempts and fix attempts per bug (1-5)",
    )
    parser.add_argument("--chunk-lines", type=int, default=DEFAULT_CHUNK_LINES)
    parser.add_argument("--num-ctx", type=int, default=DEFAULT_NUM_CTX)
    parser.add_argument("--model-timeout", type=float, default=DEFAULT_MODEL_TIMEOUT)
    parser.add_argument("--test-timeout", type=float, default=DEFAULT_TEST_TIMEOUT)
    parser.add_argument("--image", default=None, help="Local Docker image override (never pulled)")
    parser.add_argument(
        "--allow-install",
        action="store_true",
        help="Allow adapter dependency install commands (may use network; requires approval)",
    )


def run(args: argparse.Namespace) -> int:
    if not math.isfinite(args.max_minutes) or args.max_minutes <= 0:
        raise ValueError("--max-minutes must be a positive finite number")
    if args.max_bugs < 1 or args.max_bugs > 20:
        raise ValueError("--max-bugs must be between 1 and 20")
    if args.max_tokens <= 0:
        raise ValueError("--max-tokens must be positive")
    project_config = (
        load_project_config_file(args.config) if args.config else None
    )
    state_dir = (args.state / "auto-debug").resolve()
    engine = AutoDebugEngine(
        state_dir,
        model=None,
        model_name=args.model,
        image=args.image,
        language=args.language,
        max_bugs=args.max_bugs,
        max_seconds=args.max_minutes * 60.0,
        max_tokens=args.max_tokens,
        proof_attempts=args.attempts,
        fix_attempts=args.attempts,
        chunk_lines=args.chunk_lines,
        allow_install=args.allow_install,
        test_timeout=args.test_timeout,
        model_timeout=args.model_timeout,
        num_ctx=args.num_ctx,
        project_config=project_config,
        goal=args.goal,
    )
    result = engine.run(args.source, run_id=args.run_id)
    report_path = Path(result["report_file"])
    print(report_path.read_text(encoding="utf-8"), end="")
    return 0 if result.get("status") == "completed" else 2
