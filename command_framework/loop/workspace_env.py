"""A Google ADK environment backed by an agent call's workspace (the session store).

ADK's file features (the skill toolset that writes a skill's files under
`<working_dir>/skills/<name>/`, the environment file tools) work against a `BaseEnvironment`.
`WorkspaceEnvironment` is one whose files are the agent call's workspace (`ctx.workspace`): the
session through the files MCP, a local folder or S3 alike, shared or the call's own sub-space.
Its working directory is the virtual `/workspace`. It has no shell: the session store is not a
machine, so `execute` reports that instead of running anything.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from google.adk.environment import BaseEnvironment
from google.adk.environment._base_environment import ExecutionResult

WORKING_DIR = PurePosixPath("/workspace")


class WorkspaceEnvironment(BaseEnvironment):
    def __init__(self, workspace: Any) -> None:
        super().__init__()
        self._workspace = workspace

    @property
    def working_dir(self) -> Path:
        return Path(WORKING_DIR)

    def _relative(self, path: Path | str) -> str:
        pure = PurePosixPath(str(path))
        return str(pure.relative_to(WORKING_DIR)) if pure.is_absolute() else str(pure)

    async def initialize(self, *, ctx: Any = None) -> None:
        # the runtime installed the agent's skills when its call started
        self.is_initialized = True

    async def execute(
        self, command: str, *, timeout: float | None = None, ctx: Any = None
    ) -> ExecutionResult:
        return ExecutionResult(exit_code=1, stderr="no shell: this workspace is the session store")

    async def read_file(self, path: Path, *, ctx: Any = None) -> bytes:
        return bytes(await self._workspace.read(self._relative(path)))

    async def write_file(self, path: Path, content: str | bytes, *, ctx: Any = None) -> None:
        await self._workspace.write(self._relative(path), content)


__all__ = ["WORKING_DIR", "WorkspaceEnvironment"]
