"""The session store as the `files` tool: the framework's only way to keep files.

`FilesStore(tools)` reads and writes session files by calling the `files` server through the
same tools object the agents use (so the session is the one the engine named), without
recording those calls in an agent's trace. Large files go in parts (`write_file` then
`append_file`; `read_file` by offset), so no request exceeds a server's body limit.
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


@dataclass
class FilesStore:
    tools: Any  # has call(server, tool, arguments, *, record=False)

    def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return dict(self.tools.call(SERVER, tool, arguments, record=False))

    def exists(self, path: str) -> bool:
        return bool(self._call("stat_file", {"path": path}).get("exists"))

    def get(self, path: str) -> bytes:
        parts: list[str] = []
        offset = 0
        while True:
            out = self._call("read_file", {"path": path, "offset": offset, "max_chars": READ_CHARS})
            if out.get("binary"):
                if "base64" not in out:
                    raise ValueError(f"{path}: binary file too large to read through the store")
                return base64.b64decode(out["base64"])
            part = str(out.get("text") or "")
            parts.append(part)
            offset += len(part)
            if not out.get("truncated") or not part:
                return "".join(parts).encode("utf-8")

    def write(self, path: str, data: bytes, content_type: str = "application/octet-stream") -> Any:
        try:
            text, encoding = data.decode("utf-8"), "text"
        except UnicodeDecodeError:
            text, encoding = base64.b64encode(data).decode("ascii"), "base64"
        chunks = [text[i : i + WRITE_CHARS] for i in range(0, len(text), WRITE_CHARS)] or [""]
        out = self._call("write_file", {"path": path, "content": chunks[0], "encoding": encoding})
        for chunk in chunks[1:]:
            out = self._call("append_file", {"path": path, "content": chunk, "encoding": encoding})
        return out.get("file")


__all__ = ["FilesStore"]
