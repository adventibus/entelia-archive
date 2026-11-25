"""Workflows and agents as data.

A workflow lists agents and the order between them; each agent is a folder with an
`agent.yaml` that declares what it is allowed to read, write and call:

    # <package>/workflows/survey.yaml
    id: survey
    package: example_feature             # the Python package holding the agent folders
    agents:
      - id: collect_sites
        path: collect/collect_sites
      - id: summarize_sites
        path: report/summarize_sites
        needs: [collect_sites]

    # <package>/report/summarize_sites/agent.yaml
    id: summarize_sites
    impl: python                         # python.py:run, or llm (the agentic loop)
    inputs:
      - {agent: collect_sites, artifact: site_list}
    outputs: [site_summary]
    tools: [maps.measure, files.read_file]
    skills: [site-report]

An agent runs after every agent it `needs`. A small graph (tests, experiments) may instead give
`impl: module:function` inline; it then declares nothing and nothing is enforced.
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

IMPLEMENTATIONS = ("python", "llm")
PYTHON_ENTRY = "python:run"


@dataclass(frozen=True)
class NodeSpec:
    """One agent in a workflow: where it is, what it needs before it, what it may touch.

    `inputs`, `outputs` and `tools` are None when undeclared (inline graphs); declared, the
    runner refuses anything outside them."""

    id: str
    impl: str = "python"
    entry: str = ""
    needs: tuple[str, ...] = ()
    inputs: tuple[tuple[str, str], ...] | None = None
    outputs: tuple[str, ...] | None = None
    tools: tuple[str, ...] | None = None
    skills: tuple[str, ...] = ()
    params: dict[str, Any] = field(default_factory=dict)
    folder: Path | None = None
    description: str = ""

    def callable(self) -> Callable[[Any], None]:
        if self.impl != "python":
            raise NotImplementedError(
                f"agent {self.id}: impl {self.impl!r} is not wired to the graph runner yet"
            )
        module, _, name = self.entry.partition(":")
        if not module or not name:
            raise ValueError(
                f"agent {self.id}: entry must be `module:function`, not {self.entry!r}"
            )
        return getattr(importlib.import_module(module), name)  # type: ignore[no-any-return]


def _package_root(package: str) -> Path:
    found = importlib.util.find_spec(package)
    if found is None or not found.submodule_search_locations:
        raise ValueError(f"agent package {package!r} is not importable")
    return Path(next(iter(found.submodule_search_locations)))


def load_agent(package: str, path: str, entry: dict[str, Any]) -> NodeSpec:
    """The agent at `<package>/<path>/agent.yaml`, placed by its workflow `entry`."""
    folder = _package_root(package) / path
    declared = yaml.safe_load((folder / "agent.yaml").read_text(encoding="utf-8")) or {}
    agent_id = str(declared.get("id") or "")
    if agent_id != str(entry["id"]):
        raise ValueError(
            f"{folder}/agent.yaml has id {agent_id!r}; the workflow has {entry['id']!r}"
        )
    impl = str(declared.get("impl") or "python")
    if impl not in IMPLEMENTATIONS:
        raise ValueError(f"agent {agent_id}: impl must be one of {IMPLEMENTATIONS}, not {impl!r}")
    module = f"{package}.{path.strip('/').replace('/', '.')}"
    entry_name = str(declared.get("entry") or PYTHON_ENTRY)
    return NodeSpec(
        id=agent_id,
        impl=impl,
        entry=f"{module}.{entry_name}",
        needs=tuple(entry.get("needs", ())),
        inputs=tuple((str(i["agent"]), str(i["artifact"])) for i in declared.get("inputs") or []),
        outputs=tuple(str(o) for o in declared.get("outputs") or []),
        tools=tuple(str(t) for t in declared.get("tools") or []),
        skills=tuple(str(s) for s in declared.get("skills") or []),
        params=dict(entry.get("params", {})),
        folder=folder,
        description=str(declared.get("description") or ""),
    )


@dataclass(frozen=True)
class WorkflowSpec:
    id: str
    nodes: tuple[NodeSpec, ...]
    description: str = ""
    package: str = ""

    @classmethod
    def load(cls, path: Path | str) -> WorkflowSpec:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        package = str(data.get("package") or "")
        nodes: list[NodeSpec] = []
        for entry in data.get("agents") or data.get("nodes") or []:
            if "path" in entry:
                if not package:
                    raise ValueError(f"workflow {data['id']}: agent folders need `package`")
                nodes.append(load_agent(package, str(entry["path"]), entry))
            else:
                nodes.append(
                    NodeSpec(
                        id=str(entry["id"]),
                        entry=str(entry["impl"]),
                        needs=tuple(entry.get("needs", ())),
                        params=dict(entry.get("params", {})),
                    )
                )
        spec = cls(
            id=str(data["id"]),
            nodes=tuple(nodes),
            description=str(data.get("description", "")),
            package=package,
        )
        spec.order()  # fail early on unknown or cyclic dependencies
        return spec

    def node(self, node_id: str) -> NodeSpec:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(f"workflow {self.id} has no agent {node_id!r}")

    def order(self) -> list[NodeSpec]:
        """Agents in a run order: each after everything it needs; ties keep file order."""
        known = {n.id for n in self.nodes}
        for node in self.nodes:
            missing = [d for d in node.needs if d not in known]
            if missing:
                raise ValueError(f"agent {node.id} needs unknown agents {missing}")
        done: list[NodeSpec] = []
        placed: set[str] = set()
        pending = list(self.nodes)
        while pending:
            ready = [n for n in pending if set(n.needs) <= placed]
            if not ready:
                raise ValueError(f"cycle among {[n.id for n in pending]}")
            for node in ready:
                done.append(node)
                placed.add(node.id)
                pending.remove(node)
        return done


__all__ = ["IMPLEMENTATIONS", "NodeSpec", "WorkflowSpec", "load_agent"]
