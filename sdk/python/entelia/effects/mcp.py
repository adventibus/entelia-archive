"""The tools of MCP servers as effects (extra `effect-mcp`).

    servers = {
        "calc": {"command": "python", "args": ["-m", "calc_server"]},      # stdio
        "search": {"url": "http://localhost:8001/mcp"},                     # streamable HTTP
    }
    async with McpEffects(servers) as mcp:
        worker = Worker(url, effects=mcp.effects)

    entelia worker --mcp servers.yaml          # the same, from a file

Each tool becomes the effect `<server>:<tool>`, with the tool's input schema. MCP promises nothing
about repeats, so a tool's policy is `non_repeatable` unless the configuration says otherwise:

    calc: {command: ..., policy: read_only}                 # every tool of the server
    shop: {url: ..., policies: {search: read_only, order: non_repeatable}}
    docs: {url: ..., trust_annotations: true}               # use readOnlyHint / idempotentHint

The guarantee stays the engine's: it journals each call and decides whether a repeat may be sent;
the MCP server only carries it out. A call carries its invocation key in `_meta`
(`entelia/idempotency_key`) for servers that can deduplicate.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from typing import Any

from ..effect import EffectDefinition, EffectError

KEY_META = "entelia/idempotency_key"


def _version(text: str, fallback: str) -> str:
    parts = text.split(".") if text else []
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return text
    return fallback


class McpServer:
    """One MCP server, one connection held open by its own task (MCP sessions are task-bound)."""

    def __init__(self, name: str, config: dict[str, Any]) -> None:
        self.name = name
        self.config = config
        self.client: Any = None
        self._closing = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    def _target(self) -> Any:
        if "server" in self.config:  # an in-process server object (tests)
            return self.config["server"]
        if "command" in self.config:
            from mcp import StdioServerParameters

            command = self.config["command"]
            command = sys.executable if command in ("python", "python3") else command
            return StdioServerParameters(command=command, args=list(self.config.get("args") or []),
                                         env=self.config.get("env"))  # fmt: skip
        return self.config["url"]

    async def _hold(self, ready: asyncio.Future) -> None:
        from mcp import Client

        try:
            async with Client(self._target()) as client:
                ready.set_result(client)
                await self._closing.wait()
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)

    async def connect(self) -> Any:
        async with self._lock:
            if self.client is not None and self._task is not None and not self._task.done():
                return self.client
            self._closing = asyncio.Event()
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            self._task = asyncio.create_task(self._hold(ready))
            try:
                self.client = await asyncio.wait_for(ready, float(self.config.get("timeout", 30)))
            except Exception as exc:
                self._closing.set()
                raise EffectError(
                    f"cannot connect to MCP server {self.name}: {exc}", "unavailable"
                ) from exc
            return self.client

    async def close(self) -> None:
        self._closing.set()
        if self._task:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._task, 5)
        self.client = None

    def _policy(self, tool: Any) -> str:
        named = (self.config.get("policies") or {}).get(tool.name)
        if named:
            return named
        if self.config.get("trust_annotations") and tool.annotations is not None:
            if getattr(tool.annotations, "read_only_hint", None):
                return "read_only"
            if getattr(tool.annotations, "idempotent_hint", None):
                return "idempotent"
        return self.config.get("policy", "non_repeatable")

    async def discover(self) -> list[EffectDefinition]:
        client = await self.connect()
        listed = await client.list_tools()
        info = getattr(client, "server_info", None)
        version = _version(
            str(getattr(info, "version", "") or ""), self.config.get("version", "1.0.0")
        )
        version = self.config.get("version", version)
        found = []
        for tool in listed.tools:
            found.append(
                EffectDefinition(
                    name=f"{self.name}:{tool.name}",
                    version=version,
                    policy=self._policy(tool),
                    timeout=float(self.config.get("timeout", 60)),
                    workspace="none",
                    reconcile=False,
                    description=tool.description or "",
                    input_schema=tool.input_schema or {"type": "object"},
                    output_schema=None,
                    fn=self._caller(tool.name),
                    context_parameter="ctx",
                )
            )
        return found

    def _caller(self, tool: str):
        async def call(ctx: Any = None, **arguments: Any) -> Any:
            client = await self.connect()
            meta = {KEY_META: ctx.key} if ctx is not None and getattr(ctx, "key", None) else None
            try:
                result = await client.call_tool(tool, arguments, meta=meta)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.close()  # the next call reconnects
                code = getattr(exc, "code", None)
                if isinstance(code, int):
                    raise EffectError(
                        f"{self.name}:{tool}: {exc}", "failed", {"code": code}
                    ) from exc
                raise EffectError(
                    f"{self.name}:{tool}: {type(exc).__name__}: {exc}", "indeterminate"
                ) from exc
            if result.is_error:
                text = " ".join(getattr(c, "text", "") for c in result.content)
                raise EffectError(text[:500] or "the tool reported an error", "failed")
            structured = result.structured_content
            if isinstance(structured, dict) and set(structured) == {"result"}:
                return structured["result"]
            if structured is not None:
                return structured
            texts = [getattr(c, "text", None) for c in result.content]
            return texts[0] if len(texts) == 1 else texts

        return call


class McpEffects:
    """Several MCP servers; `effects` are their tools once entered."""

    def __init__(self, servers: dict[str, dict[str, Any]]) -> None:
        self.servers = [McpServer(name, dict(config)) for name, config in servers.items()]
        self.effects: list[EffectDefinition] = []

    async def __aenter__(self) -> McpEffects:
        for server in self.servers:
            self.effects.extend(await server.discover())
        return self

    async def __aexit__(self, *exc: Any) -> None:
        for server in self.servers:
            await server.close()


__all__ = ["KEY_META", "McpEffects", "McpServer"]
