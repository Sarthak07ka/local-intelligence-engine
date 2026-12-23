"""Command line entry point."""

import argparse
import asyncio
import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path

from . import memory_cli, research_cli
from .artifacts import approve, verified_patch
from .doctor import inspect_environment
from .duplicate import duplicate_repository
from .gateway import LocalGateway
from .model import FixtureModel, ModelError
from .remote import RemoteConfig, RemoteModel
from .retrieval import RepositoryIndex, search
from .reviewer import OllamaReviewer
from .runtime import Runtime
from .sandbox import DockerSandbox, redact_output
from .semantic import OllamaEmbedding, hybrid_search
from .store import Journal
from .workflow import load_manifest, run_workflow
from .workspace import CODE_TYPES, read_source


def main() -> int:
    parser = argparse.ArgumentParser(prog="lie")
    parser.add_argument("--state", type=Path, default=Path.home() / ".lie")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("run", "debug", "resume"):
        run = commands.add_parser(command)
        if command == "resume":
            run.add_argument("run_id")
        else:
            run.add_argument("repository", type=Path)
            run.add_argument("goal")
        model = run.add_mutually_exclusive_group(required=True)
        model.add_argument("--fixture-model", action="store_true")
        model.add_argument(
            "--ollama-model",
            action="append",
            help="Repeat to configure local fallbacks",
        )
        model.add_argument("--remote-config", type=Path)
        run.add_argument("--attempts", type=int, choices=range(1, 6), default=5)
    for command in ("history", "diff", "approve", "cancel", "pause"):
        detail = commands.add_parser(command)
        detail.add_argument("run_id")
    review = commands.add_parser("review")
    review.add_argument("run_id")
    review.add_argument("--ollama-model", required=True)
    query = commands.add_parser("search")
    query.add_argument("repository", type=Path)
    query.add_argument("query")
    query.add_argument(
        "--persist", action="store_true", help="Keep a private incremental index"
    )
    query.add_argument(
        "--embedding-model",
        help="Use an installed local Ollama model for hybrid ranking",
    )
    query.add_argument("--limit", type=int, choices=range(1, 65), default=8)
    commands.add_parser("doctor")
    duplicate = commands.add_parser("duplicate")
    duplicate.add_argument("repository", type=Path)
    duplicate.add_argument("destination", type=Path)
    duplicate.add_argument("--agent", required=True)
    duplicate.add_argument("--ref", default="HEAD")
    duplicate.add_argument("--include-tracked-changes", action="store_true")
    mcp = commands.add_parser("mcp")
    mcp.add_argument("repository", type=Path)
    workflow = commands.add_parser("workflow")
    workflow.add_argument("workspace", type=Path)
    workflow.add_argument("manifest", type=Path)
    serve = commands.add_parser("serve")
    serve.add_argument("workspace", type=Path)
    serve.add_argument("--port", type=int, default=8349)
    serve.add_argument("--ui", type=Path)
    memory_cli.register(commands)
    research_cli.register(commands)
    from . import bench_cli

    bench_cli.register(commands)
    from .autodebug import cli as autodebug_cli

    autodebug_cli.register(commands)
    args = parser.parse_args()
    if args.command == "auto-debug":
        try:
            return autodebug_cli.run(args)
        except (OSError, ValueError, RuntimeError) as error:
            parser.error(redact_output(str(error)))
    if args.command == "bench":
        try:
            return bench_cli.run(args)
        except (OSError, ValueError, RuntimeError) as error:
            parser.error(redact_output(str(error)))
    if args.command == "doctor":
        print(json.dumps(inspect_environment(), indent=2))
        return 0
    if args.command == "duplicate":
        try:
            duplicate_result = duplicate_repository(
                args.repository,
                args.destination,
                args.agent,
                ref=args.ref,
                include_tracked_changes=args.include_tracked_changes,
            )
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        print(json.dumps(asdict(duplicate_result), indent=2))
        return 0
    if args.command == "mcp":
        try:
            from .mcp_server import serve as serve_mcp
        except ImportError:
            parser.error("Install MCP support with pip install -e '.[mcp]'")
        try:
            serve_mcp(args.repository)
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        return 0
    if args.command == "workflow":
        try:
            result, passed = asyncio.run(
                run_workflow(load_manifest(args.manifest), args.workspace, args.state)
            )
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        print(json.dumps(result, indent=2))
        return 0 if passed else 1
    if args.command == "serve":
        try:
            import uvicorn

            from .api import create_app
        except ImportError:
            parser.error("Install the server extra with pip install -e '.[server]'")
        try:
            app = create_app(args.workspace, args.state, ui=args.ui)
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        uvicorn.run(app, host="127.0.0.1", port=args.port)
        return 0
    if args.command in {"memory", "research"}:
        try:
            module = memory_cli if args.command == "memory" else research_cli
            module.run(args)
        except (OSError, ValueError, KeyError) as error:
            parser.error(redact_output(str(error)))
        return 0
    if args.command == "search":
        try:
            repo = args.repository.resolve(strict=True)
            files = read_source(repo, CODE_TYPES)
            if args.persist or args.embedding_model:
                state = args.state.resolve()
                if state.is_relative_to(repo):
                    raise ValueError("State must be outside the source repository")
                index_dir = state / "indexes"
                state.mkdir(mode=0o700, parents=True, exist_ok=True)
                index_dir.mkdir(mode=0o700, exist_ok=True)
                identifier = hashlib.sha256(str(repo).encode()).hexdigest()
                index = RepositoryIndex(index_dir / (identifier + ".sqlite"))
                index.sync(files)
                if args.embedding_model:
                    hits = hybrid_search(
                        index,
                        args.query,
                        args.limit,
                        OllamaEmbedding(args.embedding_model),
                    )
                else:
                    hits = index.query(args.query, args.limit)
            else:
                hits = search(files, args.query, args.limit)
        except (OSError, ValueError, ModelError) as error:
            parser.error(redact_output(str(error)))
        print(redact_output(json.dumps([asdict(hit) for hit in hits], indent=2)))
        return 0
    if hasattr(args, "run_id") and not re.fullmatch("[0-9a-f]{32}", args.run_id):
        parser.error("Invalid run ID")
    if args.command in {"run", "debug", "resume"}:
        try:
            if args.fixture_model:
                model = FixtureModel()
            elif args.remote_config:
                model = RemoteModel(RemoteConfig.load(args.remote_config))
            else:
                model = LocalGateway(args.ollama_model)
            runtime = Runtime(args.state, model, DockerSandbox())
            if args.command == "resume":
                run_id, verified = runtime.resume(args.run_id)
            else:
                run_id, verified = runtime.run(
                    args.repository, args.goal, args.attempts
                )
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        history = runtime.journal.history(run_id)
        result = history[-1]
        data = {key: value for key, value in result["data"].items() if key != "patch"}
        print(
            json.dumps({"run_id": run_id, "result": result | {"data": data}}, indent=2)
        )
        if verified:
            print(redact_output(result["data"]["patch"]), end="")
        return 0 if verified else 1

    if not (args.state / "runs.sqlite").is_file():
        parser.error("No run journal found")
    journal = Journal(args.state / "runs.sqlite")
    history = journal.history(args.run_id)
    if not history:
        parser.error("Unknown run ID")
    if args.command in {"cancel", "pause"}:
        try:
            runtime = Runtime(args.state, FixtureModel(), DockerSandbox())
            runtime.request_control(args.run_id, args.command)
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        print(f"{args.command.capitalize()} requested for {args.run_id}")
    elif args.command == "review":
        try:
            patch, digest = verified_patch(history)
            verification = next(
                event["data"]
                for event in history
                if event["state"] == "awaiting_approval"
            )
            reviewer = OllamaReviewer(args.ollama_model)
            finding = reviewer.review(
                history[0]["data"]["goal"], patch, verification["output"]
            )
            sanitized = {
                "verdict": finding.verdict,
                "summary": redact_output(finding.summary),
                "findings": [
                    {
                        "severity": item.severity,
                        "path": redact_output(item.path),
                        "comment": redact_output(item.comment),
                    }
                    for item in finding.findings
                ],
            }
            journal.record_review(args.run_id, args.ollama_model, digest, sanitized)
            print(json.dumps(sanitized, indent=2))
        except (OSError, ValueError, ModelError) as error:
            parser.error(redact_output(str(error)))
    elif args.command == "history":
        print(redact_output(json.dumps(history, indent=2)))
    elif args.command in {"diff", "approve"}:
        try:
            if args.command == "diff":
                print(redact_output(verified_patch(history)[0]), end="")
            else:
                print(approve(args.state, journal, args.run_id))
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
    return 0
