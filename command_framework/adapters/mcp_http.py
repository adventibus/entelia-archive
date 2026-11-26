"""Tool transport over MCP (streamable HTTP), always inside one session.

MCP is async: a connection carries many requests at once, matched by id. `SessionTools` keeps
one client per server, opened on first use and shared by every concurrent call. Each connection
is owned by its own task, which opens it, holds it until `aclose()`, and closes it: the first
call may come from any task (a child agent in a TaskGroup), but a connection must be closed by
the task that opened it. The engine owns
the session: every connection carries the `X-Command-Session` header, so the servers work in that
session's workspace and an agent never names a session itself. Large arguments go by reference
(`{"$ref": path}`, written to the session through the `files` tool first) and results a server
stored by reference are read back the same way, so agents see plain values.

    tools = SessionTools({"geo": "http://geo:8090/mcp/", ...}, session="s1")
    try:
        ...                      # run agents with it
    finally:
        await tools.aclose()
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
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


class SessionTools:
    """MCP clients for the named servers (`{name: url}`), bound to one session."""

    def __init__(self, servers: Mapping[str, str], session: str) -> None:
        self.servers = dict(servers)
        self.session = session
        self.files = FilesStore(self)
        self._clients: dict[str, Any] = {}
        self._holders: list[asyncio.Task[None]] = []
        self._closing = asyncio.Event()
        self._lock = asyncio.Lock()

    async def _hold(self, server: str, ready: asyncio.Future[Any]) -> None:
        """Open the server's connection, hand it out, keep it until closing, then close it."""
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        try:
            headers = {SESSION_HEADER: self.session}
            async with httpx2.AsyncClient(headers=headers, timeout=600) as http:
                transport = streamable_http_client(self.servers[server], http_client=http)
                async with Client(transport) as client:
                    ready.set_result(client)
                    await self._closing.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            elif not isinstance(exc, asyncio.CancelledError):
                raise

    async def _client(self, server: str) -> Any:
        async with self._lock:
            if server not in self._clients:
                if server not in self.servers:
                    raise KeyError(f"no MCP server {server!r}; known: {sorted(self.servers)}")
                ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
                self._holders.append(asyncio.create_task(self._hold(server, ready)))
                self._clients[server] = await ready
            return self._clients[server]

    async def _by_reference(self, arguments: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for name, value in arguments.items():
            dumped = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
            if len(dumped) > INLINE_ARGUMENT_BYTES:
                path = f".tool-inputs/{hashlib.sha256(dumped).hexdigest()}.json"
                await self.files.write(path, dumped, "application/json")
                value = {"$ref": path}
            out[name] = value
        return out

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        client = await self._client(server)
        result = await client.call_tool(tool, await self._by_reference(dict(arguments or {})))
        value = json.loads(result.content[0].text if result.content else "{}")
        if result.is_error:
            error = (value or {}).get("error", {}) if isinstance(value, dict) else {}
            raise ToolError(
                server, tool, str(error.get("code", "tool_error")), str(error.get("message"))
            )
        if isinstance(value, dict) and set(value) == {"ref", "summary"}:
            value = json.loads(await self.files.get(value["ref"]["path"]))
        return value

    async def aclose(self) -> None:
        self._closing.set()
        await asyncio.gather(*self._holders, return_exceptions=True)
        self._holders.clear()
        self._clients.clear()


__all__ = ["SESSION_HEADER", "SessionTools", "ToolError"]
