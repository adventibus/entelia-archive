"""Test MCP server (stdio)."""

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

s = MCPServer("calc", version="1")


@s.tool()
def stats(values: list[float]) -> dict:
    """Mean, min and max of a list of numbers."""
    return {"mean": sum(values) / len(values), "min": min(values), "max": max(values)}


@s.tool()
def fail(reason: str) -> dict:
    """Always fails with the given reason."""
    raise ToolError(reason)


if __name__ == "__main__":
    s.run()
