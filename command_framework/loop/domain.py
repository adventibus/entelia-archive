"""A domain is a directory of data the harness reads. No domain code lives in the harness.

    <root>/AGENTS.md            standing instructions for every agent in this domain
    <root>/profiles/*.yaml      agent profiles (see AgentProfile)
    <root>/skills/<name>/SKILL.md   Agent Skills (ADK SkillToolset format)
    <root>/types/*.json         artifact types: {"name", "description", "schema"}
    <root>/servers.yaml         domain MCP servers: {servers: {name: {command: [...]} | {url: ...}}}
    <root>/tasks/*.yaml         tasks (see command_framework.session.Task)

Placeholders in server commands: {python} (this interpreter), {domain} (domain root),
{workspace} (the task workspace).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from google.adk.skills import Skill, load_skills_from_dir

from .types import TypeRegistry


@dataclass
class AgentProfile:
    """Everything that makes one agent: prompt, model, and which tools it may use."""

    name: str
    instruction: str = ""
    description: str = ""
    model: str = ""  # model key in the ModelFactory; "" = default
    files: bool = True  # ReadFile / WriteFile / EditFile in the workspace
    shell: bool = False  # Execute (shell commands in the workspace)
    human: bool = False  # adk_request_input: ask a person and pause
    skills: list[str] = field(default_factory=list)  # skill names, or ["*"]
    mcp: dict[str, list[str] | None] = field(
        default_factory=dict
    )  # server -> tool names (None = all)
    subagents: list[str] = field(default_factory=list)  # other profile names, exposed as tools
    max_llm_calls: int = 60
    status: str = "active"

    @classmethod
    def from_dict(cls, data: dict[str, Any], base: Path | None = None) -> AgentProfile:
        instruction = data.get("instruction", "")
        if not instruction and data.get("instruction_file"):
            instruction = ((base or Path(".")) / data["instruction_file"]).read_text(
                encoding="utf-8"
            )
        mcp = data.get("mcp") or {}
        if isinstance(mcp, list):
            mcp = {name: None for name in mcp}
        return cls(
            name=str(data["name"]),
            instruction=instruction,
            description=data.get("description", ""),
            model=data.get("model", ""),
            files=bool(data.get("files", True)),
            shell=bool(data.get("shell", False)),
            human=bool(data.get("human", False)),
            skills=list(data.get("skills") or []),
            mcp={k: (list(v) if v else None) for k, v in mcp.items()},
            subagents=list(data.get("subagents") or []),
            max_llm_calls=int(data.get("max_llm_calls", 60)),
            status=data.get("status", "active"),
        )


@dataclass
class Domain:
    root: Path
    agents_md: str = ""
    types: TypeRegistry = field(default_factory=TypeRegistry)
    profiles: dict[str, AgentProfile] = field(default_factory=dict)
    skills: dict[str, Skill] = field(default_factory=dict)
    servers: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, root: Path | str) -> Domain:
        root = Path(root).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"domain root not found: {root}")
        dom = cls(root=root)
        agents_md = root / "AGENTS.md"
        dom.agents_md = agents_md.read_text(encoding="utf-8") if agents_md.exists() else ""
        dom.types = TypeRegistry.load_dir(root / "types")
        for file in sorted((root / "profiles").glob("*.yaml")):
            prof = AgentProfile.from_dict(
                yaml.safe_load(file.read_text(encoding="utf-8")), base=file.parent
            )
            if prof.name in dom.profiles:
                raise ValueError(f"duplicate profile: {prof.name}")
            dom.profiles[prof.name] = prof
        if (root / "skills").is_dir():
            for skill in load_skills_from_dir(root / "skills"):
                dom.skills[skill.name] = skill
        servers_file = root / "servers.yaml"
        if servers_file.exists():
            dom.servers = (yaml.safe_load(servers_file.read_text(encoding="utf-8")) or {}).get(
                "servers", {}
            ) or {}
        return dom

    def profile(self, name: str) -> AgentProfile:
        try:
            prof = self.profiles[name]
        except KeyError:
            raise KeyError(f"unknown profile: {name}") from None
        if prof.status == "retired":
            raise KeyError(f"profile {name} is retired")
        return prof

    def skills_for(self, names: list[str]) -> list[Skill]:
        if names == ["*"]:
            return list(self.skills.values())
        missing = [n for n in names if n not in self.skills]
        if missing:
            raise KeyError(f"unknown skills: {missing}")
        return [self.skills[n] for n in names]

    def server_command(self, name: str, workspace: Path) -> dict[str, Any]:
        try:
            spec = dict(self.servers[name])
        except KeyError:
            raise KeyError(f"unknown MCP server: {name}") from None
        subs = {"python": sys.executable, "domain": str(self.root), "workspace": str(workspace)}
        if "command" in spec:
            spec["command"] = [str(part).format(**subs) for part in spec["command"]]
        if "env" in spec:
            spec["env"] = {k: str(v).format(**subs) for k, v in spec["env"].items()}
        return spec

    def validate(self) -> list[str]:
        """Static problems: unknown skills, servers, subagents, subagent cycles."""
        problems = []
        for prof in self.profiles.values():
            if prof.skills != ["*"]:
                problems += [
                    f"profile {prof.name}: unknown skill {s}"
                    for s in prof.skills
                    if s not in self.skills
                ]
            problems += [
                f"profile {prof.name}: unknown MCP server {s}"
                for s in prof.mcp
                if s not in self.servers
            ]
            problems += [
                f"profile {prof.name}: unknown subagent {s}"
                for s in prof.subagents
                if s not in self.profiles
            ]
        for name in self.profiles:
            if _reaches(self, name, name, set()):
                problems.append(f"profile {name}: subagent cycle")
        return problems


def _reaches(dom: Domain, start: str, target: str, seen: set[str]) -> bool:
    for sub in dom.profiles[start].subagents if start in dom.profiles else []:
        if sub == target:
            return True
        if sub not in seen:
            seen.add(sub)
            if _reaches(dom, sub, target, seen):
                return True
    return False
