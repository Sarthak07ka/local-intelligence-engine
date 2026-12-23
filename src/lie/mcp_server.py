"""Optional stdio MCP server exposing a read-only repository tool."""

import logging
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .retrieval import search
from .sandbox import redact_output
from .workspace import CODE_TYPES, read_source

log = logging.getLogger("lie.mcp")


def create_server(repository: Path) -> FastMCP:
    root = repository.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Select a repository directory")
    server = FastMCP("Local Intelligence Engine")

    @server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def repository_search(
        query: Annotated[str, Field(min_length=1, max_length=1024)],
        limit: Annotated[int, Field(ge=1, le=16)] = 8,
    ) -> list[dict]:
        """Search Python, JavaScript and TypeScript source from the repository authorized at server startup."""
        try:
            hits = search(read_source(root, CODE_TYPES), query, limit)
        except (OSError, ValueError) as error:
            log.warning("repository_search failed: %s", type(error).__name__)
            raise ValueError("Could not search the authorized repository") from None
        log.info("repository_search returned %d matches", len(hits))
        return [asdict(hit) | {"text": redact_output(hit.text)} for hit in hits]

    return server


def serve(repository: Path) -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    create_server(repository).run(transport="stdio")
