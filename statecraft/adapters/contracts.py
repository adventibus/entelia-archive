"""Output contracts from the `artifacts` MCP server: the deployment's `Contracts` for a run.

    run_agent_async(..., contracts=ArtifactContracts(tools))

The server holds the types (a JSON Schema per artifact type's payload); a type it does not know
has no contract. The list of types is read once per run.
"""

from __future__ import annotations

from typing import Any


class ArtifactContracts:
    """`check(type, payload)` through `artifacts.types_list` and `artifacts.validate`."""

    def __init__(self, tools: Any, server: str = "artifacts") -> None:
        self._tools = tools
        self._server = server
        self._types: set[str] | None = None

    async def _known(self) -> set[str]:
        if self._types is None:
            listed = await self._tools.call(self._server, "types_list", {})
            self._types = {str(t["name"]) for t in listed["types"]}
        return self._types

    async def check(self, artifact_type: str, payload: dict[str, Any]) -> list[str]:
        if artifact_type not in await self._known():
            return []
        result = await self._tools.call(
            self._server, "validate", {"type": artifact_type, "value": payload}
        )
        return [str(e) for e in result.get("errors", [])]


__all__ = ["ArtifactContracts"]
