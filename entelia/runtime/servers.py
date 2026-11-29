"""MCP servers registered through the API (docs/protocol.md §13): the engine connects to the
server, lists its tools and registers them as `<name>.<tool>`; agents bind them like any tool and
the engine executes them (a worker's call reaches the server through the engine, under the
tool's policy and journal).

    POST /v1/mcp {"name", "url", "version"?, "trusted"?, "session_header"?, "policies"?,
                  "workspace"? {"required", "access"}}

A registration is durable (the store setting `registry.mcp`) and is opened again at start; a
server that cannot be reached then is a warning and its tools are not offered until it is
registered again. The same name registered again replaces the server (instances keep the
bindings they pinned, and a changed tool no longer matches them). A server that states the
same version with another tool list is refused: a changed contract needs a new version.
Needs the `effect-mcp` extra (its provider kind `mcp`).
"""

from __future__ import annotations

from typing import Any

from ..kernel.effects import EffectPolicy, digest_of
from .refusal import ProtocolError

SETTING = "registry.mcp"
FIELDS = ("url", "version", "trusted", "session_header", "policies", "workspace", "timeout")


class Servers:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        #: name -> {"config", "version", "digest", "tools", "reachable", "error"}
        self.entries: dict[str, dict[str, Any]] = {}

    async def restore(self) -> list[str]:
        saved = await self.runtime.store.setting(SETTING) or {}
        warnings = []
        for name, config in saved.items():
            try:
                await self._open(name, config, check_digest=False)
            except ProtocolError as exc:
                self.entries[name] = {
                    "config": config,
                    "version": config.get("version"),
                    "digest": None,
                    "tools": [],
                    "reachable": False,
                    "error": str(exc),
                }
                warnings.append(f"MCP server {name}: {exc}")
        return warnings

    async def register(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "")
        if not name or "." in name or "/" in name:
            raise ProtocolError("an MCP server needs a `name` without '.' or '/'")
        if not body.get("url"):
            raise ProtocolError("an MCP server needs a `url` (streamable HTTP)")
        config = {k: body[k] for k in FIELDS if body.get(k) is not None}
        entry = await self._open(name, config, check_digest=True)
        saved = dict(await self.runtime.store.setting(SETTING) or {})
        saved[name] = config
        await self.runtime.store.set_setting(SETTING, saved)
        self.runtime.notify()
        return self.describe(name, entry)

    async def _open(self, name: str, config: dict[str, Any], *, check_digest: bool) -> dict:
        registry = self.runtime.registry
        factory = registry.provider_factories.get("mcp")
        if factory is None:
            raise ProtocolError("this engine has no MCP support (the effect-mcp extra)", 501)
        existing = registry.providers.get(name)
        if existing is not None and name not in self.entries:
            raise ProtocolError(f"a provider named {name} is configured already", 409)
        options = {
            k: config[k] for k in ("url", "trusted", "session_header", "timeout") if k in config
        }
        provider = factory(name, **options)
        try:
            await provider.start()
            found = await provider.discover()
        except Exception as exc:
            close = getattr(provider, "close", None)
            if close is not None:
                await close()
            raise ProtocolError(f"cannot reach {config.get('url')}: {exc}", 502) from exc
        version = str(getattr(provider, "server_version", "") or config.get("version") or "")
        wanted = config.get("version")
        if wanted and version and str(wanted) != version:
            await provider.close()
            raise ProtocolError(f"the server says version {version}, not {wanted}", 409)
        policies = config.get("policies") or {}
        tools = []
        for definition in found:
            tool = definition.operation or definition.name.split(".", 1)[1]
            given = policies.get(tool)
            if given is not None:
                override = {"kind": given} if isinstance(given, str) else dict(given)
                definition = definition.but(
                    policy=EffectPolicy.of({**definition.policy.as_dict(), **override})
                )
            tools.append(definition)
        digest = digest_of(sorted(t.binding()["schema_digest"] + t.name for t in tools))
        before = self.entries.get(name)
        if (
            check_digest
            and before is not None
            and before["version"] == version
            and before["digest"] not in (None, digest)
        ):
            await provider.close()
            raise ProtocolError(
                f"{name} {version} is registered with another tool list: give it a new version",
                409,
            )
        if existing is not None:
            await existing.close()
        for old in [n for n, e in registry.effects.items() if e.provider == name]:
            del registry.effects[old]
        registry.providers[name] = provider
        registry.unreachable.discard(name)
        for definition in tools:
            registry.effects[definition.name] = definition
        entry = {
            "config": config,
            "version": version,
            "digest": digest,
            "tools": [{"name": t.name, "policy": t.policy.kind} for t in tools],
            "reachable": True,
            "error": None,
        }
        self.entries[name] = entry
        return entry

    def describe(self, name: str, entry: dict[str, Any]) -> dict[str, Any]:
        config = entry["config"]
        return {
            "name": name,
            "url": config.get("url"),
            "version": entry["version"],
            "digest": entry["digest"],
            "tools": entry["tools"],
            "reachable": entry["reachable"],
            "error": entry["error"],
            "workspace": config.get("workspace") or {"required": False},
        }

    def listing(self) -> list[dict[str, Any]]:
        return [self.describe(name, e) for name, e in sorted(self.entries.items())]

    def versions(self) -> dict[str, str]:
        """Reachable registered servers and their versions (for `check`)."""
        return {n: str(e["version"] or "") for n, e in self.entries.items() if e["reachable"]}


__all__ = ["SETTING", "Servers"]
