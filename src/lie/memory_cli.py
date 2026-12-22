"""Explicit commands for user-curated project notes."""

import argparse
import json
from datetime import datetime

from .memory import SCOPES, MemoryStore


def register(commands) -> None:
    memory = commands.add_parser("memory")
    memory.add_argument("project")
    actions = memory.add_subparsers(dest="action", required=True)
    create = actions.add_parser("add")
    create.add_argument("scope", choices=SCOPES)
    create.add_argument("content")
    create.add_argument("--provenance", required=True)
    create.add_argument("--expires", type=datetime.fromisoformat)
    edit = actions.add_parser("edit")
    edit.add_argument("id")
    edit.add_argument("--content")
    edit.add_argument("--provenance")
    expiry = edit.add_mutually_exclusive_group()
    expiry.add_argument("--expires", type=datetime.fromisoformat)
    expiry.add_argument("--clear-expiry", action="store_true")
    for action in ("get", "delete"):
        actions.add_parser(action).add_argument("id")
    for action in ("list", "export"):
        query = actions.add_parser(action)
        query.add_argument("--scope", choices=SCOPES)
        query.add_argument("--include-expired", action="store_true")


def run(args: argparse.Namespace) -> None:
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = MemoryStore(args.state / "memory.sqlite")
    project = args.project
    match args.action:
        case "add":
            value = store.create(
                project,
                args.scope,
                args.content,
                args.provenance,
                expires_at=args.expires,
            ).to_dict()
        case "edit":
            changes = {}
            for key in ("content", "provenance"):
                field = getattr(args, key)
                if field is not None:
                    changes[key] = field
            if args.expires is not None or args.clear_expiry:
                changes["expires_at"] = args.expires
            value = store.update(project, args.id, **changes).to_dict()
        case "get":
            note = store.get(project, args.id)
            if note is None:
                raise ValueError("Note not found in this project")
            value = note.to_dict()
        case "list":
            notes = store.list(
                project, scope=args.scope, include_expired=args.include_expired
            )
            value = [note.to_dict() for note in notes]
        case "export":
            value = store.export(
                project, scope=args.scope, include_expired=args.include_expired
            )
        case "delete":
            if not store.delete(project, args.id):
                raise ValueError("Note not found in this project")
            value = {"deleted": args.id}
        case _:
            raise ValueError("Unknown memory action")
    print(json.dumps(value, indent=2))
