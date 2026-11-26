"""Adapters chosen by the deployment: tool transport and the session store.

`SessionTools` calls MCP servers over HTTP inside one session; `FilesStore` keeps session files
through the `files` tool. A local deployment passes its own in-process tools object with the
same `async call(server, tool, arguments)`; agents never know which one runs. `ArtifactContracts`
checks outputs against their types' contracts through the `artifacts` tools.
"""

from .contracts import ArtifactContracts
from .files_store import FilesStore
from .mcp_http import SESSION_HEADER, SessionTools, ToolError

__all__ = ["SESSION_HEADER", "ArtifactContracts", "FilesStore", "SessionTools", "ToolError"]
