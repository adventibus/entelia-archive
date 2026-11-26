"""Testing an agent without servers: an in-memory session workspace with the `files` tools.

    from command_framework.testing import MemoryTools

    tools = MemoryTools(files={"inbox/a.md": "# A\\n..."})
    run_agent("my_feature", "my_agent", store=FilesStore(tools), tools=tools, scenario={})
    tools.files["reports/digest.md"]            # what the agents wrote

`MemoryTools` answers the `files` tools the framework and agents use (`list_files`,
`glob_files`, `stat_file`, `read_file`, `read_json`, `write_file`, `append_file`,
`delete_file`) with the same shapes as the `files` server, with the transport's
`async call(server, tool, arguments)`, and takes extra handlers for any other tool:
`MemoryTools(handlers={"geo.measure": fn})`, where `fn(arguments) -> dict`. Every call is kept in
`calls` (the store's own included). It holds text files only.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Handler = Callable[[dict[str, Any]], Any]


class ToolFailed(RuntimeError):
    """A tool answered with an error (what a transport raises for an error result)."""

    def __init__(self, server: str, tool: str, code: str, message: str) -> None:
        super().__init__(f"{server}.{tool}: {code}: {message}")
        self.code = code


@dataclass
class MemoryTools:
    files: dict[str, str] = field(default_factory=dict)
    handlers: dict[str, Handler] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        arguments = dict(arguments or {})
        self.calls.append({"server": server, "tool": tool, "arguments": arguments})
        handler = self.handlers.get(f"{server}.{tool}")
        if handler is not None:
            return handler(arguments)
        if server == "files" and hasattr(self, f"_{tool}"):
            return getattr(self, f"_{tool}")(arguments)
        raise ToolFailed(server, tool, "not_found", "no such tool in MemoryTools")

    # ---- the files tools --------------------------------------------------------------------
    def _text(self, path: str) -> str:
        if path not in self.files:
            raise ToolFailed("files", "read", "not_found", f"no file {path}")
        return self.files[path]

    @staticmethod
    def _version(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _list_files(self, a: dict[str, Any]) -> dict[str, Any]:
        found = sorted(
            p
            for p in self.files
            if p.startswith(a.get("prefix", "")) and p > str(a.get("after") or "")
        )
        return {
            "files": [{"path": p, "bytes": len(self.files[p].encode("utf-8"))} for p in found],
            "truncated": False,
        }

    def _glob_files(self, a: dict[str, Any]) -> dict[str, Any]:
        paths = sorted(p for p in self.files if fnmatch.fnmatch(p, a["pattern"]))
        return {"paths": paths, "truncated": False}

    def _stat_file(self, a: dict[str, Any]) -> dict[str, Any]:
        path = a["path"]
        if path not in self.files:
            return {"path": path, "exists": False}
        text = self.files[path]
        return {
            "path": path,
            "exists": True,
            "bytes": len(text.encode("utf-8")),
            "sha256": self._version(text),
        }

    def _read_file(self, a: dict[str, Any]) -> dict[str, Any]:
        text = self._text(a["path"])
        start, size = int(a.get("offset", 0)), int(a.get("max_chars", 20_000))
        part = text[start : start + size]
        return {
            "path": a["path"],
            "sha256": self._version(text),
            "offset": start,
            "chars": len(text),
            "text": part,
            "truncated": start + len(part) < len(text),
        }

    def _read_json(self, a: dict[str, Any]) -> dict[str, Any]:
        value: Any = json.loads(self._text(a["path"]))
        for key in [k for k in str(a.get("at", "")).split(".") if k]:
            value = value[int(key)] if isinstance(value, list) else value[key]
        return {"path": a["path"], "at": a.get("at", ""), "value": value}

    def _write_file(self, a: dict[str, Any]) -> dict[str, Any]:
        self.files[a["path"]] = str(a["content"])
        return {"file": {"path": a["path"], "sha256": self._version(self.files[a["path"]])}}

    def _append_file(self, a: dict[str, Any]) -> dict[str, Any]:
        self.files[a["path"]] = self.files.get(a["path"], "") + str(a["content"])
        return {"file": {"path": a["path"], "sha256": self._version(self.files[a["path"]])}}

    def _delete_file(self, a: dict[str, Any]) -> dict[str, Any]:
        return {"path": a["path"], "deleted": self.files.pop(a["path"], None) is not None}


__all__ = ["MemoryTools", "ToolFailed"]
