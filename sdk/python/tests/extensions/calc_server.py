"""An MCP server for the tests (in memory, or `python calc_server.py stdio`)."""

from __future__ import annotations

import sys

from mcp import types
from mcp.server import MCPServer

server = MCPServer("calc")
SENT: list[str] = []


@server.tool(annotations=types.ToolAnnotations(readOnlyHint=True))
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


@server.tool()
def send(message: str) -> str:
    """Send a message (no annotation: not safe to repeat)."""
    SENT.append(message)
    return "sent"


@server.tool(annotations=types.ToolAnnotations(readOnlyHint=True))
def boom() -> str:
    """Always fails."""
    raise ValueError("boom")


if __name__ == "__main__":
    if sys.argv[1:] == ["stdio"]:
        server.run("stdio")
