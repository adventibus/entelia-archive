"""The workspace of one agent call: files the agent works in, through the session store.

    await ctx.workspace.read("skills/note_style/references/limits.json")
    await ctx.workspace.write("drafts/garden.md", "...")
    await ctx.workspace.list("drafts/")

An agent with `workspace: shared` (the default) works at the root of the session; one with
`workspace: own` gets a sub-space of the session, `work/<call>/`, so its scratch files never
mix with another call's (the parent can still look into it). Paths are relative to the
workspace and cannot leave it.

When a call starts, the runtime installs the agent's declared skills into its workspace,
`skills/<name>/` (SKILL.md and its references/, assets/, scripts/): the same layout Google ADK's
skill toolset uses, so a model in llm mode and the python code read the same files. Reads,
writes and listings are journaled like every other effect, so a resumed run sees what it saw.
"""

from __future__ import annotations

import base64
import hashlib
import re
from posixpath import normpath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .context import Context
    from .spec import SkillSpec

SKILLS_FOLDER = "skills"
OWN_ROOT = "work"


def own_root(call_id: str) -> str:
    """The sub-space of an agent call with `workspace: own`."""
    return f"{OWN_ROOT}/{re.sub(r'[^A-Za-z0-9_.-]+', '-', call_id).strip('-')}/"


class Workspace:
    """Files of one agent call's workspace (async)."""

    def __init__(self, ctx: Context, root: str) -> None:
        self._ctx = ctx
        self.root = root  # "" for the session root, "work/<call>/" for an own sub-space

    def path(self, relative: str) -> str:
        """The session path of a workspace path; refuses a path that leaves the workspace."""
        cleaned = normpath(str(relative).lstrip("/"))
        if cleaned in (".", "") or cleaned.startswith(".."):
            raise ValueError(f"{relative!r} is not a path inside the workspace")
        return self.root + cleaned

    async def read(self, relative: str) -> bytes:
        path = self.path(relative)
        store = self._ctx._run.store

        async def produce() -> dict[str, str]:
            if not await store.exists(path):
                raise FileNotFoundError(relative)
            data = await store.get(path)
            try:
                return {"text": data.decode("utf-8")}
            except UnicodeDecodeError:
                return {"base64": base64.b64encode(data).decode("ascii")}

        value, _replayed = await self._ctx.recorded("workspace.read", {"path": relative}, produce)
        return (
            value["text"].encode("utf-8") if "text" in value else base64.b64decode(value["base64"])
        )

    async def read_text(self, relative: str) -> str:
        return (await self.read(relative)).decode("utf-8")

    async def write(self, relative: str, content: str | bytes) -> str:
        path = self.path(relative)
        data = content.encode("utf-8") if isinstance(content, str) else content
        sha = hashlib.sha256(data).hexdigest()

        async def produce() -> str:
            await self._ctx._run.store.write(path, data)
            return path

        written, _replayed = await self._ctx.recorded(
            "workspace.write", {"path": relative, "sha256": sha}, produce
        )
        return str(written)

    async def exists(self, relative: str) -> bool:
        path = self.path(relative)

        async def produce() -> bool:
            return bool(await self._ctx._run.store.exists(path))

        found, _replayed = await self._ctx.recorded("workspace.exists", {"path": relative}, produce)
        return bool(found)

    async def list(self, prefix: str = "") -> list[str]:
        """Workspace paths under `prefix`, sorted."""
        root = self.root

        async def produce() -> list[str]:
            listing = await self._ctx._run.tools.call(
                "files", "list_files", {"prefix": root + prefix, "limit": 2000}
            )
            return sorted(str(f["path"])[len(root) :] for f in listing["files"])

        paths, _replayed = await self._ctx.recorded("workspace.list", {"prefix": prefix}, produce)
        return list(paths)


async def install_skills(ctx: Context, skills: list[SkillSpec]) -> list[str]:
    """Put each skill's files into the agent's workspace under `skills/<name>/`; returns the
    folders. Idempotent (same files, same content), so it runs again on a resumed call."""
    store = ctx._run.store
    folders = []
    for skill in skills:
        folder = f"{SKILLS_FOLDER}/{skill.id}/"
        for relative in skill.files():
            data = (skill.folder / relative).read_bytes()
            await store.write(ctx.workspace.path(folder + relative.as_posix()), data)
        folders.append(folder)
    return folders


class SyncWorkspace:
    """The same workspace for a synchronous agent: each method blocks."""

    def __init__(self, workspace: Workspace, wait: Any) -> None:
        self._workspace = workspace
        self._wait = wait
        self.root = workspace.root

    def path(self, relative: str) -> str:
        return self._workspace.path(relative)

    def read(self, relative: str) -> bytes:
        return self._wait(self._workspace.read(relative))  # type: ignore[no-any-return]

    def read_text(self, relative: str) -> str:
        return self._wait(self._workspace.read_text(relative))  # type: ignore[no-any-return]

    def write(self, relative: str, content: str | bytes) -> str:
        return self._wait(self._workspace.write(relative, content))  # type: ignore[no-any-return]

    def exists(self, relative: str) -> bool:
        return self._wait(self._workspace.exists(relative))  # type: ignore[no-any-return]

    def list(self, prefix: str = "") -> list[str]:
        return self._wait(self._workspace.list(prefix))  # type: ignore[no-any-return]


__all__ = ["SKILLS_FOLDER", "SyncWorkspace", "Workspace", "install_skills", "own_root"]
