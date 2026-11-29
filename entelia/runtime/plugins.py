"""Plugins: installed packages that register agents, tools and providers.

A plugin is a function `register(registrar)`, declared by its package as an entry point:

    [project.entry-points."entelia.plugins"]
    research = "research_agents.plugin:register"

Discovery is not activation: an installed plugin is registered only when the configuration lists
it (`plugins: [research]`); `module:function` may also be named directly.
"""

from __future__ import annotations

import importlib
from importlib.metadata import entry_points
from typing import Any

GROUP = "entelia.plugins"


def installed() -> dict[str, str]:
    """Installed plugins: name -> `module:function` (not activated)."""
    return {ep.name: ep.value for ep in entry_points(group=GROUP)}


#: Plugin names from before extras were named after their interface (0.0.3).
RENAMED = {"agentic": "agent-llm", "mcp": "effect-mcp", "opensandbox": "effect-opensandbox"}


def load(name: str) -> Any:
    """An enabled plugin's register function, by entry-point name or `module:function`."""
    found = {ep.name: ep for ep in entry_points(group=GROUP)}
    if name in found:
        return found[name].load()
    if name in RENAMED:
        raise LookupError(f"plugin {name!r} is now {RENAMED[name]!r} (entelia[{RENAMED[name]}])")
    module, sep, attr = name.partition(":")
    if not sep:
        raise LookupError(f"plugin {name!r} is not installed; installed: {sorted(found)}")
    return getattr(importlib.import_module(module), attr)


#: Store kinds offered by packages: `store: {provider: <name>, ...}` builds the store with the
#: entry point's `factory(settings, base_folder)`.
STORES = "entelia.stores"


#: Workspace providers offered by packages: `workspace: {provider: <name>, ...}` builds the
#: provider with the entry point's `factory(settings, base_folder)` (e.g. `s3`, extra workspace-s3).
WORKSPACES = "entelia.workspaces"


def _factory(group: str, what: str, kind: str) -> Any:
    found = {ep.name: ep for ep in entry_points(group=group)}
    if kind in found:
        return found[kind].load()
    module, sep, attr = kind.partition(":")
    if not sep:
        raise LookupError(f"no {what} kind {kind!r}; installed: {sorted(found)}")
    return getattr(importlib.import_module(module), attr)


#: Applications offered by packages: `application: {entry: <name>, settings}` builds one with the
#: entry point's `factory(settings, base_folder)`.
APPLICATIONS = "entelia.applications"


def application_factory(entry: str) -> Any:
    """The factory of an installed application (`entelia.applications`), or `module:Class`."""
    return _factory(APPLICATIONS, "application", entry)


def store_factory(kind: str) -> Any:
    """The factory of an installed store kind (`entelia.stores`), or `module:function`."""
    return _factory(STORES, "store", kind)


def workspace_factory(kind: str) -> Any:
    """The factory of an installed workspace provider (`entelia.workspaces`), or
    `module:function`."""
    return _factory(WORKSPACES, "workspace", kind)


__all__ = [
    "APPLICATIONS",
    "GROUP",
    "RENAMED",
    "STORES",
    "WORKSPACES",
    "application_factory",
    "installed",
    "load",
    "store_factory",
    "workspace_factory",
]
