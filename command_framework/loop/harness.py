"""Profile -> ADK LlmAgent. This is the whole harness: one agent loop (ADK), a fixed set of
built-in tools, and MCP for everything domain-specific.

Built-in tools (ADK-native):  ReadFile/WriteFile/EditFile (+ Execute if `shell`),
skills (SkillToolset), adk_request_input (if `human`), one tool per subagent.
Always-on MCP server:  artifacts (schema / validate).  Domain MCP servers: per profile.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.environment import LocalEnvironment
from google.adk.tools._request_input_tool import request_input
from google.adk.tools.agent_tool import AgentTool
from google.adk.tools.environment import EnvironmentToolset
from google.adk.tools.mcp_tool.mcp_session_manager import (
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.skill_toolset import SkillToolset
from mcp import StdioServerParameters

from .domain import AgentProfile, Domain
from .models import ModelFactory
from .trace import Recorder

BASE_PROMPT = """You are an agent working in a workspace directory. Inputs are files in the
workspace; your results are files you write there.

Rules:
- Use tools to get facts. Never invent coordinates, distances, counts or other values a tool
  can compute.
- Write each required artifact as a JSON file under artifacts/, then call artifacts_validate
  on it and fix it until it validates.
- If a choice belongs to a person (approval, intent), ask with adk_request_input when it is
  available.
- When everything required is written and valid, reply with a short summary of what you did."""

FILE_TOOLS = ["ReadFile", "WriteFile", "EditFile"]


class _FilteredEnvironmentToolset(EnvironmentToolset):
    """EnvironmentToolset ignores `tool_filter`; keep only the allowed tool names."""

    def __init__(self, *, allowed: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._allowed = set(allowed)

    async def get_tools(self, readonly_context: Any = None) -> list[Any]:
        return [t for t in await super().get_tools(readonly_context) if t.name in self._allowed]


def _mcp_toolset(
    name: str, spec: dict[str, Any], tools: list[str] | None, timeout: float
) -> McpToolset:
    if "command" in spec:
        cmd = list(spec["command"])
        params: Any = StdioConnectionParams(
            server_params=StdioServerParameters(
                command=cmd[0], args=cmd[1:], env=spec.get("env"), cwd=spec.get("cwd")
            ),
            timeout=timeout,
        )
    elif "url" in spec:
        params = StreamableHTTPConnectionParams(url=spec["url"], timeout=timeout)
    else:
        raise ValueError(f"MCP server {name}: needs `command` or `url`")
    return McpToolset(connection_params=params, tool_filter=tools, tool_name_prefix=name)


class AgentBuilder:
    def __init__(
        self, domain: Domain, models: ModelFactory, recorder: Recorder, *, mcp_timeout: float = 60.0
    ) -> None:
        self.domain = domain
        self.models = models
        self.recorder = recorder
        self.mcp_timeout = mcp_timeout
        self.toolsets: list[Any] = []  # opened toolsets, closed by the session

    def instruction(self, profile: AgentProfile, workspace: Path) -> str:
        parts = [BASE_PROMPT]
        if self.domain.agents_md:
            parts.append("# Domain instructions (AGENTS.md)\n" + self.domain.agents_md.strip())
        local = workspace / "AGENTS.md"
        if local.exists():
            parts.append("# Workspace instructions\n" + local.read_text(encoding="utf-8").strip())
        if profile.instruction:
            parts.append("# Your role\n" + profile.instruction.strip())
        return "\n\n".join(parts)

    def build(self, profile_name: str, workspace: Path, _stack: tuple[str, ...] = ()) -> LlmAgent:
        if profile_name in _stack:
            raise ValueError(f"subagent cycle: {' -> '.join((*_stack, profile_name))}")
        profile = self.domain.profile(profile_name)
        workspace = workspace.resolve()
        tools: list[Any] = []

        if profile.files or profile.shell:
            allowed = (FILE_TOOLS if profile.files else []) + (["Execute"] if profile.shell else [])
            env_tools = _FilteredEnvironmentToolset(
                environment=LocalEnvironment(working_dir=workspace), allowed=allowed
            )
            tools.append(env_tools)
            self.toolsets.append(env_tools)

        artifacts = _mcp_toolset(
            "artifacts",
            {
                "command": [
                    sys.executable,
                    "-m",
                    "command_mcp_artifacts",
                    "--workspace",
                    str(workspace),
                    "--types",
                    str(self.domain.root / "types"),
                ]
            },
            None,
            self.mcp_timeout,
        )
        tools.append(artifacts)
        self.toolsets.append(artifacts)

        for server, names in profile.mcp.items():
            ts = _mcp_toolset(
                server, self.domain.server_command(server, workspace), names, self.mcp_timeout
            )
            tools.append(ts)
            self.toolsets.append(ts)

        if profile.skills:
            tools.append(SkillToolset(skills=self.domain.skills_for(profile.skills)))
        if profile.human:
            tools.append(request_input)
        for sub in profile.subagents:
            tools.append(AgentTool(agent=self.build(sub, workspace, (*_stack, profile_name))))

        return LlmAgent(
            name=_identifier(profile.name),
            description=profile.description or profile.name,
            model=self.models(profile.model, profile.name),
            instruction=self.instruction(profile, workspace),
            tools=tools,
            before_model_callback=self.recorder.before_model,
            after_model_callback=self.recorder.after_model,
        )

    async def close(self) -> None:
        for ts in reversed(self.toolsets):
            close = getattr(ts, "close", None)
            if close is not None:
                # closing a dead subprocess must not mask the run result
                with contextlib.suppress(Exception):
                    await close()
        self.toolsets.clear()


def _identifier(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in name)
    return cleaned if cleaned and not cleaned[0].isdigit() else f"agent_{cleaned}"
