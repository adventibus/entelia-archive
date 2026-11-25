"""Adapters chosen by the deployment: tool transport and the session store.

`SessionTools` calls MCP servers over HTTP inside one session; `FilesStore` keeps session files
through the `files` tool. A local deployment passes its own in-process tools object with the
same `call` signature; agents never know which one runs.
"""

from .files_store import FilesStore
from .mcp_http import SESSION_HEADER, SessionTools, ToolCall, ToolError

__all__ = ["SESSION_HEADER", "FilesStore", "SessionTools", "ToolCall", "ToolError"]
