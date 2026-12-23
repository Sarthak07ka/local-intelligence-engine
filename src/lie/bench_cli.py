"""CLI commands for the Apex benchmark engine."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .bench import (
    DEFAULT_APEX,
    DEFAULT_ATTEMPTS,
    DEFAULT_CONTEXT_CHARS,
    DEFAULT_IMAGE,
    DEFAULT_MODEL,
    DEFAULT_MODEL_TIMEOUT,
    DEFAULT_NUM_CTX,
    DEFAULT_VERIFY_TIMEOUT,
    DEFAULT_WORKTREES,
    TASKS_BY_ID,
    BenchmarkEngine,
    format_duration,
    run_benchmark,
)
from .bench_context import format_read_summary, select_context


def register(commands) -> None:
    bench = commands.add_parser(
        "bench", help="Run the frozen Apex benchmark engine (local model + Docker)"
    )
    sub = bench.add_subparsers(dest="bench_command", required=True)
    run = sub.add_parser("run", help="Run selected benchmark tasks")
    run.add_argument("--apex", type=Path, default=DEFAULT_APEX)
    run.add_argument("--run-id", required=True, help="Unique local run name, e.g. run1")
    run.add_argument("--model", default=DEFAULT_MODEL, help="Local Ollama model name")
    run.add_argument("--tasks", default="all", help="Comma-separated IDs like B1,F3 or all")
    run.add_argument(
        "--attempts", type=int, default=DEFAULT_ATTEMPTS, choices=range(1, 6)
    )
    run.add_argument("--num-ctx", type=int, default=DEFAULT_NUM_CTX)
    run.add_argument("--context-chars", type=int, default=DEFAULT_CONTEXT_CHARS)
    run.add_argument("--image", default=DEFAULT_IMAGE)
    run.add_argument("--worktrees", type=Path, default=DEFAULT_WORKTREES)
    run.add_argument("--model-timeout", type=float, default=DEFAULT_MODEL_TIMEOUT)
    run.add_argument("--verify-timeout", type=float, default=DEFAULT_VERIFY_TIMEOUT)
    run.add_argument(
        "--verify-only",
        action="store_true",
        help="Only create task worktrees and run baseline Docker verification",
    )
    context = sub.add_parser(
        "context", help="Preview chunked read/skip selection for a task on a checkout"
    )
    context.add_argument("--root", type=Path, required=True)
    context.add_argument("--task", required=True, choices=sorted(TASKS_BY_ID))
    context.add_argument("--failure-file", type=Path)
    context.add_argument("--context-chars", type=int, default=DEFAULT_CONTEXT_CHARS)


def run(args: argparse.Namespace) -> int:
    if args.bench_command == "context":
        task = TASKS_BY_ID[args.task]
        failure = (
            args.failure_file.read_text(encoding="utf-8")
            if args.failure_file and args.failure_file.is_file()
            else ""
        )
        result = select_context(
            args.root.resolve(),
            goal=task.goal,
            pass_test=task.pass_test,
            failure_text=failure,
            max_chars=args.context_chars,
        )
        report = result.to_report()
        print(format_read_summary(report))
        print(json.dumps({"files": [item["path"] for item in report["read"]]}, indent=2))
        return 0

    state_dir = (args.state / "benchmark").resolve()
    engine = BenchmarkEngine(
        args.apex,
        state_dir=state_dir,
        model_name=args.model,
        num_ctx=args.num_ctx,
        context_chars=args.context_chars,
        attempts=args.attempts,
        image=args.image,
        worktrees=args.worktrees,
        model_timeout=args.model_timeout,
        verify_timeout=args.verify_timeout,
    )
    summary = run_benchmark(
        engine,
        run_id=args.run_id,
        task_ids=args.tasks,
        verify_only=args.verify_only,
        context_chars=args.context_chars,
    )
    compact = {
        key: summary[key]
        for key in (
            "run_id",
            "started_at",
            "finished_at",
            "model",
            "num_ctx",
            "context_chars",
            "image",
            "verify_only",
            "task_count",
            "passed_count",
            "elapsed_seconds",
        )
        if key in summary
    }
    compact["elapsed_human"] = format_duration(summary.get("elapsed_seconds"))
    compact["results"] = summary.get("results", [])
    compact["report_file"] = str(state_dir / "runs" / args.run_id / "run-report.md")
    print(json.dumps(compact, indent=2))
    return 0
