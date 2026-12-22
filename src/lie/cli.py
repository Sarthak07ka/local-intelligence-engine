"""Command line entry point."""

import argparse
import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path

from . import memory_cli, research_cli
from .gateway import LocalGateway
from .model import FixtureModel
from .retrieval import search
from .runtime import Runtime
from .sandbox import DockerSandbox, redact_output
from .store import Journal
from .workspace import read_source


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
        run.add_argument("--attempts", type=int, choices=range(1, 6), default=5)
    for command in ("history", "diff", "approve", "cancel"):
        detail = commands.add_parser(command)
        detail.add_argument("run_id")
    query = commands.add_parser("search")
    query.add_argument("repository", type=Path)
    query.add_argument("query")
    query.add_argument("--limit", type=int, choices=range(1, 65), default=8)
    memory_cli.register(commands)
    research_cli.register(commands)
    args = parser.parse_args()
    if args.command in {"memory", "research"}:
        try:
            module = memory_cli if args.command == "memory" else research_cli
            module.run(args)
        except (OSError, ValueError, KeyError) as error:
            parser.error(redact_output(str(error)))
        return 0
    if args.command == "search":
        try:
            files = read_source(args.repository.resolve(strict=True))
            hits = search(files, args.query, args.limit)
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        print(redact_output(json.dumps([asdict(hit) for hit in hits], indent=2)))
        return 0
    if hasattr(args, "run_id") and not re.fullmatch("[0-9a-f]{32}", args.run_id):
        parser.error("Invalid run ID")
    if args.command in {"run", "debug", "resume"}:
        try:
            model = (
                FixtureModel()
                if args.fixture_model
                else LocalGateway(args.ollama_model)
            )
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
    if args.command == "cancel":
        try:
            Runtime(args.state, FixtureModel(), DockerSandbox()).cancel(args.run_id)
        except (OSError, ValueError) as error:
            parser.error(redact_output(str(error)))
        print(f"Cancellation requested for {args.run_id}")
    elif args.command == "history":
        print(redact_output(json.dumps(history, indent=2)))
    elif args.command == "diff":
        if history[-1]["state"] not in {"awaiting_approval", "complete"}:
            parser.error("No verified diff")
        print(
            redact_output(
                next(
                    event["data"]["patch"]
                    for event in history
                    if event["state"] == "awaiting_approval"
                )
            ),
            end="",
        )
    elif args.command == "approve":
        if history[-1]["state"] != "awaiting_approval":
            parser.error("Run is not awaiting approval")
        artifact = history[-1]["data"]
        patch = artifact["patch"].encode()
        digest = hashlib.sha256(patch).hexdigest()
        if digest != artifact["digest"]:
            parser.error("Verified diff integrity check failed")
        path = args.state / args.run_id / "repair.diff"
        try:
            with path.open("xb") as stream:
                stream.write(patch)
        except FileExistsError:
            if path.is_symlink() or not path.is_file() or path.read_bytes() != patch:
                parser.error("Existing export does not match the verified diff")
        journal.advance(
            args.run_id, "complete", action="approved_patch_export", digest=digest
        )
        print(path)
    return 0
