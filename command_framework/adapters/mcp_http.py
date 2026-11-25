"""Tool transport over MCP (HTTP), always inside one session.

The engine owns the session: every connection carries the `X-Command-Session` header, so the
servers work in that session's workspace and an agent never names a session itself. Large
arguments go by reference (`{"$ref": path}`, written to the session through the `files` tool
first) and results a server stored by reference are read back the same way, so agents see plain
values.
"""

from __future__ import annotations

import functools
import hashlib
import json
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .files_store import FilesStore

SESSION_HEADER = "X-Command-Session"
#: Arguments larger than this are written to the workspace and passed by reference.
INLINE_ARGUMENT_BYTES = 1_000_000


class ToolError(RuntimeError):
    """A tool answered with an error result (`code` is the tool contract's error code)."""

    def __init__(self, server: str, tool: str, code: str, message: str) -> None:
        super().__init__(f"{server}.{tool}: {code}: {message}")
        self.server, self.tool, self.code, self.message = server, tool, code, message


@dataclass
class ToolCall:
    server: str
    tool: str
    arguments: dict[str, Any]
    result: Any = None
    error: str | None = None
    duration_ms: float = 0.0


@dataclass
class SessionTools:
    """MCP clients for the named servers (`{name: url}`), bound to one session."""

    servers: Mapping[str, str]
    session: str
    calls: list[ToolCall] = field(default_factory=list)

    def __post_init__(self) -> None:
        from anyio.from_thread import start_blocking_portal

        self._portal_cm = start_blocking_portal()
        self._portal = self._portal_cm.__enter__()
        self._local = threading.local()
        self._open: list[Any] = []
        self._lock = threading.Lock()
        self.files = FilesStore(self)

    def _client(self, server: str) -> Any:
        clients: dict[str, Any] = getattr(self._local, "clients", None) or {}
        self._local.clients = clients
        if server not in clients:
            import httpx2
            from mcp import Client
            from mcp.client.streamable_http import streamable_http_client

            if server not in self.servers:
                raise KeyError(f"no MCP server {server!r}; known: {sorted(self.servers)}")
            http = httpx2.AsyncClient(headers={SESSION_HEADER: self.session}, timeout=600)
            http_cm = self._portal.wrap_async_context_manager(http)
            http_cm.__enter__()
            transport = streamable_http_client(self.servers[server], http_client=http)
            client_cm = self._portal.wrap_async_context_manager(Client(transport))
            clients[server] = client_cm.__enter__()
            with self._lock:
                self._open += [client_cm, http_cm]
        return clients[server]

    def _by_reference(self, arguments: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for name, value in arguments.items():
            dumped = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
            if len(dumped) > INLINE_ARGUMENT_BYTES:
                path = f".tool-inputs/{hashlib.sha256(dumped).hexdigest()}.json"
                self.files.write(path, dumped, "application/json")
                value = {"$ref": path}
            out[name] = value
        return out

    def call(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        record: bool = True,
    ) -> Any:
        """One tool call; `record=False` keeps it out of `calls` (the store's own reads and
        writes are not part of an agent's trace)."""
        arguments = dict(arguments or {})
        entry = ToolCall(server, tool, arguments)
        started = time.perf_counter()
        try:
            call_tool = self._client(server).call_tool
            result = self._portal.call(
                functools.partial(call_tool, tool, self._by_reference(arguments))
            )
            text = result.content[0].text if result.content else "{}"
            value = json.loads(text)
            if result.is_error:
                error = (value or {}).get("error", {}) if isinstance(value, dict) else {}
                raise ToolError(
                    server, tool, str(error.get("code", "tool_error")), str(error.get("message"))
                )
            if isinstance(value, dict) and set(value) == {"ref", "summary"}:
                value = json.loads(self.files.get(value["ref"]["path"]))
            entry.result = value
            return value
        except ToolError as exc:
            entry.error = str(exc)
            raise
        finally:
            entry.duration_ms = round((time.perf_counter() - started) * 1000, 3)
            if record:
                with self._lock:
                    self.calls.append(entry)

    def close(self) -> None:
        for cm in reversed(self._open):
            cm.__exit__(None, None, None)
        self._portal_cm.__exit__(None, None, None)


__all__ = ["SESSION_HEADER", "SessionTools", "ToolCall", "ToolError"]
