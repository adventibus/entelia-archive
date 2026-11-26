"""The engine's workspace port over the `files` tool: one root's workspace is one session.

    Engine(..., files=lambda root: SessionFiles(SessionTools(urls, root)), ...)

For a workspace the MCP servers keep (a local folder they own, or S3 such as SeaweedFS). The
`files` tool has no atomic create; objects are content-addressed, so a create that writes when
the path is absent is enough: two writers of one object write the same bytes.
"""

from __future__ import annotations

from typing import Any

from .files_store import FilesStore


class SessionFiles:
    def __init__(self, tools: Any) -> None:
        self.store = FilesStore(tools)

    async def get(self, path: str) -> bytes:
        if not await self.store.exists(path):
            raise FileNotFoundError(path)
        return await self.store.get(path)

    async def put(self, path: str, data: bytes) -> None:
        await self.store.write(path, data)

    async def create(self, path: str, data: bytes) -> bool:
        if await self.store.exists(path):
            return False
        await self.store.write(path, data)
        return True

    async def exists(self, path: str) -> bool:
        return await self.store.exists(path)

    async def list(self, prefix: str) -> list[str]:
        return await self.store.list(prefix.lstrip("/"))


__all__ = ["SessionFiles"]
