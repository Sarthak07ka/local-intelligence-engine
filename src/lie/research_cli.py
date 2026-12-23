"""Import and cite user-supplied research documents."""

import argparse
import json
from pathlib import Path

from .fetch import fetch_document
from .research import CLAIM_KINDS, ResearchStore


def register(commands) -> None:
    research = commands.add_parser("research")
    research.add_argument("project")
    actions = research.add_subparsers(dest="action", required=True)
    source = actions.add_parser("import")
    source.add_argument("file", type=Path)
    source.add_argument("--title", required=True)
    source.add_argument("--provenance", required=True)
    source.add_argument("--url")
    fetch = actions.add_parser("fetch")
    fetch.add_argument("url")
    evidence = actions.add_parser("evidence")
    evidence.add_argument("source")
    evidence.add_argument("start", type=int)
    evidence.add_argument("end", type=int)
    evidence.add_argument("--note")
    claim = actions.add_parser("claim")
    claim.add_argument("kind", choices=CLAIM_KINDS)
    claim.add_argument("statement")
    claim.add_argument("--evidence", action="append", default=[])
    actions.add_parser("sources")
    actions.add_parser("claims")
    report = actions.add_parser("report")
    report.add_argument("--title")


def run(args: argparse.Namespace) -> None:
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = ResearchStore(args.state / "research.sqlite")
    project = args.project
    match args.action:
        case "import":
            with args.file.open("rb") as stream:
                data = stream.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise ValueError("Research input exceeds one MiB")
            item = store.import_source(
                project, args.title, data.decode(), args.provenance, url=args.url
            ).to_dict()
        case "fetch":
            document = fetch_document(args.url)
            item = store.import_source(
                project,
                document.title,
                document.text,
                "Direct HTTPS retrieval",
                url=document.url,
            ).to_dict()
        case "evidence":
            item = store.add_evidence(
                project, args.source, args.start, args.end, note=args.note
            ).to_dict()
        case "claim":
            item = store.add_claim(
                project, args.kind, args.statement, args.evidence
            ).to_dict()
        case "sources":
            item = [source.to_dict() for source in store.list_sources(project)]
        case "claims":
            item = [claim.to_dict() for claim in store.list_claims(project)]
        case "report":
            print(store.render_report(project, title=args.title), end="")
            return
        case _:
            raise ValueError("Unknown research action")
    print(json.dumps(item, indent=2))
