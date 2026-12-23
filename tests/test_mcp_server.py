import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "calculator"


def test_read_only_mcp_search():
    async def exercise():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "lie", "mcp", str(FIXTURE)]
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert [tool.name for tool in tools] == ["repository_search"]
                assert tools[0].annotations.readOnlyHint is True
                result = await session.call_tool("repository_search", {"query": "add"})
                assert not result.isError
                assert any(
                    "return a - b" in item.text
                    for item in result.content
                    if item.type == "text"
                )

    asyncio.run(exercise())
