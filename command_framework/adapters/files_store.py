"""The session store as the `files` tool: the framework's only way to keep files.

`FilesStore(tools)` reads and writes session files by calling the `files` server through the
transport the agents use (so the session is the one the engine named). These calls are the
framework's own, not an agent's, so they are in no agent's trace. Large files go in parts
(`write_file` then `append_file`; `read_file` by offset), so no request exceeds a server's body
limit.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

SERVER = "files"
#: Characters per write request; JSON escaping can grow a character to six bytes, so this keeps
#: a request well under a 4 MiB body limit.
WRITE_CHARS = 500_000
#: Characters per read response.
READ_CHARS = 1_000_000
#: Paths per listing request.
LIST_PAGE = 1000


@dataclass
class FilesStore:
    tools: Any  # has `async call(server, tool, arguments)`

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return dict(await self.tools.call(SERVER, tool, arguments))

    async def exists(self, path: str) -> bool:
        return bool((await self._call("stat_file", {"path": path})).get("exists"))

    async def get(self, path: str) -> bytes:
        parts: list[str] = []
        offset = 0
        while True:
            arguments = {"path": path, "offset": offset, "max_chars": READ_CHARS}
            out = await self._call("read_file", arguments)
            if out.get("binary"):
                if "base64" not in out:
                    raise ValueError(f"{path}: binary file too large to read through the store")
                return base64.b64decode(out["base64"])
            part = str(out.get("text") or "")
            parts.append(part)
            offset += len(part)
            if not out.get("truncated") or not part:
                return "".join(parts).encode("utf-8")

    async def write(
        self, path: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> Any:
        try:
            text, encoding = data.decode("utf-8"), "text"
        except UnicodeDecodeError:
            text, encoding = base64.b64encode(data).decode("ascii"), "base64"
        chunks = [text[i : i + WRITE_CHARS] for i in range(0, len(text), WRITE_CHARS)] or [""]
        first = {"path": path, "content": chunks[0], "encoding": encoding}
        out = await self._call("write_file", first)
        for chunk in chunks[1:]:
            more = {"path": path, "content": chunk, "encoding": encoding}
            out = await self._call("append_file", more)
        return out.get("file")

    async def list(self, prefix: str = "") -> list[str]:
        """Every file path under `prefix`, sorted (page by page)."""
        paths: list[str] = []
        while True:
            arguments = {"prefix": prefix, "limit": LIST_PAGE, "after": paths[-1] if paths else ""}
            out = await self._call("list_files", arguments)
            paths += [str(f["path"]) for f in out.get("files") or []]
            if not out.get("truncated") or not out.get("files"):
                return paths

    async def delete(self, path: str) -> bool:
        return bool((await self._call("delete_file", {"path": path})).get("deleted"))

    async def append(self, path: str, data: bytes) -> Any:
        """Add text at the end of a file (creating it), in parts if large."""
        text = data.decode("utf-8")
        out: dict[str, Any] = {}
        for i in range(0, max(len(text), 1), WRITE_CHARS):
            out = await self._call(
                "append_file", {"path": path, "content": text[i : i + WRITE_CHARS]}
            )
        return out.get("file")


__all__ = ["FilesStore"]
